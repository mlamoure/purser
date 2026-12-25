"""How a category was chosen survives an edit that did not choose it (#1592).

A rule or the AI files a bank row; an edit of something else, an edit that is
undone, a void that is restored or a transfer that is unlinked leaves the
category theirs. Every reader must agree: the row's ``category_source``,
``hand_entries`` (what a match may replace) and a rule's apply-history (what
it skips as a person's). A category a person did choose stays the person's.

Synthetic data only; dates come from the pinned clock (#533).
"""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import hand_entries, lineage, matching
from purser.models import ApiToken, AuditLog, Transaction
from tests.revision_rows import live_revision_id
from tests.test_hand_entry_settlement import (
    CHECKING,
    DINING,
    SAVINGS,
    UNCATEGORIZED,
    UTILITIES,
    _entry,
    _feed,
    _session,
    seeded,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("seeded")

SOURCES = pytest.mark.parametrize("source", ["rule", "ai"])


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _filed(source: str, *, status: str = "posted", amount: str = "-42.00") -> str:
    """A bank row that ``source`` (a rule or the AI) filed under Utilities;
    answers the id it is addressed by."""
    from purser import categorize, ledger

    bank = _feed(status=status, amount=amount)
    with _session() as session:
        row = ledger.get_transaction(session, uuid.UUID(bank))
        categorize._apply_category(
            session,
            row,
            ledger.resolve_account(session, UTILITIES).id,
            provenance={"source": source},
            actor_token_id=None,
            token=None,
        )
        session.commit()
    return bank


def _live(row: str) -> uuid.UUID:
    with _session() as session:
        return lineage.current_rows(session, [uuid.UUID(row)])[uuid.UUID(row)]


def _dining_rule(client: TestClient) -> str:
    """A new rule that would file every such row under Dining."""
    dining = next(c["id"] for c in _ok(client.get("/categories")) if c["path"] == DINING)
    body = {
        "type": "categorize",
        "match_field": "description",
        "match_mode": "contains",
        "match_text": "SYNTHETIC FEED ROW",
        "category_id": dining,
        "activate": True,
    }
    return str(_ok(client.post("/rules", json=body))["id"])


def _apply_history(client: TestClient) -> dict[str, Any]:
    """The dry run of that rule."""
    body = {"dry_run": True, "posted": "correct"}
    return dict(_ok(client.post(f"/rules/{_dining_rule(client)}/apply-history", json=body)))


def _check(client: TestClient, row: str, source: str | None, *, by_person: bool = False) -> None:
    """Every reader's answer for the live row of ``row``'s bank line."""
    live = _live(row)
    with _session() as session:
        tx = session.get(Transaction, live)
        assert tx is not None
        assert hand_entries.category_source(session, tx) == ("person" if by_person else source)
        assert hand_entries.category_chosen_by_person(session, tx) is by_person
        stable = str(tx.stable_id)
    listed = _ok(client.get("/transactions", params={"with_category_provenance": True}))
    assert {t["id"]: t["category_source"] for t in listed["items"]}[stable] == source
    outcome = _apply_history(client)
    assert outcome["skipped_user_categorized"] == (1 if by_person else 0)
    assert outcome["posted"] + outcome["pending"] == (0 if by_person else outcome["matched"])


def _edit(client: TestClient, row: str, body: dict[str, Any]) -> dict[str, Any]:
    """The reviewed edit of a posted row; answers its receipt."""
    preview = _ok(client.post(f"/transactions/{row}/edit-preview", json=body))
    return dict(
        _ok(
            client.post(
                f"/transactions/{row}/edit-apply",
                json={
                    **body,
                    "preview_token": preview["preview_token"],
                    "retry_key": str(uuid.uuid4()),
                },
            )
        )
    )


def _undo(client: TestClient, receipt: dict[str, Any]) -> None:
    _ok(client.post(f"/transactions/edits/{receipt['edit_id']}/undo"))


@SOURCES
class TestTheSourceIsKept:
    def test_a_payee_only_edit(self, client: TestClient, source: str) -> None:
        row = _filed(source)
        _ok(client.patch(f"/transactions/{row}", json={"payee": "City Power"}))
        _check(client, row, source)

    def test_a_reviewed_payee_only_edit(self, client: TestClient, source: str) -> None:
        row = _filed(source)
        _edit(client, row, {"payee": "City Power"})
        _check(client, row, source)

    @pytest.mark.parametrize(
        "change", [{"category": DINING}, {"payee": "City Power"}, {"amount": "-40.00"}]
    )
    def test_undo_of_an_edit(self, client: TestClient, source: str, change: dict[str, Any]) -> None:
        row = _filed(source)
        _undo(client, _edit(client, row, change))
        _check(client, row, source)

    def test_undo_of_a_confirmation(self, client: TestClient, source: str) -> None:
        row = _filed(source)
        _undo(client, _edit(client, row, {"category": UTILITIES, "payee": "City Power"}))
        _check(client, row, source)

    def test_undo_after_an_earlier_payee_edit(self, client: TestClient, source: str) -> None:
        row = _filed(source)
        _ok(client.patch(f"/transactions/{row}", json={"payee": "City Power"}))
        _undo(client, _edit(client, row, {"category": DINING}))
        _check(client, row, source)

    @pytest.mark.parametrize("status", ["posted", "pending"])
    def test_a_void_that_is_restored(self, client: TestClient, source: str, status: str) -> None:
        row = _filed(source, status=status)
        _ok(client.post(f"/transactions/{row}/void", json={}))
        _ok(client.post(f"/transactions/{row}/restore"))
        _check(client, row, source)


def _other_side() -> str:
    """The savings account's side of the row, not filed."""
    from decimal import Decimal

    from purser import ledger
    from purser.core import ledger as core
    from tests.conftest import today

    with _session() as session:
        other = ledger.create_flat_transaction(
            session,
            account_ref=SAVINGS,
            category_ref=UNCATEGORIZED,
            amount=Decimal("42.00"),
            date=today(),
            payee_name=None,
            description="OTHER SIDE",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            content_hash=uuid.uuid4().hex,
        )
        session.commit()
        return str(other.id)


@SOURCES
def test_an_unlinked_transfer_gives_the_row_back_with_its_source(
    client: TestClient, source: str
) -> None:
    row, incoming = _filed(source), _other_side()
    with _session() as session:
        token = session.scalars(select(ApiToken)).first()
        merged = matching.confirm_transfer(
            session, outgoing_id=_live(row), incoming_id=uuid.UUID(incoming), token=token
        )
        session.commit()
        transfer = str(merged.id)
    _ok(client.post(f"/transactions/{transfer}/unlink-transfer"))
    _check(client, row, source)


def test_a_rule_that_linked_a_transfer_did_not_choose_the_category(client: TestClient) -> None:
    """A rule's "[account]" answer is recorded on the row it converted; the
    category that comes back with the unlink is still the person's."""
    from purser import categorize, ledger

    row = _feed(category=UTILITIES)
    _other_side()
    with _session() as session:
        transfer = categorize._apply_category(
            session,
            ledger.get_transaction(session, uuid.UUID(row)),
            ledger.resolve_account(session, SAVINGS).id,
            provenance={"source": "rule"},
            actor_token_id=None,
            token=None,
        )
        session.commit()
        transfer_id = str(transfer.id)
    _ok(client.post(f"/transactions/{transfer_id}/unlink-transfer"))
    _check(client, row, None, by_person=True)


def test_an_undone_match_reopens_the_entry_with_its_source(client: TestClient) -> None:
    from purser import categorize, ledger

    entry = _entry(client, category=UNCATEGORIZED)
    with _session() as session:
        categorize._apply_category(
            session,
            ledger.get_transaction(session, uuid.UUID(live_revision_id(entry))),
            ledger.resolve_account(session, UTILITIES).id,
            provenance={"source": "rule"},
            actor_token_id=None,
            token=None,
        )
        session.commit()
    matched = _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": _feed()}))
    _ok(client.post(f"/matching/{matched['id']}/unmatch"))
    with _session() as session:
        reopened = session.scalars(select(Transaction).where(Transaction.status == "pending")).one()
        assert hand_entries.category_source(session, reopened) == "rule"


def _commit_history(client: TestClient, row: str) -> str:
    """Apply a new Dining rule to past transactions for real; answers the
    category ``row`` has afterwards."""
    rule = _dining_rule(client)
    body = {"dry_run": False, "posted": "correct"}
    _ok(client.post(f"/rules/{rule}/apply-history", json=body))
    return str(_ok(client.get(f"/transactions/{row}"))["category_path"])


@SOURCES
class TestAConfirmedCategoryIsThePersons:
    """Naming the category a row already has is a choice of it."""

    @pytest.mark.parametrize("status", ["posted", "pending"])
    def test_by_patch(self, client: TestClient, source: str, status: str) -> None:
        row = _filed(source, status=status)
        _ok(client.patch(f"/transactions/{row}", json={"category": UTILITIES}))
        _check(client, row, "person" if status == "pending" else None, by_person=True)
        assert _commit_history(client, row) == UTILITIES

    @pytest.mark.parametrize("more", [{}, {"payee": "City Power"}, {"amount": "-40.00"}])
    def test_by_a_reviewed_edit(
        self, client: TestClient, source: str, more: dict[str, Any]
    ) -> None:
        row = _filed(source)
        _edit(client, row, {"category": UTILITIES, **more})
        _check(client, row, None, by_person=True)
        assert _commit_history(client, row) == UTILITIES

    @pytest.mark.parametrize(
        "change", [{"category": DINING}, {"payee": "City Power"}, {"amount": "-40.00"}]
    )
    def test_then_an_edit_and_its_undo(
        self, client: TestClient, source: str, change: dict[str, Any]
    ) -> None:
        row = _filed(source)
        _ok(client.patch(f"/transactions/{row}", json={"category": UTILITIES}))
        _undo(client, _edit(client, row, change))
        _check(client, row, None, by_person=True)
        assert _commit_history(client, row) == UTILITIES


def _confirm(client: TestClient, row: str, by: str) -> None:
    """A person names the category the row already has."""
    if by == "patch":
        _ok(client.patch(f"/transactions/{row}", json={"category": UTILITIES}))
    else:
        _edit(client, row, {"category": UTILITIES})


def _forget_category_selected() -> None:
    """The corrections as the version before ``category_selected`` wrote them."""
    with _session() as session:
        entries = session.scalars(
            select(AuditLog).where(
                AuditLog.action.in_(("transaction.correct", "transaction.historical_correction"))
            )
        ).all()
        assert entries
        for entry in entries:
            change = dict(entry.before_after or {})
            after = dict(change["after"])
            del after["category_selected"]
            entry.before_after = {**change, "after": after}
        session.commit()


@SOURCES
class TestAnEditThatDoesNotSayStaysThePersons:
    """A correction written before the upgrade does not say whether it named
    the category: replacing a person's choice is the one wrong answer."""

    @pytest.mark.parametrize("by", ["patch", "reviewed edit"])
    def test_a_confirmation(self, client: TestClient, source: str, by: str) -> None:
        row = _filed(source)
        _confirm(client, row, by)
        _forget_category_selected()
        _check(client, row, None, by_person=True)
        assert _commit_history(client, row) == UTILITIES

    def test_a_payee_only_edit(self, client: TestClient, source: str) -> None:
        row = _filed(source)
        _ok(client.patch(f"/transactions/{row}", json={"payee": "City Power"}))
        _forget_category_selected()
        _check(client, row, None, by_person=True)
        assert _commit_history(client, row) == UTILITIES


def _prune_audit_log() -> None:
    from datetime import UTC, datetime, timedelta

    from purser import audit

    assert audit.prune_expired(datetime.now(UTC) + timedelta(days=3650)) > 0
    with _session() as session:
        assert session.scalars(select(AuditLog.id)).first() is None


@SOURCES
@pytest.mark.parametrize("how", ["patch", "reviewed edit", "refiled and back"])
def test_a_choice_whose_record_was_pruned_survives_a_match(
    client: TestClient, source: str, how: str
) -> None:
    row = _filed(source)
    if how == "refiled and back":
        for category in (DINING, UTILITIES):
            _ok(client.patch(f"/transactions/{row}", json={"category": category}))
    else:
        _confirm(client, row, how)
    _prune_audit_log()
    entry = _entry(client, category=DINING)
    _ok(client.post("/matching/match", json={"expected_id": entry, "posted_id": row}))
    assert _ok(client.get(f"/transactions/{row}"))["category_path"] == UTILITIES


class TestAPersonsChoiceStaysTheirs:
    def test_a_reviewed_edit_of_the_category(self, client: TestClient) -> None:
        row = _filed("rule")
        _edit(client, row, {"category": DINING})
        _check(client, row, None, by_person=True)

    def test_undo_gives_back_the_persons_earlier_choice(self, client: TestClient) -> None:
        row = _filed("rule")
        _ok(client.patch(f"/transactions/{row}", json={"category": DINING}))
        _undo(client, _edit(client, row, {"category": UTILITIES}))
        _check(client, row, None, by_person=True)

    def test_a_pending_row_a_person_refiled_after_a_rule(self, client: TestClient) -> None:
        row = _filed("rule", status="pending")
        _ok(client.patch(f"/transactions/{row}", json={"category": DINING}))
        _check(client, row, "person", by_person=True)

    def test_a_pending_row_made_a_transfer_and_changed_back(self, client: TestClient) -> None:
        row = _filed("rule", status="pending")
        _ok(client.patch(f"/transactions/{row}", json={"category": f"[{SAVINGS}]"}))
        body = {"category": UTILITIES, "account": CHECKING}
        _ok(client.patch(f"/transactions/{row}", json=body))
        _check(client, row, None, by_person=True)

    @pytest.mark.parametrize("second", [DINING, UTILITIES])
    def test_removing_a_split_names_the_category(self, client: TestClient, second: str) -> None:
        row = _filed("rule")
        self._split_and_back(client, row, second)

    def test_removing_a_pending_entrys_split(self, client: TestClient) -> None:
        from purser import categorize, ledger

        row = _entry(client, category=UNCATEGORIZED)
        with _session() as session:
            categorize._apply_category(
                session,
                ledger.get_transaction(session, uuid.UUID(live_revision_id(row))),
                ledger.resolve_account(session, UTILITIES).id,
                provenance={"source": "rule"},
                actor_token_id=None,
                token=None,
            )
            session.commit()
        self._split_and_back(client, row, DINING, history=False)

    def _split_and_back(
        self, client: TestClient, row: str, second: str, *, history: bool = True
    ) -> None:
        lines = [
            {"category": UTILITIES, "amount": "-20.00"},
            {"category": second, "amount": "-22.00"},
        ]
        _ok(client.put(f"/transactions/{row}/split", json={"lines": lines}))
        _ok(client.delete(f"/transactions/{row}/split", params={"category": UTILITIES}))
        if history:
            _check(client, row, None, by_person=True)
            return
        with _session() as session:
            tx = session.get(Transaction, uuid.UUID(live_revision_id(row)))
            assert tx is not None
            assert hand_entries.category_chosen_by_person(session, tx) is True
            assert hand_entries.set_by_automation(session, [tx]) == set()
