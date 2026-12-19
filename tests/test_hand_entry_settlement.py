"""Hand entry round 2 (#824): the server refuses the transfer that loses a
side, and a matched bank row takes the hand entry's category (decision 177).
Since #1186 a hand entry matches by exact amount (decision 222), so a
proposal for one is a certain pair held for approval under "recommend", and
the refusal says to record the transfer pending (decision 223).

Synthetic data only; dates come from the pinned clock (#533). Money is
Decimal everywhere (guardrail 1).
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from tests.conftest import reset_db, today
from tests.revision_rows import exact_revision, live_revision_id, public_id

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
UTILITIES = "expenses.utilities"
DINING = "expenses.dining"
UNCATEGORIZED = "expenses.uncategorized"


def _seed(client: TestClient) -> None:
    for name, type_, path in [
        ("Checking", "checking", CHECKING),
        ("Savings", "savings", SAVINGS),
    ]:
        resp = client.post("/accounts", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    for name, path in [
        ("Utilities", UTILITIES),
        ("Dining", DINING),
        ("Uncategorized", UNCATEGORIZED),
    ]:
        resp = client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert resp.status_code == 201, resp.text


@pytest.fixture
def seeded(admin_client: TestClient) -> None:
    _seed(admin_client)


def _session() -> Session:
    from purser import db

    return db.get_sessionmaker()()


def _connect(*paths: str) -> None:
    """Give these accounts a bank feed (a connection), as mapping one would."""
    from purser.models import Account, Connection

    with _session() as session:
        conn = Connection(provider="simplefin")
        session.add(conn)
        session.flush()
        for path in paths:
            account = session.execute(select(Account).where(Account.path == path)).scalar_one()
            account.connection_id = conn.id
        session.commit()


def _feed(
    *,
    status: str = "posted",
    amount: str = "-42.00",
    payee: str | None = "CITY POWER CO",
    category: str = UNCATEGORIZED,
    days_ago: int = 0,
) -> str:
    """A bank-feed row (origin import with a fetch, decision 45), as the
    importer lands one; ``payee=None`` is a bank line with no payee."""
    from purser import crypto, ledger
    from purser.core import ledger as core
    from purser.models import Connection, RawFetch

    with _session() as session:
        conn = Connection(provider="simplefin")
        session.add(conn)
        session.flush()
        fetch = RawFetch(
            connection_id=conn.id, content_hash=uuid.uuid4().hex, payload_enc=crypto.encrypt("{}")
        )
        session.add(fetch)
        session.flush()
        tx = ledger.create_flat_transaction(
            session,
            account_ref=CHECKING,
            category_ref=category,
            amount=Decimal(amount),
            date=today() - timedelta(days=days_ago),
            payee_name=payee,
            description="SYNTHETIC FEED ROW",
            requested_status=core.Status(status),
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=fetch.id,
            content_hash=uuid.uuid4().hex,
        )
        session.commit()
        return str(tx.id)


def _entry(
    client: TestClient,
    *,
    amount: str = "-42.00",
    payee: str | None = "City Power Co",
    category: str = UTILITIES,
    days: int = 0,
    headers: dict[str, str] | None = None,
) -> str:
    body: dict[str, Any] = {
        "account": CHECKING,
        "category": category,
        "amount": amount,
        "date": (today() + timedelta(days=days)).isoformat(),
        "status": "expected",
    }
    if payee is not None:
        body["payee"] = payee
    resp = client.post("/transactions", json=body, headers=headers or {})
    assert resp.status_code == 201, resp.text
    tx_id: str = resp.json()["id"]
    return tx_id


def _detail(client: TestClient, tx_id: str) -> dict[str, Any]:
    resp = client.get(f"/transactions/{tx_id}")
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _register(client: TestClient, account: str = CHECKING) -> list[dict[str, Any]]:
    resp = client.get(
        "/transactions",
        params={"account": account, "limit": 200, "with_category_provenance": True},
    )
    assert resp.status_code == 200, resp.text
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


def _balances(client: TestClient) -> dict[str, Decimal]:
    return {
        a["path"]: Decimal(a["balance"])
        for a in client.get("/accounts", params={"include_balances": True}).json()
        if a["path"] in (CHECKING, SAVINGS)
    }


def _category_totals() -> dict[str, Decimal]:
    from purser.ledger.reporting import category_totals

    with _session() as session:
        rows = category_totals(
            session, start=today() - timedelta(days=40), end=today() + timedelta(days=40)
        )
    return {r["path"]: r["total"] for r in rows if r["total"] != 0}


def _agent_headers(client: TestClient) -> dict[str, str]:
    resp = client.post("/tokens", json={"name": "my-agent", "scopes": ["read", "write"]})
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


def _categorize_audits(row_ids: set[str]) -> list[Any]:
    from purser.models import AuditLog

    ids = [uuid.UUID(i) for i in row_ids]
    with _session() as session:
        return list(
            session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "transaction.categorize",
                    (AuditLog.entity_id.in_(ids)) | (AuditLog.replacement_id.in_(ids)),
                )
                .order_by(AuditLog.at)
            ).scalars()
        )


def _created_by(tx_id: str) -> uuid.UUID | None:
    with _session() as session:
        value: uuid.UUID | None = session.execute(
            text("SELECT created_by FROM transactions WHERE id = :i"), {"i": tx_id}
        ).scalar_one()
        return value


def _posted_snapshot() -> dict[str, tuple[str, tuple[tuple[str, str], ...]]]:
    """Every posted row's payee and postings: a posted row is never edited in
    place, so whatever settles a hand entry leaves each of these unchanged."""
    with _session() as session:
        rows = session.execute(
            text(
                "SELECT t.id::text, coalesce(t.payee_id::text, ''), p.account_id::text, "
                "p.amount::text FROM transactions t JOIN postings p ON p.transaction_id = t.id "
                "WHERE t.status = 'posted' ORDER BY 1, 3, 4"
            )
        ).all()
    snap: dict[str, tuple[str, list[tuple[str, str]]]] = {}
    for tx_id, payee, account, amount in rows:
        snap.setdefault(tx_id, (payee, []))[1].append((account, amount))
    return {k: (payee, tuple(legs)) for k, (payee, legs) in snap.items()}


def _assert_zero_sum() -> None:
    with _session() as session:
        unbalanced = session.execute(
            text(
                "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id "
                "WHERE t.status IN ('pending', 'posted') GROUP BY t.id, p.currency "
                "HAVING SUM(p.amount) <> 0"
            )
        ).all()
    assert unbalanced == []


def _settle(client: TestClient, path: str, entry: str, bank: str) -> None:
    """Settle ``entry`` against ``bank`` by one of the three paths."""
    if path == "auto":
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1, stats
    elif path == "proposal":
        # A hand entry's only fit is certain (decision 222): it is a proposal
        # while the household option holds every match for approval.
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        stats = client.post("/matching/run").json()
        assert stats["proposed"] == 1, stats
        assert client.delete("/config/auto_match").status_code == 200
        rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
        (row,) = [r for r in rows if r["transaction_id"] == entry]
        assert row["proposed_posted_id"] == public_id(bank)
        resp = client.post(f"/matching/{row['proposal_id']}/confirm")
        assert resp.status_code == 200, resp.text
    else:
        resp = client.post("/matching/match", json={"expected_id": entry, "posted_id": bank})
        assert resp.status_code == 200, resp.text
    assert exact_revision(entry)["status"] == "void"


def _head_of(client: TestClient, bank: str) -> dict[str, Any]:
    """The live row that carries ``bank``'s line now: itself, or the
    replacement of its correction."""
    with _session() as session:
        head = session.execute(
            text(
                "SELECT rep.id::text FROM transactions rev "
                "JOIN transactions rep ON rep.reverses_id = rev.id WHERE rev.reverses_id = :b"
            ),
            {"b": bank},
        ).scalar_one_or_none()
    return _detail(client, head or bank)


# The bank's own words for the charge on the proposal path: the payee plays
# no part in matching a hand entry (decision 222), so either text settles.
PROPOSAL_TEXT = "POS DEBIT CITYPOWER #77 SPRINGFIELD"


def _bank_payee(path: str) -> str:
    return PROPOSAL_TEXT if path == "proposal" else "CITY POWER CO"


# ---------------------------------------------------------------------------
# Item 1: the server refuses the transfer that would lose a side
# ---------------------------------------------------------------------------


class TestOneSidedTransferRefused:
    REFUSAL = (
        "Only Checking's bank sends a row for this transfer, so this can't wait for the bank. "
        "Record it as pending: it counts on both accounts now, and the bank's row on Checking "
        "joins it when it arrives."
    )

    def _transfer(
        self, client: TestClient, status: str = "expected", src: str = CHECKING, dst: str = SAVINGS
    ) -> Any:
        return client.post(
            "/transactions/transfer",
            json={
                "from_account": src,
                "to_account": dst,
                "amount": "80.00",
                "date": today().isoformat(),
                "payee": "Monthly savings",
                "status": status,
            },
        )

    def test_create_refuses_a_feed_on_one_side_only(self, seeded: None, client: TestClient) -> None:
        _connect(CHECKING)
        resp = self._transfer(client)
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == self.REFUSAL
        # Money into the fed account: the same words, the fed account named.
        resp = self._transfer(client, src=SAVINGS, dst=CHECKING)
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == self.REFUSAL
        assert client.get("/transactions", params={"status": ["expected"]}).json()["items"] == []

    def test_create_refuses_an_agent_too(self, seeded: None, client: TestClient) -> None:
        _connect(SAVINGS)
        resp = client.post(
            "/transactions/transfer",
            headers=_agent_headers(client),
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "80.00",
                "date": today().isoformat(),
                "status": "expected",
            },
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"].startswith("Only Savings's bank sends a row")
        assert "Record it as pending" in resp.json()["detail"]
        assert "the bank's row on Savings joins it" in resp.json()["detail"]

    @pytest.mark.parametrize("fed", [(), (CHECKING, SAVINGS)])
    def test_create_takes_both_sides_fed_or_neither(
        self, seeded: None, client: TestClient, fed: tuple[str, ...]
    ) -> None:
        if fed:
            _connect(*fed)
        assert self._transfer(client).status_code == 201

    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_create_takes_a_row_that_does_not_wait(
        self, seeded: None, client: TestClient, status: str
    ) -> None:
        _connect(CHECKING)
        assert self._transfer(client, status=status).status_code == 201

    def test_a_schedule_instance_is_not_this_rule_s(self, seeded: None, client: TestClient) -> None:
        """A scheduled transfer between a fed and an unfed account still
        materializes its expected instance (decision 65 covers it)."""
        _connect(CHECKING)
        resp = client.post(
            "/schedules",
            json={
                "name": "Monthly savings",
                "account": CHECKING,
                "counterparty_account": SAVINGS,
                "rrule": "FREQ=MONTHLY",
                "amount": "-80.00",
            },
        )
        assert resp.status_code == 201, resp.text
        instances = client.get(f"/schedules/{resp.json()['id']}").json()["instances"]
        assert instances and _detail(client, instances[0]["transaction_id"])["is_transfer"]

    def test_a_file_import_s_uncleared_transfer_is_not_refused(self, seeded: None) -> None:
        """The QIF/CSV import writes an uncleared transfer as an expected row of
        origin import: not a hand entry, and refusing it would fail the import."""
        from purser import ledger
        from purser.core import ledger as core

        _connect(CHECKING)
        with _session() as session:
            tx = ledger.create_transfer(
                session,
                from_account_ref=CHECKING,
                to_account_ref=SAVINGS,
                amount=Decimal("80.00"),
                date=today(),
                requested_status=core.Status.EXPECTED,
                origin=core.Origin.IMPORT,
                token=None,
            )
            assert tx.status == "expected"
            session.rollback()

    def test_the_register_category_picker_keeps_both_sides(
        self, seeded: None, client: TestClient
    ) -> None:
        _connect(CHECKING)
        entry = _entry(client, amount="-80.00", payee="Monthly savings")
        resp = client.patch(f"/transactions/{entry}", json={"category": f"[{SAVINGS}]"})
        assert resp.status_code == 200, resp.text
        assert _detail(client, entry)["is_transfer"] is True
        bank = _feed(amount="-80.00", payee="MONTHLY SAVINGS")
        response = client.post(
            "/matching/confirm-transfer", json={"outgoing_id": entry, "incoming_id": bank}
        )
        assert response.status_code == 200, response.text
        assert _balances(client) == {CHECKING: Decimal("-80.00"), SAVINGS: Decimal("80.00")}

    def test_an_uncleared_import_row_cannot_be_made_one_sided_either(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Converting is a person's act on any expected row with no schedule,
        whatever its origin: the same side would be lost."""
        from tests.test_matching import _imported

        _connect(CHECKING)
        uncleared = _imported(
            client, migrated_engine, CHECKING, "-80.00", today(), "CHECK 1042", status="expected"
        )
        resp = client.patch(f"/transactions/{uncleared}", json={"category": f"[{SAVINGS}]"})
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == self.REFUSAL

    def test_the_picker_converts_when_both_sides_are_fed(
        self, seeded: None, client: TestClient
    ) -> None:
        _connect(CHECKING, SAVINGS)
        entry = _entry(client, amount="-80.00", payee="Monthly savings")
        resp = client.patch(f"/transactions/{entry}", json={"category": f"[{SAVINGS}]"})
        assert resp.status_code == 200, resp.text
        assert _detail(client, entry)["is_transfer"] is True

    def test_a_posted_row_still_converts_with_one_side_fed(
        self, seeded: None, client: TestClient
    ) -> None:
        """The advice itself: the bank's row, once it arrives, is made the
        transfer with the picker."""
        _connect(CHECKING)
        bank = _feed(amount="-80.00", payee="TRANSFER")
        resp = client.patch(f"/transactions/{bank}", json={"category": f"[{SAVINGS}]"})
        assert resp.status_code == 200, resp.text
        assert _balances(client) == {CHECKING: Decimal("-80.00"), SAVINGS: Decimal("80.00")}


# ---------------------------------------------------------------------------
# Item 2: a matched bank row takes the hand entry's category
# ---------------------------------------------------------------------------


class TestTheBankRowTakesTheEntrysCategory:
    @pytest.mark.parametrize("path", ["auto", "proposal", "manual"])
    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_each_settlement_path(
        self, seeded: None, client: TestClient, path: str, status: str
    ) -> None:
        entry = _entry(client)
        bank = _feed(status=status, payee=_bank_payee(path))
        assert _register(client)[0]["needs_review"] is True
        before_balances = _balances(client)
        before_posted = _posted_snapshot()

        _settle(client, path, entry, bank)

        head = _head_of(client, bank)
        assert head["category_path"] == UTILITIES
        # Posted is truth: the bank row keeps its amount, date, payee, text.
        original = _detail(client, bank)
        for field in ("date", "payee", "description"):
            assert head[field] == original[field], field
        (row,) = _register(client)
        assert row["id"] == head["id"]
        assert Decimal(row["amount"]) == Decimal("-42.00")
        assert row["needs_review"] is False
        assert row["category_source"] == "hand_entry"
        if status == "pending":
            assert head["id"] == bank  # edited in place
        else:
            # Corrected by reversal and replacement; the original untouched.
            assert head["id"] == bank
            history = client.get(f"/transactions/{bank}/history").json()
            reversal = next(
                c["reversal_revision_id"] for c in history["changes"] if c["reversal_revision_id"]
            )
            assert exact_revision(reversal)["reverses_id"] == bank
            assert head["origin"] == "human"  # the entry's author named it
        snapshot = _posted_snapshot()
        assert all(snapshot[k] == v for k, v in before_posted.items())
        assert before_balances == {CHECKING: Decimal("-84.00"), SAVINGS: Decimal(0)}
        assert _balances(client) == {CHECKING: Decimal("-42.00"), SAVINGS: Decimal(0)}
        _assert_zero_sum()
        # The match stays on the matcher's bank row (the corrected original).
        assert exact_revision(entry)["superseded_by_transaction_id"] == bank

    def test_the_audit_names_the_entry_and_its_author(
        self, seeded: None, client: TestClient
    ) -> None:
        headers = _agent_headers(client)
        entry = _entry(client, headers=headers)
        bank = _feed()
        _settle(client, "auto", entry, bank)
        head = _head_of(client, bank)
        (audit,) = _categorize_audits({bank, head["id"]})
        assert audit.actor_token_id == _created_by(entry) is not None
        after = audit.before_after["after"]
        assert after["source"] == "hand_entry"
        assert after["hand_entry_id"] == entry
        assert entry in after["reason"]
        assert after["category"] == UTILITIES
        assert head["origin"] == "agent"

    def test_budgets_move_by_the_category_only(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client)
        bank = _feed()
        assert _category_totals() == {UNCATEGORIZED: Decimal("42.00"), UTILITIES: Decimal("42.00")}
        _settle(client, "auto", entry, bank)
        assert _category_totals() == {UTILITIES: Decimal("42.00")}
        resp = client.get("/transactions/review-summary")
        assert resp.status_code == 200 and resp.json()["total"] == 0

    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_a_category_a_person_chose_stays(
        self, seeded: None, client: TestClient, status: str
    ) -> None:
        entry = _entry(client)
        bank = _feed(status=status)
        resp = client.patch(f"/transactions/{bank}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        chosen = resp.json()["id"]
        before = _posted_snapshot()
        _settle(client, "manual", entry, chosen)
        assert _head_of(client, chosen)["category_path"] == DINING
        assert _posted_snapshot() == before
        assert not [a for a in _categorize_audits({bank, chosen}) if a.before_after]

    def test_an_agent_s_category_stays(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client)
        bank = _feed(status="pending")
        resp = client.patch(
            f"/transactions/{bank}", json={"category": DINING}, headers=_agent_headers(client)
        )
        assert resp.status_code == 200, resp.text
        _settle(client, "auto", entry, bank)
        assert _detail(client, bank)["category_path"] == DINING

    def test_a_memo_is_no_choice_of_category(self, seeded: None, client: TestClient) -> None:
        """A person's memo on the bank row (decision 413) leaves the category
        the automation set: it is replaced."""
        entry = _entry(client)
        bank = _feed()
        resp = client.patch(f"/transactions/{bank}", json={"memo": "power bill"})
        assert resp.status_code == 200, resp.text
        edited = resp.json()["id"]
        _settle(client, "manual", entry, edited)
        assert _head_of(client, edited)["category_path"] == UTILITIES

    @pytest.mark.parametrize("source", ["rule", "ai", "deterministic"])
    @pytest.mark.parametrize("status", ["pending", "posted"])
    def test_a_machine_category_is_replaced(
        self, seeded: None, client: TestClient, source: str, status: str
    ) -> None:
        from purser import categorize
        from purser.models import Account, Transaction

        entry = _entry(client)
        bank = _feed(status=status)
        with _session() as session:
            row = session.get(Transaction, uuid.UUID(bank))
            dining = session.execute(select(Account).where(Account.path == DINING)).scalar_one()
            assert row is not None
            carried = categorize._apply_category(
                session,
                row,
                dining.id,
                provenance={"source": source},
                actor_token_id=None,
                token=None,
            )
            session.commit()
            machine = str(carried.id)
        assert _head_of(client, machine)["category_path"] == DINING
        _settle(client, "auto", entry, machine)
        head = _head_of(client, machine)
        assert head["category_path"] == UTILITIES
        assert _register(client)[0]["category_source"] == "hand_entry"

    def test_a_bank_row_with_no_payee_takes_the_entry_s(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client)
        bank = _feed(status="pending", payee=None)
        _settle(client, "manual", entry, bank)
        detail = _detail(client, bank)
        assert detail["payee"] == "City Power Co"
        assert detail["category_path"] == UTILITIES

    def test_a_posted_bank_row_with_no_payee_takes_it_on_the_replacement(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client)
        bank = _feed(payee=None)
        _settle(client, "manual", entry, bank)
        assert exact_revision(bank)["payee"] is None  # the original is untouched
        assert _head_of(client, bank)["payee"] == "City Power Co"

    def test_a_second_matching_run_changes_nothing(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client)
        bank = _feed()
        _settle(client, "auto", entry, bank)
        before = _posted_snapshot()
        with _session() as session:
            count = session.execute(text("SELECT count(*) FROM transactions")).scalar_one()
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 0
        assert _posted_snapshot() == before
        with _session() as session:
            assert session.execute(text("SELECT count(*) FROM transactions")).scalar_one() == count
        assert len(_categorize_audits({bank, _head_of(client, bank)["id"]})) == 1

    def test_the_replacement_settles_no_other_bill(self, seeded: None, client: TestClient) -> None:
        """The correction leaves the match on the original; the replacement
        carries the same bank line and must not settle a second entry."""
        first = _entry(client)
        bank = _feed()
        _settle(client, "auto", first, bank)
        second = _entry(client, days=1)
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 0, stats
        assert _detail(client, second)["status"] == "expected"
        head = _head_of(client, bank)["id"]
        resp = client.post("/matching/match", json={"expected_id": second, "posted_id": head})
        assert resp.status_code == 422, resp.text
        assert first in resp.json()["detail"]

    def test_undoing_the_match_gives_the_earlier_category_back(
        self, seeded: None, client: TestClient
    ) -> None:
        """Decision 189 (amending 177): the undo returns the bank row to the
        category it had before the match gave it the entry's."""
        entry = _entry(client)
        bank = _feed(status="pending")
        _settle(client, "auto", entry, bank)
        with _session() as session:
            match_id = session.execute(
                text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
                {"e": live_revision_id(entry, role="occurrence")},
            ).scalar_one()
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        assert _detail(client, bank)["category_path"] == UNCATEGORIZED
        reopened = _detail(client, resp.json()["recreated_expected_id"])
        assert reopened["status"] == "pending" and reopened["origin"] == "human"

    def test_the_posted_successor_of_a_matched_pending_takes_it_too(
        self, seeded: None, client: TestClient
    ) -> None:
        """The bank posts a pending row as a new row: the settlement follows
        it (decision 69), and so does the entry's category."""
        from purser.feed import reconcile
        from purser.models import Transaction

        entry = _entry(client)
        pending = _feed(status="pending")
        _settle(client, "auto", entry, pending)
        posted = _feed(status="posted")
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        assert exact_revision(entry)["superseded_by_transaction_id"] == posted
        (row,) = _register(client)
        assert row["category_path"] == UTILITIES
        assert row["category_source"] == "hand_entry"
        assert row["needs_review"] is False
        assert _balances(client)[CHECKING] == Decimal("-42.00")

    def test_an_entry_with_no_category_of_its_own_gives_none(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client, category=UNCATEGORIZED)
        bank = _feed(category=DINING, status="pending")
        _settle(client, "auto", entry, bank)
        assert _detail(client, bank)["category_path"] == DINING

    def test_apply_history_treats_the_entry_s_category_as_the_person_s(
        self, seeded: None, client: TestClient
    ) -> None:
        """A rule's apply-history replaces automation's categories but not a
        person's (decision 46): the category a hand entry gave is the person's."""
        entry = _entry(client)
        bank = _feed(status="pending")
        _settle(client, "auto", entry, bank)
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
        rule_id = resp.json()["id"]
        resp = client.post(f"/rules/{rule_id}/apply-history", json={"dry_run": False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["skipped_user_categorized"] == 1
        assert _detail(client, bank)["category_path"] == UTILITIES


# ---------------------------------------------------------------------------
# Round 3 (#824): the pending's person category, a corrected proposal row,
# the undone match's copy
# ---------------------------------------------------------------------------


def _post(pending: str, *, category: str = UNCATEGORIZED) -> str:
    """The bank posts ``pending``: a new posted row the reconcile step
    supersedes the pending by (decision 69), uncategorized as the feed
    lands it."""
    from purser.feed import reconcile
    from purser.models import Transaction

    posted = _feed(status="posted", category=category)
    with _session() as session:
        old = session.get(Transaction, uuid.UUID(pending))
        new = session.get(Transaction, uuid.UUID(posted))
        assert old is not None and new is not None
        reconcile.void_pending(session, old, successor=new)
        session.commit()
    return posted


class TestThePendingsPersonCategoryPosts:
    """Item 3: a person's choice on the pending row counts as a person's
    choice on its posted successor, which takes that category with a
    person's provenance — not the entry's."""

    def test_changed_after_the_entry_settled_it(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client)
        pending = _feed(status="pending")
        _settle(client, "auto", entry, pending)
        assert _detail(client, pending)["category_path"] == UTILITIES
        resp = client.patch(f"/transactions/{pending}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == pending  # a pending row is edited in place
        posted = _post(pending)
        assert exact_revision(entry)["superseded_by_transaction_id"] == posted
        (row,) = _register(client)
        assert row["id"] == _head_of(client, posted)["id"]
        assert row["category_path"] == DINING
        assert row["category_source"] == "person"
        assert row["needs_review"] is False

    def test_chosen_before_the_match(self, seeded: None, client: TestClient) -> None:
        pending = _feed(status="pending")
        resp = client.patch(f"/transactions/{pending}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        entry = _entry(client)
        _settle(client, "auto", entry, pending)
        assert _detail(client, pending)["category_path"] == DINING
        _post(pending)
        (row,) = _register(client)
        assert row["category_path"] == DINING
        assert row["category_source"] == "person"

    def test_the_entry_s_category_still_follows_when_no_one_changed_it(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client)
        pending = _feed(status="pending")
        _settle(client, "auto", entry, pending)
        _post(pending)
        (row,) = _register(client)
        assert row["category_path"] == UTILITIES
        assert row["category_source"] == "hand_entry"

    def test_a_person_s_category_on_the_posted_row_stays(
        self, seeded: None, client: TestClient
    ) -> None:
        """The pending's choice never overrides one a person made on the
        posted row itself (the later decision about this row)."""
        from purser import matching
        from purser.feed import reconcile
        from purser.models import Transaction

        entry = _entry(client)
        pending = _feed(status="pending")
        _settle(client, "auto", entry, pending)
        assert (
            client.patch(f"/transactions/{pending}", json={"category": DINING}).status_code == 200
        )
        posted = _feed(status="posted")
        resp = client.patch(f"/transactions/{posted}", json={"category": UNCATEGORIZED})
        assert resp.status_code == 200, resp.text
        resp = client.patch(f"/transactions/{resp.json()['id']}", json={"category": UTILITIES})
        assert resp.status_code == 200, resp.text
        head = resp.json()["id"]
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            live = matching.live_match_on(session, old)
            assert live is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        (row,) = _register(client)
        assert row["id"] == head
        assert row["category_path"] == UTILITIES


class TestAConfirmedProposalOnACorrectedRow:
    """Item 4: the matcher proposed the entry against X, the AI then
    recategorized X (replacement X'); confirming the proposal runs the
    carry-over on the chain's current row, so X' takes the entry's category."""

    def test_the_current_row_takes_the_entry_s_category(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser import categorize
        from purser.models import Account, Transaction

        entry = _entry(client)
        bank = _feed(payee=PROPOSAL_TEXT)
        # Held for approval (decision 222: the only fit is certain).
        assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
        stats = client.post("/matching/run").json()
        assert stats["proposed"] == 1, stats
        with _session() as session:
            row = session.get(Transaction, uuid.UUID(bank))
            dining = session.execute(select(Account).where(Account.path == DINING)).scalar_one()
            assert row is not None
            corrected = categorize._apply_category(
                session,
                row,
                dining.id,
                provenance={"source": "ai"},
                actor_token_id=None,
                token=None,
            )
            session.commit()
            ai_row = str(corrected.id)
        assert ai_row != bank
        rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
        (proposal,) = [r for r in rows if r["transaction_id"] == entry]
        resp = client.post(f"/matching/{proposal['proposal_id']}/confirm")
        assert resp.status_code == 200, resp.text
        (row,) = _register(client)
        assert row["category_path"] == UTILITIES
        assert row["category_source"] == "hand_entry"
        _assert_zero_sum()


def _ai_categorizes(tx_id: str, category: str) -> str:
    """The AI classifier sets ``tx_id``'s category (automation's
    ``transaction.categorize``); returns the row that carries it."""
    from purser import categorize
    from purser.models import Account, Transaction

    with _session() as session:
        row = session.get(Transaction, uuid.UUID(tx_id))
        target = session.execute(select(Account).where(Account.path == category)).scalar_one()
        assert row is not None
        carried = categorize._apply_category(
            session, row, target.id, provenance={"source": "ai"}, actor_token_id=None, token=None
        )
        session.commit()
        return str(carried.id)


def _apply_dining_rule(client: TestClient) -> dict[str, Any]:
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
    result: dict[str, Any] = resp.json()
    return result


class TestAPersonsCategoryAlreadyOnTheRow:
    """Round 4 item 4: when the bank row already carries the category the
    person chose — the entry's, or the one they chose on the pending — no
    ledger write is needed, but the choice is still recorded as theirs (a
    provenance-only ``transaction.categorize``). Before, nothing was
    written, the row's latest categorization stayed automation's, and a
    rule's apply-history replaced the person's choice."""

    def test_the_entry_s_category_already_there(self, seeded: None, client: TestClient) -> None:
        entry = _entry(client)
        pending = _feed(status="pending")
        assert _ai_categorizes(pending, UTILITIES) == pending  # pending: in place
        before = _posted_snapshot()
        _settle(client, "auto", entry, pending)
        assert _posted_snapshot() == before  # no ledger write
        (row,) = _register(client)
        assert (row["category_path"], row["category_source"]) == (UTILITIES, "hand_entry")
        result = _apply_dining_rule(client)
        assert result["skipped_user_categorized"] == 1, result
        assert _detail(client, pending)["category_path"] == UTILITIES

    def test_the_entry_s_category_already_on_a_posted_row(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client)
        bank = _feed()
        head = _ai_categorizes(bank, UTILITIES)
        assert head != bank
        _settle(client, "auto", entry, bank)
        assert live_revision_id(bank) == head  # no second correction
        (row,) = _register(client)
        assert (row["id"], row["category_source"]) == (bank, "hand_entry")
        result = _apply_dining_rule(client)
        assert result["skipped_user_categorized"] == 1, result
        assert _detail(client, head)["category_path"] == UTILITIES

    def test_the_pending_s_choice_already_on_the_posted_row(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client)
        pending = _feed(status="pending")
        _settle(client, "auto", entry, pending)
        resp = client.patch(f"/transactions/{pending}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        # The bank posts it, and the AI already gave the posted row the very
        # category the person chose on the pending.
        from purser.feed import reconcile
        from purser.models import Transaction

        posted = _feed(status="posted")
        head = _ai_categorizes(posted, DINING)
        with _session() as session:
            old = session.get(Transaction, uuid.UUID(pending))
            new = session.get(Transaction, uuid.UUID(posted))
            assert old is not None and new is not None
            reconcile.void_pending(session, old, successor=new)
            session.commit()
        assert live_revision_id(posted) == head
        (row,) = _register(client)
        assert (row["id"], row["category_path"], row["category_source"]) == (
            posted,
            DINING,
            "person",
        )
        utilities = next(
            c["id"] for c in client.get("/categories").json() if c["path"] == UTILITIES
        )
        resp = client.post(
            "/rules",
            json={
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "CITY POWER",
                "category_id": utilities,
                "activate": True,
            },
        )
        assert resp.status_code in (200, 201), resp.text
        resp = client.post(f"/rules/{resp.json()['id']}/apply-history", json={"dry_run": False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["skipped_user_categorized"] == 1, resp.json()
        assert _detail(client, head)["category_path"] == DINING


class TestTheUndoneMatchsCopyKeepsItsAge:
    """Round 3 item 5, reworked in round 4 item 2: the copy an undone match
    leaves of a hand entry carries the day the entry was first entered in
    ``entered_on``, so the late rule reads that day; its ``created_at`` is
    its own creation time, so the search text cache (which finds new rows by
    ``created_at``) sees the copy at once."""

    def _entered_five_days_ago(self, client: TestClient) -> str:
        entry = _entry(client, days=-2)
        with _session() as session:
            session.execute(
                text(
                    "UPDATE transactions SET created_at = created_at - interval '5 days'"
                    " WHERE id = :i"
                ),
                {"i": entry},
            )
            session.commit()
        return entry

    @staticmethod
    def _late(client: TestClient, tx_id: str) -> bool:
        rows = client.get("/matching/unmatched", params={"direction": "expected"}).json()
        (row,) = [r for r in rows if r["transaction_id"] == tx_id]
        return bool(row["late"])

    @staticmethod
    def _undo(client: TestClient, entry: str) -> str:
        with _session() as session:
            match_id = session.execute(
                text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
                {"e": live_revision_id(entry, role="occurrence")},
            ).scalar_one()
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        copy: str = resp.json()["recreated_expected_id"]
        return copy

    def test_a_late_entry_stays_late_after_match_and_unmatch(
        self, seeded: None, client: TestClient
    ) -> None:
        from purser import clock
        from purser.models import Transaction

        entry = self._entered_five_days_ago(client)
        assert self._late(client, entry) is True
        bank = _feed(days_ago=2)
        _settle(client, "manual", entry, bank)
        copy = self._undo(client, entry)
        with _session() as session:
            original = session.get(Transaction, uuid.UUID(entry))
            reopened = session.get(Transaction, uuid.UUID(live_revision_id(copy)))
            assert original is not None and reopened is not None
            entered = clock.ledger_date(original.created_at)
            assert reopened.entered_on == entered
            assert reopened.created_at > original.created_at  # its own creation
        assert self._late(client, copy) is True

        # Undone twice: the copy of the copy still reads the first day.
        _settle(client, "manual", copy, bank)
        again = self._undo(client, copy)
        with _session() as session:
            twice = session.get(Transaction, uuid.UUID(live_revision_id(again)))
            assert twice is not None and twice.entered_on == entered
        assert self._late(client, again) is True

    def test_an_entry_recorded_ahead_stays_a_bill_recorded_ahead(
        self, seeded: None, client: TestClient
    ) -> None:
        """Dated after the day it was entered: late from the day after its
        date, no wait, on the copy as on the entry (the late SQL clause and
        the Python rule agree on it)."""
        from purser import hand_entries
        from purser.models import Transaction

        entry = _entry(client, days=3)
        with _session() as session:
            session.execute(
                text(
                    "UPDATE transactions SET created_at = created_at - interval '10 days',"
                    " date = date - 8 WHERE id = :i"
                ),
                {"i": entry},
            )
            session.commit()
        # Dated 5 days ago, entered 10 days ago: recorded ahead, late now.
        assert self._late(client, entry) is True
        bank = _feed(days_ago=5)
        _settle(client, "manual", entry, bank)
        copy = self._undo(client, entry)
        with _session() as session:
            reopened = session.get(Transaction, uuid.UUID(live_revision_id(copy)))
            assert reopened is not None and not hand_entries.waits_for_the_bank(reopened)
        assert self._late(client, copy) is True

    def test_the_search_finds_the_copy_at_once(
        self, seeded: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        """Before: the copy carried the entry's ``created_at``, behind the
        cache's watermark, so a search for the payee found only the voided
        entry until the ten-minute reconcile rebuilt the cache."""
        from purser.core.search_query import parse
        from purser.search import textcache

        entry = _entry(client, payee="Lantern Hardware")
        textcache.reset()
        try:
            store = textcache.warm()

            def found() -> set[str]:
                with _session() as session:
                    store.refresh(session)
                    ids, _ = store.match(session, parse("lantern").text)
                    session.rollback()
                assert ids is not None
                return {str(i) for i in ids}

            assert found() == {entry}
            bank = _feed(payee="LANTERN HARDWARE")
            _settle(client, "manual", entry, bank)
            copy = self._undo(client, entry)
            assert copy in found()
            # The register's own search, with the cache in place.
            items = client.get(
                "/transactions", params={"q": "lantern", "status": "hand_entered"}
            ).json()
            assert [r["id"] for r in items["items"]] == [copy]
        finally:
            textcache.reset()


class TestAnUndoneSettlementIsAutomationsRowAgain:
    """Decision 189 (amending 177's item 6 pin): a bank row a categorized
    hand entry settled is corrected with a person's origin, so while the
    match stands it carries a person's category. Undoing the match gives the
    row its earlier category back by a correction of automation's origin, so
    the line's live row is back in the transfer pool, as the bank row it was."""

    def test_the_line_is_back_in_the_transfer_pool(self, seeded: None, client: TestClient) -> None:
        from purser import lineage, matching

        entry = _entry(client)
        bank = _feed()
        _settle(client, "manual", entry, bank)
        head = _head_of(client, bank)
        assert head["id"] == bank and head["origin"] == "human"
        with _session() as session:
            match_id = session.execute(
                text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
                {"e": entry},
            ).scalar_one()
        assert client.post(f"/matching/{match_id}/unmatch").status_code == 200
        with _session() as session:
            root = uuid.UUID(bank)
            live = lineage.current_rows(session, [root])[root]
            assert str(live) != head["id"]
            rows, _ = matching.transfer_pool(session, only=[live])
            automatic, _ = matching.transfer_pool(session, only=[live], automatic=True)
        assert [r.id for r in rows] == [r.id for r in automatic] == [live]
        restored = _detail(client, str(live))
        assert restored["origin"] == "rule" and restored["category_path"] == UNCATEGORIZED


class TestTheLatestCategorizationInOneTransaction:
    """Item 6: ``audit_log.at`` is the writing transaction's start, so a
    rule's categorization and a hand entry's written in one transaction (a
    re-match inside an import) tie on it. Every reader of "the latest
    categorization" breaks the tie by the order the rows were written."""

    @pytest.mark.parametrize("last", ["hand_entry", "rule"])
    def test_the_row_written_last_decides(
        self, seeded: None, client: TestClient, last: str
    ) -> None:
        from purser import audit, hand_entries, rules
        from purser.models import Transaction

        bank = _feed(status="pending", category=UTILITIES)
        first = "rule" if last == "hand_entry" else "hand_entry"
        with _session() as session:
            for source in (first, last):
                audit.record(
                    session,
                    actor_token_id=None,
                    action="transaction.categorize",
                    entity_type="transaction",
                    entity_id=uuid.UUID(bank),
                    before={"category": UNCATEGORIZED},
                    after={"category": UTILITIES, "source": source},
                )
            session.commit()
        with _session() as session:
            ats = session.execute(
                text(
                    "SELECT DISTINCT at FROM audit_log WHERE entity_id = :i"
                    " AND action = 'transaction.categorize'"
                ),
                {"i": bank},
            ).all()
            assert len(ats) == 1  # one transaction, one ``at``
            row = session.get(Transaction, uuid.UUID(bank))
            assert row is not None
            by_person = last == "hand_entry"
            assert hand_entries.category_chosen_by_person(session, row) is by_person
            automated = rules._automation_categorized(session, [row.id])
            assert (row.id in automated) is not by_person
        (listed,) = _register(client)
        assert listed["category_source"] == last


# ---------------------------------------------------------------------------
# Property: whatever came before and however it settles, the ledger holds
# ---------------------------------------------------------------------------

PRIOR = st.sampled_from(["none", "rule", "ai", "person"])
PATHS = st.sampled_from(["auto", "proposal", "manual"])
STATUSES = st.sampled_from(["pending", "posted"])
AMOUNTS = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("9999.99"), places=2)


@settings(
    max_examples=24,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(prior=PRIOR, path=PATHS, status=STATUSES, size=AMOUNTS, lag=st.integers(0, 3))
def test_settling_a_hand_entry_keeps_the_ledger_invariants(
    migrated_engine: Engine,
    client: TestClient,
    prior: str,
    path: str,
    status: str,
    size: Decimal,
    lag: int,
) -> None:
    """Postings still sum to zero, no posted row is edited in place, real
    balances do not move, the category totals move by the category only, and
    the bank line carries the entry's category exactly when no person chose
    one — for every settlement path, bank row status and prior category."""
    from tests.conftest import ADMIN_SETUP

    reset_db(migrated_engine)
    assert client.post("/auth/setup", json=ADMIN_SETUP).status_code in (200, 201)
    _seed(client)
    amount = f"-{size}"
    entry = _entry(client, amount=amount, days=-lag)
    bank = _feed(status=status, amount=amount, payee=_bank_payee(path))
    if prior == "person":
        resp = client.patch(f"/transactions/{bank}", json={"category": DINING})
        assert resp.status_code == 200, resp.text
        bank = resp.json()["id"]
    elif prior in ("rule", "ai"):
        from purser import categorize
        from purser.models import Account, Transaction

        with _session() as session:
            row = session.get(Transaction, uuid.UUID(bank))
            dining = session.execute(select(Account).where(Account.path == DINING)).scalar_one()
            assert row is not None
            bank = str(
                categorize._apply_category(
                    session,
                    row,
                    dining.id,
                    provenance={"source": prior},
                    actor_token_id=None,
                    token=None,
                ).id
            )
            session.commit()
    before_posted = _posted_snapshot()
    before_balances = _balances(client)
    before_totals = sum(_category_totals().values(), Decimal(0))

    _settle(client, path, entry, bank)

    _assert_zero_sum()
    after_posted = _posted_snapshot()
    assert all(after_posted[k] == v for k, v in before_posted.items())
    assert before_balances[CHECKING] == -2 * size
    assert _balances(client)[CHECKING] == -size
    totals = _category_totals()
    assert before_totals == 2 * size
    assert sum(totals.values(), Decimal(0)) == size
    expected_category = DINING if prior == "person" else UTILITIES
    assert _head_of(client, bank)["category_path"] == expected_category
    assert totals == {expected_category: size}
    # A second pass is a no-op.
    client.post("/matching/run")
    assert _posted_snapshot() == after_posted


# ---------------------------------------------------------------------------
# #803 meets #824: a bank row that settled a hand entry, voided and restored
# ---------------------------------------------------------------------------


class TestASettledBankRowVoidedAndRestored:
    """A bank row that settled a hand entry, and took its category through a
    correction (decision 177), can be voided (decision 174) once the match is
    undone, and restored; one bank line still settles one bill across its
    whole chain — the original, the corrections, the void's reversal and
    zero row, and the restore's rows."""

    @staticmethod
    def _chain(bank: str) -> set[str]:
        from purser import lineage

        with _session() as session:
            root = uuid.UUID(bank)
            return {str(r) for r in lineage.correction_chains(session, [root])[root]}

    @staticmethod
    def _live_matches_on(chain: set[str]) -> list[tuple[str, str]]:
        with _session() as session:
            rows = session.execute(
                text(
                    "SELECT expected_id::text, state FROM matches WHERE posted_id::text = ANY(:c)"
                    " AND state IN ('proposed', 'confirmed')"
                ),
                {"c": list(chain)},
            ).all()
        return [(r[0], r[1]) for r in rows]

    def test_void_and_restore_after_the_match_is_undone(
        self, seeded: None, client: TestClient
    ) -> None:
        entry = _entry(client)
        bank = _feed()
        _settle(client, "auto", entry, bank)
        head = _head_of(client, bank)
        assert head["id"] == bank
        head_revision = live_revision_id(bank)
        assert head_revision != bank  # the entry's category came by a correction
        assert head["category_path"] == UTILITIES

        # The settled row is not voided while the match stands (#803's
        # refusal names the remedy); undoing the match gives the earlier
        # category back, by a correction (decision 189).
        resp = client.post(f"/transactions/{head['id']}/void", json={"reason": "information_only"})
        assert resp.status_code == 422, resp.text
        assert "unmatch match" in resp.json()["detail"]
        with _session() as session:
            match_id = session.execute(
                text("SELECT id FROM matches WHERE expected_id = :e AND state = 'confirmed'"),
                {"e": live_revision_id(entry, role="occurrence")},
            ).scalar_one()
        resp = client.post(f"/matching/{match_id}/unmatch")
        assert resp.status_code == 200, resp.text
        copy = resp.json()["recreated_expected_id"]
        from purser import lineage

        with _session() as session:
            root = uuid.UUID(bank)
            live = str(lineage.current_rows(session, [root])[root])
        assert live != head_revision
        assert _detail(client, live)["category_path"] == UNCATEGORIZED

        resp = client.post(f"/transactions/{live}/void", json={"reason": "information_only"})
        assert resp.status_code == 200, resp.text
        zero = resp.json()["voided_id"]
        assert _balances(client)[CHECKING] == Decimal("-42.00")
        _assert_zero_sum()

        # The voided line settles nothing: no pass and no person pairs the
        # entry's copy with any row of its chain, the void's rows included.
        chain = self._chain(bank)
        assert {bank, head_revision, live_revision_id(zero)} <= chain
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 0, stats
        for row in sorted(chain):
            resp = client.post("/matching/match", json={"expected_id": copy, "posted_id": row})
            assert resp.status_code == 422, (row, resp.text)
        assert _detail(client, copy)["status"] == "pending"
        assert self._live_matches_on(chain) == []

        # The hand_entered filter lists the copy alone; with the voided rows
        # asked for, the register's default view lists the zero row beside it.
        waiting = client.get(
            "/transactions", params={"account": CHECKING, "status": ["hand_entered"]}
        ).json()["items"]
        assert [r["id"] for r in waiting] == [copy]
        listed = client.get(
            "/transactions",
            params={
                "account": CHECKING,
                "status": ["pending", "posted", "hand_entered"],
                "include_voided": True,
            },
        ).json()["items"]
        assert {r["id"] for r in listed} == {copy, zero}
        hidden = client.get(
            "/transactions",
            params={"account": CHECKING, "status": ["pending", "posted", "hand_entered"]},
        ).json()["items"]
        assert [r["id"] for r in hidden] == [copy]

        # Restore: the row counts again with the category it had, and the
        # copy settles against it, giving it the entry's category again —
        # one bill on the whole chain.
        resp = client.post(f"/transactions/{zero}/restore")
        assert resp.status_code == 200, resp.text
        assert _balances(client)[CHECKING] == Decimal("-84.00")
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1, stats
        with _session() as session:
            root = uuid.UUID(bank)
            live = str(lineage.current_rows(session, [root])[root])
        assert _detail(client, live)["category_path"] == UTILITIES
        chain = self._chain(bank)
        reopened_revision = live_revision_id(copy, role="occurrence")
        assert self._live_matches_on(chain) == [(reopened_revision, "confirmed")]

        second = _entry(client, days=1)
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 0, stats
        for row in sorted(chain):
            resp = client.post("/matching/match", json={"expected_id": second, "posted_id": row})
            assert resp.status_code == 422, (row, resp.text)
        assert _detail(client, second)["status"] == "expected"
        assert self._live_matches_on(chain) == [(reopened_revision, "confirmed")]
        _assert_zero_sum()

    def test_a_matched_pending_voided_by_hand_reopens_the_entry(
        self, seeded: None, client: TestClient
    ) -> None:
        """A pending bank row that settled a hand entry (the category taken in
        place) voided through #803's route: the match is released (decision
        69), the entry's copy is a hand entry waiting again, and restoring
        the pending brings back a row it can settle against, once."""
        entry = _entry(client)
        pending = _feed(status="pending")
        _settle(client, "auto", entry, pending)
        assert _detail(client, pending)["category_path"] == UTILITIES

        resp = client.post(f"/transactions/{pending}/void")
        assert resp.status_code == 200, resp.text
        (copy,) = [
            r["id"]
            for r in client.get(
                "/transactions", params={"account": CHECKING, "status": ["hand_entered"]}
            ).json()["items"]
        ]
        assert copy == entry
        assert _detail(client, copy)["origin"] == "human"
        assert _balances(client)[CHECKING] == Decimal("-42.00")
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 0 and stats["proposed"] == 0, stats

        resp = client.post(f"/transactions/{pending}/restore")
        assert resp.status_code == 200, resp.text
        stats = client.post("/matching/run").json()
        assert stats["auto_matched"] == 1, stats
        assert exact_revision(live_revision_id(copy, role="occurrence"))["status"] == "void"
        assert _balances(client)[CHECKING] == Decimal("-42.00")
        _assert_zero_sum()
