# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""A person's or an agent's memo on a transaction; the description is bank
text (issue #1487, decision 413).

The memo is an annotation kept by the row's public identity: setting it on a
posted row writes no correction, it stays with the row through a correction
and the bank's posted copy of a pending row, every change is audited, and the
row's History reads the bank text the row no longer shows.

Synthetic data only, dated from the pinned clock; money as Decimal strings.
"""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from purser import db
from purser.models import AuditLog, Transaction
from tests import test_mcp
from tests.conftest import today
from tests.test_bank_snapshot import _token
from tests.test_feed import (  # noqa: F401 (fixture re-export)
    FeedHarness,
    _recent_epoch,
    feed_env,
    harness,
    payload_of,
)

live_server = test_mcp.live_server
CHECKING = "assets.checking"
SAVINGS = "assets.savings"
GROCERIES = "expenses.groceries"
DINING = "expenses.dining"


def _ok(resp: Any) -> Any:
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


@pytest.fixture
def seeded(admin_client: TestClient) -> TestClient:
    for name, type_, path in (("Checking", "checking", CHECKING), ("Savings", "savings", SAVINGS)):
        _ok(admin_client.post("/accounts", json={"name": name, "type": type_, "path": path}))
    for name, path in (("Groceries", GROCERIES), ("Dining", DINING)):
        _ok(
            admin_client.post(
                "/categories", json={"name": name, "type": "category_expense", "path": path}
            )
        )
    return admin_client


def _row(client: TestClient, status: str = "posted", **extra: Any) -> str:
    body = {
        "account": CHECKING,
        "category": GROCERIES,
        "amount": "-42.10",
        "date": (today() - timedelta(days=2)).isoformat(),
        "payee": "Example Grocer",
        "status": status,
        **extra,
    }
    return str(_ok(client.post("/transactions", json=body))["id"])


def _rows() -> int:
    with db.get_sessionmaker()() as session:
        return int(session.scalar(select(func.count()).select_from(Transaction)) or 0)


def _memo_audits() -> list[dict[str, Any]]:
    with db.get_sessionmaker()() as session:
        return [
            a.before_after or {}
            for a in session.scalars(
                select(AuditLog).where(AuditLog.action == "transaction.memo").order_by(AuditLog.seq)
            )
        ]


def _register(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    return list(_ok(client.get("/transactions", params={"account": CHECKING, **params}))["items"])


def _put(client: TestClient, tx: str, memo: str | None) -> Any:
    return client.put(f"/transactions/{tx}/memo", json={"memo": memo})


def _labels(client: TestClient, tx: str) -> list[str]:
    history = _ok(client.get(f"/transactions/{tx}/history"))
    return [change["label"] for change in history["changes"]]


class TestRoundTrip:
    def test_a_manual_transaction_carries_its_memo(self, seeded: TestClient) -> None:
        tx = _row(seeded, "pending", memo="  Birthday cake for the office  ")
        detail = _ok(seeded.get(f"/transactions/{tx}"))
        assert detail["memo"] == "Birthday cake for the office"
        assert detail["description"] is None
        (item,) = _register(seeded, status=["pending"])
        assert item["memo"] == "Birthday cake for the office"
        assert _labels(seeded, tx)[0] == "Memo added"

    def test_a_posted_row_takes_a_memo_without_a_correction(self, seeded: TestClient) -> None:
        tx = _row(seeded)
        rows = _rows()
        assert _ok(_put(seeded, tx, "Split with a neighbour"))["memo"] == "Split with a neighbour"
        assert _ok(_put(seeded, tx, "Split with two neighbours"))["id"] == tx
        assert _rows() == rows  # no reversal, no replacement
        # A repeat changes nothing and writes no audit row.
        _ok(_put(seeded, tx, "Split with two neighbours"))
        cleared = _ok(_put(seeded, tx, None))
        assert cleared["memo"] is None
        _ok(_put(seeded, tx, "   "))  # blank is no memo: nothing changes
        assert [a["after"]["memo"] for a in _memo_audits()] == [
            "Split with a neighbour",
            "Split with two neighbours",
            None,
        ]
        assert _rows() == rows
        assert _labels(seeded, tx)[:3] == ["Memo removed", "Memo changed", "Memo added"]

    def test_patch_with_a_memo_alone_writes_no_correction(self, seeded: TestClient) -> None:
        tx = _row(seeded)
        rows = _rows()
        saved = _ok(seeded.patch(f"/transactions/{tx}", json={"memo": "Reimbursable"}))
        assert saved["memo"] == "Reimbursable"
        assert _rows() == rows

    def test_the_memo_stays_through_a_correction(self, seeded: TestClient) -> None:
        tx = _row(seeded, memo="Reimbursable")
        rows = _rows()
        corrected = _ok(
            seeded.patch(f"/transactions/{tx}", json={"category": DINING, "memo": "Team lunch"})
        )
        assert _rows() == rows + 2  # the reversal and the replacement
        assert corrected["id"] == tx
        assert corrected["category_path"] == DINING
        assert corrected["memo"] == "Team lunch"
        (item,) = _register(seeded)
        assert item["memo"] == "Team lunch"

    def test_a_memo_is_at_most_500_characters(self, seeded: TestClient) -> None:
        tx = _row(seeded)
        assert _put(seeded, tx, "x" * 501).status_code == 422
        assert _ok(_put(seeded, tx, "x" * 500))["memo"] == "x" * 500

    def test_a_voided_row_takes_no_memo(self, seeded: TestClient) -> None:
        tx = _row(seeded, "pending")
        _ok(seeded.post(f"/transactions/{tx}/void", json={}))
        refused = _put(seeded, tx, "Too late")
        assert refused.status_code in (404, 422), refused.text

    def test_a_transfer_takes_a_memo(self, seeded: TestClient) -> None:
        made = _ok(
            seeded.post(
                "/transactions/transfer",
                json={
                    "from_account": CHECKING,
                    "to_account": SAVINGS,
                    "amount": "100.00",
                    "date": today().isoformat(),
                    "memo": "Vacation fund",
                },
            )
        )
        assert made["memo"] == "Vacation fund"


class TestSearch:
    def test_plain_words_and_memo_find_the_memo(
        self, seeded: TestClient, migrated_engine: Any
    ) -> None:
        from tests.test_matching import _imported

        tx = _row(seeded, memo="Reimbursable conference dinner")
        other = _imported(seeded, migrated_engine, CHECKING, "-5.00", today(), "CONFERENCE CTR 9")

        def found(q: str) -> set[str]:
            return {i["id"] for i in _ok(seeded.get("/transactions", params={"q": q}))["items"]}

        assert found("reimbursable") == {tx}
        assert found("memo:conference") == {tx}
        assert found("desc:conference") == {other}
        assert found("payee:conference") == {other}
        assert found("conference") == {tx, other}
        _ok(_put(seeded, tx, "Personal"))
        assert found("reimbursable") == set()
        assert found("memo:personal") == {tx}


class TestHistory:
    def test_a_bank_row_shows_its_bank_text(self, harness: FeedHarness) -> None:
        harness.use_payload(
            payload_of(
                [
                    {
                        "id": "p1",
                        "posted": _recent_epoch(2),
                        "amount": "-50.00",
                        "description": "FUEL STOP 1234 ANYTOWN",
                        "pending": True,
                    }
                ]
            )
        )
        connection_id = harness.connect()
        harness.map_new(connection_id, "Demo Checking", CHECKING)
        harness.sync(connection_id)
        (pending,) = _ok(harness.client.get("/transactions", params={"status": "pending"}))["items"]
        _ok(_put(harness.client, pending["id"], "Road trip"))
        rows = _rows()

        # The bank posts it: the posted row carries the pending row's memo.
        harness.use_payload(
            payload_of(
                [
                    {
                        "id": "p2-posted",
                        "posted": _recent_epoch(1),
                        "amount": "-50.00",
                        "description": "FUEL STOP 1234 ANYTOWN ST",
                    }
                ]
            )
        )
        harness.sync(connection_id)
        assert _rows() > rows
        (posted,) = _ok(harness.client.get("/transactions", params={"status": "posted"}))["items"]
        assert posted["status"] == "posted"
        assert posted["memo"] == "Road trip"
        history = _ok(harness.client.get(f"/transactions/{posted['id']}/history"))
        assert history["created"]["source"] == "bank_feed"
        assert history["created"]["bank_text"]


class TestPrivacy:
    def test_withholding_descriptions_withholds_the_memo(
        self, seeded: TestClient, migrated_engine: Any
    ) -> None:
        from tests.test_matching import _imported

        tx = _imported(seeded, migrated_engine, CHECKING, "-5.00", today(), "EXAMPLE GROCER 0042")
        _ok(_put(seeded, tx, "Private note"))
        full = _ok(seeded.get(f"/transactions/{tx}/history"))
        assert full["created"]["bank_text"] == "EXAMPLE GROCER 0042"
        page = _ok(seeded.get("/transactions", params={"withhold": "description"}))
        assert "Private note" not in str(page)
        history = _ok(seeded.get(f"/transactions/{tx}/history", params={"withhold": "description"}))
        assert "Private note" not in str(history)
        assert history["created"].get("bank_text") is None
        assert "description" in history["withheld"]


class TestMcp:
    def test_set_memo_over_mcp(self, seeded: TestClient, live_server: test_mcp.LiveServer) -> None:
        tx = _row(seeded)
        rows = _rows()
        made, changed, repeated, read, listed, edited = test_mcp._mcp_call(
            live_server.url,
            _token(seeded, ["read", "write"]),
            [
                (
                    "create_transaction",
                    {
                        "account": CHECKING,
                        "category": GROCERIES,
                        "amount": "-9.00",
                        "date_": today().isoformat(),
                        "memo": "Snacks for the trip",
                    },
                ),
                ("set_memo", {"transaction_id": tx, "memo": "Shared with a friend"}),
                ("set_memo", {"transaction_id": tx, "memo": "Shared with a friend"}),
                ("get_transaction", {"transaction_id": tx}),
                ("search_transactions", {"q": "memo:snacks"}),
                ("update_transaction", {"transaction_id": tx, "memo": ""}),
            ],
        )
        assert changed == {"id": tx, "memo": "Shared with a friend", "changed": True}
        assert repeated["changed"] is False
        assert read["memo"] == "Shared with a friend"
        (item,) = listed["items"]
        assert item["id"] == made["id"] and item["memo"] == "Snacks for the trip"
        assert "error" not in edited
        assert _rows() == rows + 1  # the created row only: no correction
        with db.get_sessionmaker()() as session:
            from purser import memos

            assert memos.own(session, uuid.UUID(tx)) is None


class TestCarry:
    """Where a row is superseded by a row of another identity, the survivor
    takes the superseded row's memo when it has none; the undo gives it back."""

    def test_a_matched_manual_transaction_gives_the_bank_row_its_memo(
        self, seeded: TestClient, migrated_engine: Any
    ) -> None:
        from tests.test_matching import _imported

        entry = _row(seeded, "expected", memo="Dinner with friends", date=today().isoformat())
        bank = _imported(seeded, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GROCER")
        match = _ok(seeded.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
        shown = _ok(seeded.get(f"/transactions/{bank}"))
        assert shown["memo"] == "Dinner with friends"
        assert "Memo carried over" in _labels(seeded, bank)

        reopened = _ok(seeded.post(f"/matching/{match['id']}/unmatch"))["recreated_expected_id"]
        assert _ok(seeded.get(f"/transactions/{bank}"))["memo"] is None
        assert _ok(seeded.get(f"/transactions/{reopened}"))["memo"] == "Dinner with friends"

    def test_the_bank_row_keeps_a_memo_changed_after_the_match(
        self, seeded: TestClient, migrated_engine: Any
    ) -> None:
        from tests.test_matching import _imported

        entry = _row(seeded, "expected", memo="Dinner with friends", date=today().isoformat())
        bank = _imported(seeded, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GROCER")
        match = _ok(seeded.post("/matching/match", json={"expected_id": entry, "posted_id": bank}))
        _ok(_put(seeded, bank, "Dinner, paid back"))
        _ok(seeded.post(f"/matching/{match['id']}/unmatch"))
        assert _ok(seeded.get(f"/transactions/{bank}"))["memo"] == "Dinner, paid back"

    def test_a_linked_transfer_takes_the_incoming_sides_memo(self, seeded: TestClient) -> None:
        outgoing = _row(seeded, amount="-100.00", payee=None)
        incoming = _row(seeded, account=SAVINGS, amount="100.00", payee=None, memo="From the bonus")
        linked = _ok(
            seeded.post(
                "/matching/confirm-transfer",
                json={"outgoing_id": outgoing, "incoming_id": incoming},
            )
        )
        transfer = linked["merged_transaction_id"]
        assert _ok(seeded.get(f"/transactions/{transfer}"))["memo"] == "From the bonus"

        _ok(seeded.post(f"/transactions/{transfer}/unlink-transfer"))
        assert _ok(seeded.get(f"/transactions/{outgoing}"))["memo"] is None
        assert _ok(seeded.get(f"/transactions/{incoming}"))["memo"] == "From the bonus"


def _memo(stable_id: str) -> str | None:
    from purser import memos

    with db.get_sessionmaker()() as session:
        return memos.own(session, uuid.UUID(stable_id))


class TestCarryAcrossIdentities:
    """The places where a row is superseded by a row of another identity."""

    def test_a_posted_copy_with_its_own_identity_takes_the_memo(
        self, seeded: TestClient, migrated_engine: Any
    ) -> None:
        from purser.feed import reconcile
        from tests.test_matching import _imported

        pending = _imported(
            seeded, migrated_engine, CHECKING, "-9.40", today(), "EXAMPLE CAFE", status="pending"
        )
        posted = _imported(seeded, migrated_engine, CHECKING, "-9.40", today(), "EXAMPLE CAFE 01")
        _ok(_put(seeded, pending, "Coffee with a client"))
        with db.get_sessionmaker().begin() as session:
            row = session.get(Transaction, uuid.UUID(pending))
            successor = session.get(Transaction, uuid.UUID(posted))
            assert row is not None and successor is not None
            assert row.stable_id != successor.stable_id
            reconcile.void_pending(session, row, successor=successor)
        assert _memo(posted) == "Coffee with a client"
        assert "Memo carried over" in _labels(seeded, posted)

    def test_a_carried_memo_is_given_back_after_the_bank_posts_the_row(
        self, seeded: TestClient, migrated_engine: Any
    ) -> None:
        """Entry → pending bank row (match) → its posted copy with a new
        identity → unmatch: the carry's provenance follows the row."""
        from purser.feed import reconcile
        from tests.test_matching import _imported

        entry = _row(seeded, "expected", memo="Dinner with friends", date=today().isoformat())
        pending = _imported(
            seeded, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GRILL", status="pending"
        )
        match = _ok(
            seeded.post("/matching/match", json={"expected_id": entry, "posted_id": pending})
        )
        assert _memo(pending) == "Dinner with friends"
        posted = _imported(seeded, migrated_engine, CHECKING, "-42.10", today(), "EXAMPLE GRILL 7")
        with db.get_sessionmaker().begin() as session:
            row = session.get(Transaction, uuid.UUID(pending))
            successor = session.get(Transaction, uuid.UUID(posted))
            reconcile.void_pending(session, row, successor=successor)
        assert _ok(seeded.get(f"/transactions/{posted}"))["memo"] == "Dinner with friends"
        _ok(seeded.post(f"/matching/{match['id']}/unmatch"))
        assert _memo(posted) is None
        assert _memo(entry) == "Dinner with friends"

    def test_a_bank_row_absorbed_into_a_transfer_gives_it_its_memo(
        self, seeded: TestClient, migrated_engine: Any
    ) -> None:
        from datetime import timedelta as days

        from purser import ledger, splits, transaction_identity, transfers
        from tests.test_matching import _imported

        outgoing = _imported(seeded, migrated_engine, CHECKING, "-20.00", today() - days(days=2))
        transfer = _ok(
            seeded.patch(f"/transactions/{outgoing}", json={"category": f"[{SAVINGS}]"})
        )["id"]
        incoming = _imported(seeded, migrated_engine, SAVINGS, "20.00", today())
        _ok(_put(seeded, incoming, "Moving the bonus"))
        with db.get_sessionmaker().begin() as session:
            row = ledger.get_transaction(session, uuid.UUID(incoming))
            head = ledger.get_transaction(
                session, transaction_identity.resolve(session, uuid.UUID(transfer))
            )
            leg = splits.own_leg(row)
            assert leg is not None
            transfers._absorb_row(
                session,
                row=row,
                transfer=head,
                account_id=leg.account_id,
                amount=leg.amount,
                signal="explicit",
                actor_token_id=None,
            )
        assert _memo(transfer) == "Moving the bonus"

    def test_a_purge_forgets_the_memos_no_row_carries(self, seeded: TestClient) -> None:
        from purser.admin import account_delete

        kept, purged = _row(seeded, memo="Stays"), _row(seeded, memo="Goes")
        with db.get_sessionmaker().begin() as session:
            ids = list(
                session.scalars(
                    select(Transaction.id).where(Transaction.stable_id == uuid.UUID(purged))
                )
            )
            account_delete.guarded_delete(session, ids)
        assert (_memo(kept), _memo(purged)) == ("Stays", None)


class TestTradeCash:
    def test_the_bank_copy_of_trade_cash_takes_its_memo(self, db_session: Any) -> None:
        from datetime import timedelta as days

        from purser import ledger, memos
        from tests.test_holdings_cash import _broker, _hold, _symbol, _sync, _weekday_before
        from tests.test_holdings_feed_copy import _sell, _sold

        account = _broker(db_session)
        position = _hold(db_session, account, _symbol(), "100", today() - days(days=40))
        trade = _weekday_before(12)
        event = _sell(db_session, position.id, trade, "20", "50")
        purser_row = ledger.get_transaction(db_session, event.transaction_id)
        memos.set_memo(db_session, tx=purser_row, memo="Sold to rebalance", token_id=None)
        _sync(db_session, account, [_sold("s1", trade + days(days=1), "1000.00")])
        db_session.refresh(purser_row)
        holder = ledger.get_transaction(db_session, purser_row.superseded_by)
        assert holder.stable_id != purser_row.stable_id
        assert memos.own(db_session, holder.stable_id) == "Sold to rebalance"


class TestOccurrences:
    def test_an_occurrence_starts_with_its_schedules_memo_and_follows_it(
        self, seeded: TestClient
    ) -> None:
        made = _ok(
            seeded.post(
                "/schedules",
                json={
                    "name": "Gym",
                    "account": CHECKING,
                    "rrule": "FREQ=WEEKLY",
                    "dtstart": today().isoformat(),
                    "amount_type": "fixed",
                    "amount": "-60.00",
                    "category": GROCERIES,
                    "payee": "Example Gym",
                    "memo": "Family plan",
                },
            )
        )
        first, second = [
            str(i["transaction_id"])
            for i in _ok(seeded.get(f"/schedules/{made['id']}"))["instances"][:2]
        ]
        assert _ok(seeded.get(f"/transactions/{first}"))["memo"] == "Family plan"
        assert "Memo from its schedule" in _labels(seeded, first)
        first_day = _ok(seeded.get(f"/transactions/{first}"))["date"]
        found = _ok(
            seeded.get(
                "/transactions",
                params={"q": f"memo:family date:{first_day}", "status": ["expected", "pending"]},
            )
        )
        assert first in {i["id"] for i in found["items"]}
        # The person clears one occurrence's memo; it stays cleared when the
        # schedule's memo changes, and the other follows the schedule.
        _ok(_put(seeded, first, None))
        _ok(seeded.patch(f"/schedules/{made['id']}", json={"memo": "Two of us"}))
        assert _ok(seeded.get(f"/transactions/{first}"))["memo"] is None
        assert _ok(seeded.get(f"/transactions/{second}"))["memo"] == "Two of us"


class TestManualTransfer:
    def test_a_manual_transfer_has_no_generated_text(self, seeded: TestClient) -> None:
        made = _ok(
            seeded.post(
                "/transactions/transfer",
                json={
                    "from_account": CHECKING,
                    "to_account": SAVINGS,
                    "amount": "50.00",
                    "date": today().isoformat(),
                },
            )
        )
        assert made["description"] is None
        history = _ok(seeded.get(f"/transactions/{made['id']}/history"))
        assert history["created"].get("bank_text") is None
