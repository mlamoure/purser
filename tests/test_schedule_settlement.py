"""A settled bank row takes the schedule's category, undoing the match gives
the row its earlier category back, and matching runs after the scheduled
sync (#1079 parts 1, 4 and 5; decision 189, amending 177).

Synthetic data only; dates come from the pinned clock (#533). Money is
Decimal everywhere (guardrail 1).
"""

import uuid
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text

from tests.conftest import reset_db, today
from tests.revision_rows import exact_revision, live_revision_id, public_id
from tests.test_hand_entry_settlement import (
    CHECKING,
    DINING,
    SAVINGS,
    UNCATEGORIZED,
    UTILITIES,
    _agent_headers,
    _assert_zero_sum,
    _balances,
    _bank_payee,
    _categorize_audits,
    _detail,
    _entry,
    _feed,
    _posted_snapshot,
    _register,
    _seed,
    _session,
)


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed(admin_client)


def _schedule(
    client: TestClient,
    *,
    category: str | None = UTILITIES,
    counterparty: str | None = None,
    amount: str = "-42.00",
    headers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """A monthly schedule from today; (schedule id, today's occurrence id)."""
    body: dict[str, Any] = {
        "account": CHECKING,
        "rrule": "FREQ=MONTHLY",
        "dtstart": today().isoformat(),
        "amount": amount,
        "payee": "City Power Co",
    }
    if counterparty is not None:
        body["counterparty_account"] = counterparty
        body["autopost_policy"] = "wait_for_match"
    else:
        body["category"] = category
    resp = client.post("/schedules", json=body, headers=headers or {})
    assert resp.status_code == 201, resp.text
    schedule_id = resp.json()["id"]
    instances = client.get(f"/schedules/{schedule_id}").json()["instances"]
    (occurrence,) = [i for i in instances if i["date"] == today().isoformat()]
    return schedule_id, occurrence["transaction_id"]


def _head(bank: str) -> str:
    """The live row of ``bank``'s correction chain."""
    from purser import lineage

    with _session() as session:
        root = uuid.UUID(bank)
        return str(lineage.current_rows(session, [root])[root])


def _settle(
    client: TestClient, path: str, occurrence: str, bank: str, headers: dict[str, str] | None = None
) -> str:
    """Settle ``occurrence`` against ``bank``; the confirmed match's id."""
    if path == "auto":
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1, stats
    elif path == "proposal":
        stats = client.post("/matching/run").json()
        assert stats["proposed"] == 1, stats
        rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
        (row,) = [r for r in rows if r["transaction_id"] == occurrence]
        resp = client.post(f"/matching/{row['proposal_id']}/confirm", headers=headers or {})
        assert resp.status_code == 200, resp.text
    else:
        resp = client.post(
            "/matching/match",
            json={"expected_id": occurrence, "posted_id": bank},
            headers=headers or {},
        )
        assert resp.status_code == 200, resp.text
    revision = live_revision_id(occurrence, role="occurrence")
    assert exact_revision(revision)["status"] == "void"
    return _match_of(revision)


def _match_of(expected: str) -> str:
    with _session() as session:
        return str(
            session.execute(
                text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
                {"e": expected},
            ).scalar_one()
        )


def _unmatch(client: TestClient, match_id: str, headers: dict[str, str] | None = None) -> str:
    resp = client.post(f"/matching/{match_id}/unmatch", headers=headers or {})
    assert resp.status_code == 200, resp.text
    reopened: str = resp.json()["recreated_expected_id"]
    return reopened


def _live_postings(bank: str) -> list[tuple[str, str]]:
    """The live row's legs on ``bank``'s line, as (account path, amount)."""
    with _session() as session:
        rows = session.execute(
            text(
                "SELECT a.path::text, p.amount::text FROM postings p "
                "JOIN accounts a ON a.id = p.account_id WHERE p.transaction_id = :t ORDER BY 1"
            ),
            {"t": _head(bank)},
        ).all()
    return [(r[0], r[1]) for r in rows]


def _rule_categorizes(bank: str, category: str, source: str = "rule") -> str:
    """Automation (a rule, the AI) gives the bank row ``category``."""
    from purser import categorize
    from purser.models import Account, Transaction

    with _session() as session:
        row = session.get(Transaction, uuid.UUID(bank))
        target = session.execute(select(Account).where(Account.path == category)).scalar_one()
        assert row is not None
        out = str(
            categorize._apply_category(
                session,
                row,
                target.id,
                provenance={"source": source},
                actor_token_id=None,
                token=None,
            ).id
        )
        session.commit()
    return out


def _bank_for_today(status: str = "posted", **kw: Any) -> str:
    return _feed(status=status, **kw)


# ---------------------------------------------------------------------------
# Part 1: the settled bank row takes the occurrence's category
# ---------------------------------------------------------------------------


class TestTheBankRowTakesTheSchedulesCategory:
    @pytest.mark.parametrize("path", ["auto", "proposal", "manual"])
    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_each_settlement_path(
        self, seeded: None, client: TestClient, path: str, status: str
    ) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today(status=status, payee=_bank_payee(path))
        before_balances = _balances(client)
        before_posted = _posted_snapshot()

        _settle(client, path, occurrence, bank)

        head = exact_revision(_head(bank))
        assert head["category_path"] == UTILITIES
        original = exact_revision(bank)
        for field in ("date", "description"):
            assert head[field] == original[field], field
        assert head["payee"] == "City Power Co"
        (row,) = _register(client)
        assert row["id"] == bank
        assert row["needs_review"] is False
        assert row["category_source"] == "schedule"
        if status == "pending":
            assert head["id"] == bank
        else:
            assert head["id"] != bank and head["reverses_id"] is not None
        snapshot = _posted_snapshot()
        assert all(snapshot[k] == v for k, v in before_posted.items())
        assert before_balances[CHECKING] == Decimal("-84")
        assert _balances(client) == {**before_balances, CHECKING: Decimal("-42")}
        _assert_zero_sum()
        assert exact_revision(occurrence)["superseded_by_transaction_id"] == bank

    def test_the_audit_names_the_schedule_the_occurrence_and_who_confirmed(
        self, seeded: None, client: TestClient
    ) -> None:
        schedule_id, occurrence = _schedule(client)
        bank = _bank_for_today(status="pending")
        headers = _agent_headers(client)
        match_id = _settle(client, "manual", occurrence, bank, headers=headers)
        (audit,) = _categorize_audits({bank})
        after = audit.before_after["after"]
        assert after["source"] == "schedule"
        assert after["schedule_id"] == schedule_id
        assert after["occurrence_id"] == occurrence
        assert after["match_id"] == match_id
        with _session() as session:
            decided_by = session.execute(
                text("SELECT decided_by FROM matches WHERE id = :m"), {"m": match_id}
            ).scalar_one()
        assert decided_by is not None and audit.actor_token_id == decided_by

    def test_the_matcher_on_its_own_is_the_system(self, seeded: None, client: TestClient) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today()
        _settle(client, "auto", occurrence, bank)
        (audit,) = _categorize_audits({bank, _head(bank)})
        assert audit.actor_token_id is None
        assert _detail(client, _head(bank))["origin"] == "system"

    def test_the_row_history_says_it_came_from_the_schedule(
        self, seeded: None, client: TestClient
    ) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today(status="pending")
        _settle(client, "auto", occurrence, bank)
        resp = client.get(f"/transactions/{bank}/history")
        assert resp.status_code == 200, resp.text
        changes = resp.json()["changes"]
        (change,) = [c for c in changes if c.get("category_source") == "schedule"]
        assert "schedule" in change["label"].lower()

    def test_a_category_a_person_chose_stays(self, seeded: None, client: TestClient) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today(status="pending")
        resp = client.patch(f"/transactions/{bank}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        _settle(client, "auto", occurrence, bank)
        assert _detail(client, _head(bank))["category_path"] == DINING

    def test_a_rule_s_category_is_replaced(self, seeded: None, client: TestClient) -> None:
        _, occurrence = _schedule(client)
        bank = _rule_categorizes(_bank_for_today(), DINING)
        _settle(client, "auto", occurrence, bank)
        assert _detail(client, _head(bank))["category_path"] == UTILITIES

    def test_an_edited_occurrence_passes_its_own_category(
        self, seeded: None, client: TestClient
    ) -> None:
        _, occurrence = _schedule(client)
        resp = client.patch(f"/transactions/{occurrence}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        occurrence = resp.json()["id"]
        bank = _bank_for_today(status="pending")
        _settle(client, "manual", occurrence, bank)
        assert _detail(client, bank)["category_path"] == DINING

    def test_an_occurrence_with_no_category_passes_nothing(
        self, seeded: None, client: TestClient
    ) -> None:
        _, occurrence = _schedule(client, category=UNCATEGORIZED)
        bank = _rule_categorizes(_bank_for_today(status="pending"), DINING)
        _settle(client, "manual", occurrence, bank)
        assert _detail(client, bank)["category_path"] == DINING

    def test_a_transfer_schedule_is_unchanged(self, seeded: None, client: TestClient) -> None:
        _, occurrence = _schedule(client, counterparty=SAVINGS)
        bank = _bank_for_today(status="pending")
        _settle(client, "manual", occurrence, bank)
        assert _categorize_audits({bank}) == []

    def test_settling_twice_is_a_no_op(self, seeded: None, client: TestClient) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today()
        _settle(client, "auto", occurrence, bank)
        before = _posted_snapshot()
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 0
        assert _posted_snapshot() == before
        assert len(_categorize_audits({bank, _head(bank)})) == 1

    def test_apply_history_and_the_ai_leave_it_alone(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser import hand_entries, rules
        from purser.models import Transaction

        _, occurrence = _schedule(client)
        bank = _bank_for_today(status="pending")
        _settle(client, "auto", occurrence, bank)
        with _session() as session:
            row = session.get(Transaction, uuid.UUID(bank))
            assert row is not None
            assert hand_entries.category_chosen_by_person(session, row) is True
            assert rules._automation_categorized(session, [row.id]) == set()
        dining = next(c["id"] for c in client.get("/categories").json() if c["path"] == DINING)
        resp = client.post(
            "/rules",
            json={
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "CITY POWER",
                "category_id": dining,
                "activate": True,
            },
        )
        assert resp.status_code in (200, 201), resp.text
        resp = client.post(f"/rules/{resp.json()['id']}/apply-history", json={"dry_run": False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["skipped_user_categorized"] == 1
        assert _detail(client, bank)["category_path"] == UTILITIES

    def test_the_posted_successor_of_a_matched_pending_takes_it_too(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser.feed import reconcile
        from purser.models import Transaction

        _, occurrence = _schedule(client)
        pending = _bank_for_today(status="pending")
        _settle(client, "auto", occurrence, pending)
        posted = _bank_for_today(status="posted")
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        (row,) = _register(client)
        assert row["category_path"] == UTILITIES
        assert row["category_source"] == "schedule"


# ---------------------------------------------------------------------------
# Part 4: undoing the match gives the bank row its earlier category back
# ---------------------------------------------------------------------------


class TestUndoRestoresTheCategory:
    @pytest.mark.parametrize("status", ["pending", "posted"])
    @pytest.mark.parametrize("kind", ["schedule", "hand_entry"])
    def test_the_earlier_category_comes_back(
        self, seeded: None, client: TestClient, status: str, kind: str
    ) -> None:
        if kind == "schedule":
            _, entry = _schedule(client)
        else:
            entry = _entry(client)
        bank = _rule_categorizes(_bank_for_today(status=status), DINING)
        before = _live_postings(bank)
        balances = _balances(client)
        match_id = _settle(client, "manual", entry, bank)
        assert _detail(client, _head(bank))["category_path"] == UTILITIES

        _unmatch(client, match_id)

        assert _live_postings(bank) == before
        assert _balances(client) == balances
        (row,) = [r for r in _register(client) if r["id"] == public_id(bank)]
        assert row["category_path"] == DINING
        assert row["category_source"] == "rule"
        _assert_zero_sum()
        # Automation's again: a rule's apply-history may change it.
        from purser import hand_entries
        from purser.models import Transaction

        with _session() as session:
            head = session.get(Transaction, uuid.UUID(_head(bank)))
            assert head is not None
            assert hand_entries.category_chosen_by_person(session, head) is False

    def test_an_uncategorized_row_is_uncategorized_again(
        self, seeded: None, client: TestClient
    ) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today()
        match_id = _settle(client, "auto", occurrence, bank)
        _unmatch(client, match_id)
        (row,) = [r for r in _register(client) if r["id"] == public_id(bank)]
        assert row["category_path"] == UNCATEGORIZED
        assert row["needs_review"] is True
        assert row["category_source"] not in ("schedule", "hand_entry", "person")

    def test_a_category_a_person_changed_after_the_match_stays(
        self, seeded: None, client: TestClient
    ) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today(status="pending")
        match_id = _settle(client, "auto", occurrence, bank)
        resp = client.patch(f"/transactions/{bank}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        _unmatch(client, match_id)
        assert _detail(client, _head(bank))["category_path"] == DINING

    def test_a_memo_after_the_match_is_no_change_of_category(
        self, seeded: None, client: TestClient
    ) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today()
        match_id = _settle(client, "auto", occurrence, bank)
        resp = client.patch(f"/transactions/{_head(bank)}", json={"memo": "Power bill"})
        assert resp.status_code == 200, resp.text
        _unmatch(client, match_id)
        head = _detail(client, _head(bank))
        assert head["category_path"] == UNCATEGORIZED
        assert head["memo"] == "Power bill"

    def test_the_category_already_there_drops_the_person_s_provenance(
        self, seeded: None, client: TestClient
    ) -> None:
        """The rule gave the row the schedule's very category: settling only
        recorded it as the person's (provenance only); the undo records it as
        automation's again and changes nothing in the ledger."""
        from purser import hand_entries
        from purser.models import Transaction

        _, occurrence = _schedule(client)
        bank = _rule_categorizes(_bank_for_today(), UTILITIES)
        before = _posted_snapshot()
        match_id = _settle(client, "auto", occurrence, bank)
        assert _register(client)[0]["category_source"] == "schedule"
        _unmatch(client, match_id)
        assert _posted_snapshot() == before
        (row,) = [r for r in _register(client) if r["id"] == public_id(bank)]
        assert row["category_source"] == "rule"
        with _session() as session:
            head = session.get(Transaction, uuid.UUID(_head(bank)))
            assert head is not None
            assert hand_entries.category_chosen_by_person(session, head) is False

    def test_a_person_s_choice_on_the_pending_stays(self, seeded: None, client: TestClient) -> None:
        """The posted successor took the category a person chose on the
        pending: that is the person's, not the match's, and stays."""
        from purser.feed import reconcile
        from purser.models import Transaction

        _, occurrence = _schedule(client)
        pending = _bank_for_today(status="pending")
        match_id = _settle(client, "auto", occurrence, pending)
        resp = client.patch(f"/transactions/{pending}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        posted = _bank_for_today(status="posted")
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        assert _detail(client, _head(posted))["category_path"] == DINING
        _unmatch(client, match_id)
        assert _detail(client, _head(posted))["category_path"] == DINING

    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_send_back_to_review_gives_it_back_and_confirming_gives_it_again(
        self, seeded: None, client: TestClient, status: str
    ) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today(status=status)
        match_id = _settle(client, "auto", occurrence, bank)
        resp = client.post(f"/matching/{match_id}/review")
        assert resp.status_code == 200, resp.text
        assert _detail(client, _head(bank))["category_path"] == UNCATEGORIZED
        (row,) = [
            r
            for r in client.get("/matching/unmatched", params={"direction": "expected"}).json()
            if r["proposal_id"] is not None
        ]
        resp = client.post(f"/matching/{row['proposal_id']}/confirm")
        assert resp.status_code == 200, resp.text
        assert _detail(client, _head(bank))["category_path"] == UTILITIES
        _assert_zero_sum()

    def test_the_posted_successor_s_category_is_given_back(
        self, seeded: None, client: TestClient
    ) -> None:
        """The match carried from the pending to its posted successor, which
        took the schedule's category: the undo gives the successor back its
        own (uncategorized) category."""
        from purser.feed import reconcile
        from purser.models import Transaction

        _, occurrence = _schedule(client)
        pending = _bank_for_today(status="pending")
        match_id = _settle(client, "auto", occurrence, pending)
        posted = _bank_for_today(status="posted")
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        before = _balances(client)
        assert _detail(client, _head(posted))["category_path"] == UTILITIES
        _unmatch(client, match_id)
        assert _detail(client, _head(posted))["category_path"] == UNCATEGORIZED
        assert _balances(client) == {**before, CHECKING: before[CHECKING] - Decimal("42")}
        _assert_zero_sum()

    def test_settle_undo_settle_undo_on_a_posted_row(
        self, seeded: None, client: TestClient
    ) -> None:
        _, occurrence = _schedule(client)
        bank = _rule_categorizes(_bank_for_today(), DINING)
        before = _live_postings(bank)
        balances = _balances(client)
        first = _settle(client, "manual", occurrence, bank)
        reopened = _unmatch(client, first)
        assert _live_postings(bank) == before
        second = _settle(client, "manual", reopened, _head(bank))
        assert _detail(client, _head(bank))["category_path"] == UTILITIES
        _unmatch(client, second)
        assert _live_postings(bank) == before
        assert _balances(client) == balances
        (row,) = [r for r in _register(client) if r["id"] == public_id(bank)]
        assert row["category_source"] == "rule"
        _assert_zero_sum()

    def test_a_moved_category_is_still_given_back(self, seeded: None, client: TestClient) -> None:
        """The earlier category is recorded by id: moved to another path since
        the settle, it is still the one the undo gives back."""
        _, occurrence = _schedule(client)
        bank = _rule_categorizes(_bank_for_today(status="pending"), DINING)
        match_id = _settle(client, "manual", occurrence, bank)
        dining = next(c for c in client.get("/categories").json() if c["path"] == DINING)
        with _session() as session:
            session.execute(
                text("UPDATE accounts SET path = 'expenses.eating_out' WHERE id = :i"),
                {"i": dining["id"]},
            )
            session.commit()
        _unmatch(client, match_id)
        with _session() as session:
            account_id = session.execute(
                text(
                    "SELECT p.account_id::text FROM postings p JOIN accounts a "
                    "ON a.id = p.account_id WHERE p.transaction_id = :t AND a.is_virtual"
                ),
                {"t": _head(bank)},
            ).scalar_one()
        assert account_id == dining["id"]

    def test_the_reopened_occurrence_settles_again(self, seeded: None, client: TestClient) -> None:
        _, occurrence = _schedule(client)
        bank = _bank_for_today()
        match_id = _settle(client, "auto", occurrence, bank)
        reopened = _unmatch(client, match_id)
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1, stats
        assert exact_revision(live_revision_id(reopened, role="occurrence"))["status"] == "void"
        assert _detail(client, _head(bank))["category_path"] == UTILITIES
        _assert_zero_sum()


class TestUndoTakesTheBankLineFirst:
    """The lock order (§5): an undo that writes the bank row's category takes
    the bank line before the match row, as every match decision does. A
    writer holding the bank row and then asking for the match row (the feed
    voiding a matched pending, a send back to review) must not deadlock with
    it: the undo waits for the bank row and holds nothing it needs."""

    def test_a_writer_holding_the_bank_row_gets_the_match_row(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        import threading

        from purser import matching

        _, occurrence = _schedule(client)
        bank = _bank_for_today(status="pending")
        match_id = _settle(client, "auto", occurrence, bank)
        errors: list[BaseException] = []

        def undo() -> None:
            try:
                with _session() as session:
                    matching.unmatch(session, match_id=uuid.UUID(match_id), token=None)
                    session.commit()
            except BaseException as exc:  # reported to the test thread
                errors.append(exc)

        with migrated_engine.connect() as holder:
            holder.execute(
                text("SELECT id FROM transactions WHERE id = :b FOR UPDATE"), {"b": bank}
            )
            worker = threading.Thread(target=undo)
            worker.start()
            worker.join(timeout=1.0)
            assert worker.is_alive()  # waiting for the bank row
            holder.execute(text("SET LOCAL lock_timeout = '5s'"))
            holder.execute(text("SELECT id FROM matches WHERE id = :m FOR UPDATE"), {"m": match_id})
            holder.rollback()
        worker.join(timeout=30)
        assert not worker.is_alive() and errors == []
        assert _detail(client, bank)["category_path"] == UNCATEGORIZED


# ---------------------------------------------------------------------------
# Property: settle and undo keep balances and give back the exact postings
# ---------------------------------------------------------------------------

PRIOR = st.sampled_from(["none", "rule", "ai", "same"])
KINDS = st.sampled_from(["schedule", "hand_entry"])
STATUSES = st.sampled_from(["pending", "posted"])
AMOUNTS = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("9999.99"), places=2)


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(prior=PRIOR, kind=KINDS, status=STATUSES, size=AMOUNTS)
def test_settling_and_undoing_keeps_the_ledger(
    migrated_engine: Engine,
    client: TestClient,
    prior: str,
    kind: str,
    status: str,
    size: Decimal,
) -> None:
    """Settlement removes the counted estimate. Undo restores the opening
    balances and the bank line's exact postings. All postings stay balanced."""
    from tests.conftest import ADMIN_SETUP

    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed(client)
    amount = f"-{size}"
    if kind == "schedule":
        _, entry = _schedule(client, amount=amount)
    else:
        entry = _entry(client, amount=amount)
    bank = _bank_for_today(status=status, amount=amount)
    if prior in ("rule", "ai"):
        bank = _rule_categorizes(bank, DINING, source=prior)
    elif prior == "same":
        bank = _rule_categorizes(bank, UTILITIES)
    before_postings = _live_postings(bank)
    before_balances = _balances(client)

    match_id = _settle(client, "manual", entry, bank)
    _assert_zero_sum()
    assert _balances(client) == {**before_balances, CHECKING: before_balances[CHECKING] + size}
    settled = _posted_snapshot()
    client.post("/matching/run")
    assert _posted_snapshot() == settled

    _unmatch(client, match_id)
    _assert_zero_sum()
    assert _balances(client) == before_balances
    assert _live_postings(bank) == before_postings


# ---------------------------------------------------------------------------
# Part 5: matching runs after the scheduled sync, before categorization
# ---------------------------------------------------------------------------


class TestMatchingAfterTheSync:
    def test_the_row_is_settled_before_categorization_asks(
        self, seeded: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from purser import categorize, matching
        from purser.feed import service

        _, occurrence = _schedule(client)
        bank = _bank_for_today(status="pending")
        order: list[str] = []
        seen: dict[str, str] = {}
        real_matching = matching.run_matching_job
        real_categorize = categorize.run

        def run_matching_job() -> None:
            order.append("matching")
            real_matching()

        def run(session: Any, **kw: Any) -> dict[str, int]:
            order.append("categorize")
            seen["category"] = session.execute(
                text(
                    "SELECT a.path::text FROM postings p JOIN accounts a ON a.id = p.account_id "
                    "WHERE p.transaction_id = :t AND a.is_virtual"
                ),
                {"t": bank},
            ).scalar_one()
            return real_categorize(session, **kw)

        monkeypatch.setattr(service, "sync_connection", lambda *a, **kw: {})
        monkeypatch.setattr(matching, "run_matching_job", run_matching_job)
        monkeypatch.setattr(categorize, "run", run)

        service.sync_all_active()

        assert order == ["matching", "categorize"]
        assert seen["category"] == UTILITIES
        assert exact_revision(occurrence)["status"] == "void"
        assert _detail(client, bank)["category_path"] == UTILITIES


def test_nothing_settled_before_the_upgrade_changes(seeded: None, client: TestClient) -> None:
    """Go-forward only: a hand entry settled before decision 189 (its audit
    row names no earlier category) keeps its category when undone."""
    from purser.models import AuditLog

    entry = _entry(client)
    bank = _bank_for_today(status="pending")
    match_id = _settle(client, "auto", entry, bank)
    with _session() as session:
        (audit,) = session.execute(
            select(AuditLog).where(
                AuditLog.action == "transaction.categorize",
                AuditLog.entity_id == uuid.UUID(bank),
            )
        ).scalars()
        change = dict(audit.before_after)
        after = {k: v for k, v in change["after"].items() if not k.startswith("previous_")}
        audit.before_after = {**change, "after": after}
        session.commit()
    _unmatch(client, match_id)
    assert _detail(client, bank)["category_path"] == UTILITIES
