"""A bank that changes its sign convention partway through an account's history
(issue #638 phase 1, decision 165): the mirror-identity guard on every import
path, telling the person once per original (``feed.sign_changed``, the
``sign_change`` card at level Problems, ``whats_new``), acknowledging an
episode, and the true-up's ``suspect_sign`` hint.

Synthetic data only: made-up descriptions and amounts, no institution.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser import attention, db, digest
from purser.admin import feed_repair
from purser.feed import importer, service, trueup
from purser.models import Account, Event, Posting, RawFetch, Suggestion, Transaction
from tests.conftest import now
from tests.test_brokerage_trades import _feed_broker, _fetch, _sf, _snapshot
from tests.test_feed import (
    FeedHarness,
    _last_sync_after,
    _live_rows,
    _map_typed,
    _recent_epoch,
    _serve_accounts,
    _vanished_events,
    payload_of,
)
from tests.test_feed import feed_env as feed_env
from tests.test_feed import harness as harness

EXTERNAL = "Demo Checking"
PATH = "assets.checking"


def _row(row_id: str, days_ago: int, amount: str, description: str, **extra: Any) -> dict:
    return {
        "id": row_id,
        "posted": _recent_epoch(days_ago),
        "amount": amount,
        "description": description,
        **extra,
    }


def _flipped(row: dict[str, Any], row_id: str) -> dict[str, Any]:
    """The same bank line with its raw sign flipped (and a fresh, unstable id)."""
    amount = Decimal(row["amount"])
    return {**row, "id": row_id, "amount": str(-amount)}


def _connected(harness: FeedHarness, rows: list[dict[str, Any]]) -> str:
    harness.use_payload(payload_of(rows))
    connection_id = harness.connect()
    harness.map_new(connection_id, EXTERNAL, PATH)
    harness.sync(connection_id)
    return connection_id


def _sync(harness: FeedHarness, connection_id: str, rows: list[dict[str, Any]]) -> dict:
    harness.use_payload(payload_of(rows))
    return harness.sync(connection_id)


def _events(engine: Engine, type_: str = "feed.sign_changed") -> list[dict[str, Any]]:
    with db.get_sessionmaker()() as session:
        return [
            dict(e.payload)
            for e in session.execute(
                select(Event).where(Event.type == type_).order_by(Event.at, Event.id)
            ).scalars()
        ]


def _cards() -> list[Suggestion]:
    with db.get_sessionmaker()() as session:
        rows = list(
            session.execute(
                select(Suggestion)
                .where(Suggestion.kind == "sign_change")
                .order_by(Suggestion.created_at)
            ).scalars()
        )
        for row in rows:
            session.expunge(row)
        return rows


def _ledger(engine: Engine, path: str) -> list[tuple[str, str, str, str]]:
    """Every live feed row on the account as (date, ledger amount, identity,
    status): what a replay must reproduce."""
    with engine.connect() as conn:
        return sorted(
            (str(r.date), str(r.amount), str(r.content_hash), str(r.status))
            for r in conn.execute(
                text(
                    "SELECT t.date, p.amount, t.content_hash, t.status FROM transactions t"
                    " JOIN postings p ON p.transaction_id = t.id"
                    " JOIN accounts a ON a.id = p.account_id"
                    " WHERE a.path::text = :path AND t.origin = 'import'"
                    " AND t.status IN ('posted', 'pending')"
                ),
                {"path": path},
            )
        )


def _purge_and_replay(connection_id: str, *paths: str) -> dict[str, int]:
    with db.get_sessionmaker()() as session:
        for path in paths:
            account = feed_repair.resolve_purge_account(session, path)
            feed_repair.execute_purge(
                session, account, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
        _connection, fetch_ids = feed_repair.replay_plan(session, connection_id, None)
        return feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)


class TestMirrorGuard:
    def test_a_resent_posted_row_with_the_opposite_sign_is_skipped_and_told_once(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        original = _row("a", 3, "-42.00", "PAYROLL CONTRIBUTION")
        connection_id = _connected(harness, [original])
        (held,) = _live_rows(harness, PATH)

        sync = _sync(harness, connection_id, [_flipped(original, "b")])
        assert (sync["imported"], sync["sign_changed"], sync["skipped_sign_changed"]) == (0, 1, 1)
        assert len(_live_rows(harness, PATH)) == 1
        after = _last_sync_after()
        assert after["skipped_sign_changed"] == 1
        (skip,) = after["sign_changes"]
        assert skip["original_id"] == held["id"]
        assert skip["outcome"] == "skipped"
        assert (skip["was"], skip["now"]) == ("-42.0000", "42.0000")
        assert skip["date"] == held["date"]

        (event,) = _events(migrated_engine)
        assert (event["count"], event["skipped"], event["imported"]) == (1, 1, 0)
        assert event["account"] == PATH
        (card,) = _cards()
        assert card.status == "open" and card.draft["count"] == 1
        assert card.draft["pairs"][0]["original_id"] == held["id"]
        assert event["suggestion_id"] == str(card.id)

        # The bank keeps re-sending it: skipped every time, told only once.
        again = _sync(harness, connection_id, [_flipped(original, "c")])
        assert (again["imported"], again["skipped_sign_changed"]) == (0, 1)
        assert len(_events(migrated_engine)) == 1
        (card,) = _cards()
        assert card.seen_count == 1 and card.draft["count"] == 1

    def test_identity_is_the_raw_amount_whatever_feed_invert_says(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """feed_invert applies after hashing (decision 43): on an inverted
        account the original's ledger amount is +42.00, and the bank's flip
        is still caught on the raw bytes."""
        original = _row("a", 3, "-42.00", "PAYROLL CONTRIBUTION")
        harness.use_payload(payload_of([]))
        connection_id = harness.connect()
        account = harness.map_new(connection_id, EXTERNAL, PATH)
        resp = harness.client.patch(
            f"/accounts/{account['account_id']}", json={"feed_invert": True}
        )
        assert resp.status_code == 200, resp.text
        _sync(harness, connection_id, [original])
        (held,) = _live_rows(harness, PATH)
        assert Decimal(held["amount"]) == Decimal("42.00")

        sync = _sync(harness, connection_id, [_flipped(original, "b")])
        assert (sync["imported"], sync["skipped_sign_changed"]) == (0, 1)
        (card,) = _cards()
        assert card.draft["feed_invert"] is True

    def test_a_same_day_purchase_and_refund_is_not_caught(self, harness: FeedHarness) -> None:
        """The payload still lists the purchase under its own identity, so
        the refund is a genuine opposite row (false positives cost money)."""
        purchase = _row("p", 2, "-19.99", "CORNER GROCER")
        connection_id = _connected(harness, [purchase])
        refund = _flipped(purchase, "r")
        sync = _sync(harness, connection_id, [purchase, refund])
        assert (sync["imported"], sync["sign_changed"]) == (1, 0)
        assert sorted(Decimal(r["amount"]) for r in _live_rows(harness, PATH)) == [
            Decimal("-19.99"),
            Decimal("19.99"),
        ]
        assert _cards() == []

    def test_two_opposite_rows_new_in_one_payload_both_import(self, harness: FeedHarness) -> None:
        """Neither came from an earlier fetch: both land, and later fetches
        that list both, or only one, change nothing."""
        connection_id = _connected(harness, [])
        charge = _row("c", 2, "-60.00", "HARDWARE STORE")
        reversal = _flipped(charge, "c2")
        first = _sync(harness, connection_id, [charge, reversal])
        assert (first["imported"], first["sign_changed"]) == (2, 0)
        again = _sync(harness, connection_id, [charge, reversal])
        assert (again["imported"], again["skipped"], again["sign_changed"]) == (0, 2, 0)
        only_one = _sync(harness, connection_id, [reversal])
        assert (only_one["imported"], only_one["sign_changed"]) == (0, 0)
        assert len(_live_rows(harness, PATH)) == 2
        assert _cards() == []

    def test_an_open_pending_original_imports_and_the_sweep_keeps_one_copy(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """Skipping beside an open pending would let the vanished-pending
        sweep void the only copy: the flipped row imports, the sweep voids
        the pending the payload no longer lists, and one row stands."""
        pending = _row("h", 2, "-75.00", "FUND PURCHASE", pending=True)
        connection_id = _connected(harness, [pending])
        (held,) = _live_rows(harness, PATH)
        assert held["status"] == "pending"

        posted = {**_flipped(pending, "h2"), "pending": False}
        sync = _sync(harness, connection_id, [posted])
        assert (sync["imported"], sync["sign_changed"], sync["skipped_sign_changed"]) == (1, 1, 0)
        assert sync["voided_pendings"] == 1
        (live,) = _live_rows(harness, PATH)
        assert (live["status"], Decimal(live["amount"])) == ("posted", Decimal("75.00"))
        original = harness.client.get(f"/transactions/{held['id']}").json()
        assert original["status"] == "void"
        assert _vanished_events(migrated_engine) == 1
        (event,) = _events(migrated_engine)
        assert (event["skipped"], event["imported"]) == (0, 1)
        assert _last_sync_after()["sign_changes"][0]["outcome"] == "imported"

    def test_a_pending_refund_against_a_posted_charge_is_not_caught(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """A pending row is dated by when it was made: a pending refund dated
        the day of a posted charge the bank no longer lists mirrors it. A real
        sign change re-sends what the bank posted, so a pending is never
        skipped (review of #801)."""
        charge = _row("c", 3, "-50.00", "SHOP")
        connection_id = _connected(harness, [charge])
        refund = {**_flipped(charge, "r"), "pending": True}
        sync = _sync(harness, connection_id, [refund])
        assert (sync["imported"], sync["sign_changed"]) == (1, 0)
        assert _cards() == [] and _events(migrated_engine) == []

    def test_a_copy_outside_the_requested_window_is_skipped_live_and_on_replay(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """A bridge that returns a row outside the requested window: the sync
        asks from 7 days back, the bank also sends a 30-day-old line flipped.
        The guard checks no window (an archived fetch has none), so the live
        import and a purge + replay both skip the copy: one ledger (review of
        #801)."""
        original = _row("a", 30, "-42.00", "PAYROLL CONTRIBUTION")
        connection_id = _connected(harness, [original])
        sync = _sync(harness, connection_id, [_flipped(original, "b")])
        assert (sync["imported"], sync["skipped_sign_changed"]) == (0, 1)
        live = _ledger(migrated_engine, PATH)
        assert len(live) == 1
        _purge_and_replay(connection_id, PATH)
        assert _ledger(migrated_engine, PATH) == live

    def test_a_voided_original_is_no_evidence(self, harness: FeedHarness) -> None:
        """A pending the sweep voided holds nothing in the ledger: the bank
        sending its line again, flipped, imports as a new row."""
        pending = _row("h", 2, "-75.00", "FUND PURCHASE", pending=True)
        connection_id = _connected(harness, [pending])
        _sync(harness, connection_id, [])  # the bank dropped it: voided as vanished
        sync = _sync(harness, connection_id, [_flipped(pending, "h2")])
        assert (sync["imported"], sync["sign_changed"]) == (1, 0)

    def test_backfill_and_map_reimport_apply_the_guard(self, harness: FeedHarness) -> None:
        # The first sync's oldest day, which a backfill's first window
        # overlaps by a day: both fetches' windows cover the line.
        days = service.FIRST_SYNC_DAYS
        original = _row("a", days, "-42.00", "PAYROLL CONTRIBUTION")
        connection_id = _connected(harness, [original])
        harness.use_payload(payload_of([_flipped(original, "b")]))
        backfill = harness.backfill(connection_id, windows=1)
        assert (backfill["imported"], backfill["sign_changed"]) == (0, 1)
        assert backfill["skipped_sign_changed"] == 1
        assert len(_live_rows(harness, PATH)) == 1


SAVINGS = "assets.savings"
SAVINGS_EXTERNAL = "Demo Savings"


def _two_accounts(harness: FeedHarness, checking: list[dict], savings: list[dict]) -> str:
    _serve_accounts(harness, {EXTERNAL: checking, SAVINGS_EXTERNAL: savings})
    connection_id = harness.connect()
    _map_typed(harness, connection_id, EXTERNAL, PATH, "checking")
    _map_typed(harness, connection_id, SAVINGS_EXTERNAL, SAVINGS, "savings")
    harness.sync(connection_id)
    return connection_id


def _resync(harness: FeedHarness, connection_id: str, checking: list, savings: list) -> dict:
    _serve_accounts(harness, {EXTERNAL: checking, SAVINGS_EXTERNAL: savings})
    return harness.sync(connection_id)


def _balance(harness: FeedHarness, path: str) -> Decimal:
    return sum((Decimal(r["amount"]) for r in _live_rows(harness, path)), Decimal(0))


def _superseded_by(row_id: str) -> str | None:
    with db.get_sessionmaker()() as session:
        row = session.get(Transaction, uuid.UUID(row_id))
        assert row is not None
        return str(row.superseded_by) if row.superseded_by else None


def _feed_row_id(engine: Engine, path: str, amount: str) -> str:
    """The import row on ``path`` for ``amount``, whatever its status."""
    with engine.connect() as conn:
        return str(
            conn.execute(
                text(
                    "SELECT t.id FROM transactions t JOIN postings p ON p.transaction_id = t.id"
                    " JOIN accounts a ON a.id = p.account_id WHERE a.path::text = :path"
                    " AND t.origin = 'import' AND t.source_fetch_id IS NOT NULL"
                    " AND p.amount = :amount"
                ),
                {"path": path, "amount": Decimal(amount)},
            ).scalar_one()
        )


class TestMergedOriginals:
    """A feed row linked into a transfer or merged into a split is void, but
    its money is still in the ledger through its successor: a flipped copy is
    skipped and told like a posted original's, naming the row a person can
    open (review of #801)."""

    def _assert_skipped(
        self, harness: FeedHarness, engine: Engine, sync: dict, original_id: str
    ) -> None:
        assert (sync["imported"], sync["sign_changed"], sync["skipped_sign_changed"]) == (0, 1, 1)
        (event,) = _events(engine)
        assert event["skipped"] == 1
        (card,) = _cards()
        assert card.draft["pairs"][0]["original_id"] == original_id
        assert harness.client.get(f"/transactions/{original_id}").status_code == 200
        (skip,) = _last_sync_after()["sign_changes"]
        assert skip["original_id"] == original_id and skip["outcome"] == "skipped"

    def test_an_auto_linked_transfer_leg(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        out = _row("t1", 3, "-500.00", "TRANSFER TO SAVINGS")
        into = _row("t2", 3, "500.00", "TRANSFER FROM CHECKING")
        connection_id = _two_accounts(harness, [out], [into])
        leg = _feed_row_id(migrated_engine, SAVINGS, "500.00")
        transfer = _superseded_by(leg)
        assert transfer is not None  # auto-linked into one transfer
        assert _balance(harness, SAVINGS) == Decimal("500.00")

        sync = _resync(harness, connection_id, [out], [_flipped(into, "t3")])
        self._assert_skipped(harness, migrated_engine, sync, transfer)
        assert _balance(harness, SAVINGS) == Decimal("500.00")

    def test_an_absorbed_row(self, harness: FeedHarness, migrated_engine: Engine) -> None:
        connection_id = _two_accounts(harness, [], [])
        resp = harness.client.post(
            "/transactions/transfer",
            json={
                "from_account": PATH,
                "to_account": SAVINGS,
                "amount": "500.00",
                "date": (now() - timedelta(days=3)).date().isoformat(),
                "status": "posted",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        into = _row("t2", 3, "500.00", "TRANSFER FROM CHECKING")
        _resync(harness, connection_id, [], [into])
        leg = _feed_row_id(migrated_engine, SAVINGS, "500.00")
        transfer = _superseded_by(leg)
        assert transfer is not None  # absorbed into the transfer
        assert len(_events(migrated_engine, "transfer.absorbed")) == 1

        sync = _resync(harness, connection_id, [], [_flipped(into, "t3")])
        self._assert_skipped(harness, migrated_engine, sync, transfer)
        assert _balance(harness, SAVINGS) == Decimal("500.00")

    def test_a_confirmed_transfer_pair(self, harness: FeedHarness, migrated_engine: Engine) -> None:
        out = _row("o1", 3, "-275.00", "ONLINE DEBIT 4411")
        into = _row("i1", 2, "275.00", "DEPOSIT 9921")
        connection_id = _two_accounts(harness, [out], [into])
        out_id = _feed_row_id(migrated_engine, PATH, "-275.00")
        in_id = _feed_row_id(migrated_engine, SAVINGS, "275.00")
        resp = harness.client.post(
            "/matching/confirm-transfer", json={"outgoing_id": out_id, "incoming_id": in_id}
        )
        assert resp.status_code == 200, resp.text
        transfer = _superseded_by(in_id)
        assert transfer is not None

        sync = _resync(harness, connection_id, [out], [_flipped(into, "i2")])
        self._assert_skipped(harness, migrated_engine, sync, transfer)
        assert _balance(harness, SAVINGS) == Decimal("275.00")

    def _merge_record(self, plan_id: str) -> str:
        """The row that carries the plan row's bank line now: the record of
        the merge that settles the split line (#1042), corrected from it."""
        with db.get_sessionmaker()() as session:
            from purser import lineage

            return str(lineage.current_rows(session, [uuid.UUID(plan_id)])[uuid.UUID(plan_id)])

    def test_a_merged_row(self, harness: FeedHarness, migrated_engine: Engine) -> None:
        for name, type_, path in (
            ("Salary", "category_income", "income.salary"),
            ("Taxes", "category_expense", "expenses.taxes"),
        ):
            harness.client.post("/categories", json={"name": name, "type": type_, "path": path})
        pay = _row("p1", 4, "2500.00", "EXAMPLE PAYROLL")
        plan = _row("k1", 3, "600.00", "PLAN CONTRIBUTION")
        connection_id = _two_accounts(harness, [pay], [plan])
        pay_id = _feed_row_id(migrated_engine, PATH, "2500.00")
        plan_id = _feed_row_id(migrated_engine, SAVINGS, "600.00")
        resp = harness.client.put(
            f"/transactions/{pay_id}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "4000.00"},
                    {"category": "expenses.taxes", "amount": "-900.00"},
                    {"category": f"[{SAVINGS}]", "amount": "-600.00", "backing_ids": [plan_id]},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        record = self._merge_record(plan_id)
        assert record != plan_id  # its category moved to the merge by a correction

        # A posted original keeps its identity through its corrections: the
        # copy is reported against it.
        sync = _resync(harness, connection_id, [pay], [_flipped(plan, "k2")])
        self._assert_skipped(harness, migrated_engine, sync, plan_id)
        assert _balance(harness, SAVINGS) == Decimal("600.00")

    def test_a_merge_redone_since_is_followed_to_its_head(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """The merge was undone and made again since (the same lines, the row
        left out and named again): the bank line's lineage leads through each
        correction to the record that stands now, and the copy is reported
        against the original that holds the identity."""
        for name, type_, path in (
            ("Salary", "category_income", "income.salary"),
            ("Taxes", "category_expense", "expenses.taxes"),
        ):
            harness.client.post("/categories", json={"name": name, "type": type_, "path": path})
        pay = _row("p1", 4, "2500.00", "EXAMPLE PAYROLL")
        plan = _row("k1", 3, "600.00", "PLAN CONTRIBUTION")
        connection_id = _two_accounts(harness, [pay], [plan])
        pay_id = _feed_row_id(migrated_engine, PATH, "2500.00")
        plan_id = _feed_row_id(migrated_engine, SAVINGS, "600.00")

        def split(on: str, backing: list[str]) -> str:
            resp = harness.client.put(
                f"/transactions/{on}/split",
                json={
                    "lines": [
                        {"category": "income.salary", "amount": "4000.00"},
                        {"category": "expenses.taxes", "amount": "-900.00"},
                        {"category": f"[{SAVINGS}]", "amount": "-600.00", "backing_ids": backing},
                    ]
                },
            )
            assert resp.status_code == 200, resp.text
            return str(resp.json()["transaction_id"])

        first = split(pay_id, [plan_id])
        first_record = self._merge_record(plan_id)
        merge_id = harness.client.get(f"/transactions/{first_record}").json()["merge"]["merge_id"]
        released = harness.client.delete(f"/merges/{merge_id}")
        assert released.status_code == 200, released.text
        from tests.test_splits import _head

        second = split(_head(first), [self._merge_record(plan_id)])
        assert second == first == pay_id
        assert self._merge_record(plan_id) != first_record
        with db.get_sessionmaker()() as session:
            from purser.schedules import chain_heads

            assert str(chain_heads(session, [uuid.UUID(plan_id)])[uuid.UUID(plan_id)]) == (
                self._merge_record(plan_id)
            )

        sync = _resync(harness, connection_id, [pay], [_flipped(plan, "k2")])
        self._assert_skipped(harness, migrated_engine, sync, plan_id)

    def test_a_merge_voided_since_is_no_evidence(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """Unlinking the transfer gives each bank line back as its own row
        (the clone holds the identity, posted): a flipped copy is skipped
        against the clone. A whole line voided since stands for nothing."""
        out = _row("t1", 3, "-500.00", "TRANSFER TO SAVINGS")
        into = _row("t2", 3, "500.00", "TRANSFER FROM CHECKING")
        connection_id = _two_accounts(harness, [out], [into])
        leg = _feed_row_id(migrated_engine, SAVINGS, "500.00")
        transfer = _superseded_by(leg)
        resp = harness.client.post(f"/transactions/{transfer}/unlink-transfer")
        assert resp.status_code == 200, resp.text
        sync = _resync(harness, connection_id, [out], [_flipped(into, "t3")])
        assert (sync["imported"], sync["skipped_sign_changed"]) == (0, 1)
        (skip,) = _last_sync_after()["sign_changes"]
        clone = harness.client.get(f"/transactions/{skip['original_id']}").json()
        assert clone["status"] == "posted" and skip["original_id"] != transfer


class TestBesideTheReDescriptionGuard:
    """Decision 74's re-description guard and the mirror guard on one
    payload. Rows are 15 days old, so every import of these fetches checks
    them for re-description (they are older than the 7-day overlap)."""

    def test_a_late_row_beside_a_flipped_original_imports_live_and_on_replay(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """The ledger holds -12.00 "Contribution"; the bank now sends it as
        +12.00, and a genuine new -12.00 "Fee" posts late on that day. The
        original is still listed (as its mirror), so the "Fee" row is no
        re-description of it and lands, on the live import and on replay."""
        original = _row("n", 15, "-12.00", "Contribution")
        connection_id = _connected(harness, [original])
        late = _row("f", 15, "-12.00", "Fee")
        sync = _sync(harness, connection_id, [_flipped(original, "n2"), late])
        assert (sync["imported"], sync["skipped_sign_changed"]) == (1, 1)
        assert sync["skipped_redescribed"] == 0
        live = _ledger(migrated_engine, PATH)
        assert sorted(row[1] for row in live) == ["-12.0000", "-12.0000"]
        totals = _purge_and_replay(connection_id, PATH)
        assert totals["skipped_redescribed"] == 0
        assert _ledger(migrated_engine, PATH) == live

    def test_a_re_description_beside_an_unrelated_flipped_row_is_still_skipped(
        self, harness: FeedHarness
    ) -> None:
        """Counting mirrors as listed protects only the flipped row's own
        original: a re-described +48.00 next to a flipped row of the same day
        and amount under another description is still skipped as
        re-described, and the flipped copy as a sign change."""
        credit = _row("r", 15, "48.00", "HARBOR BOOKS PORTLANDOR")
        dividend = _row("d", 15, "-48.00", "Dividend")
        connection_id = _connected(harness, [credit, dividend])
        redescribed = {**credit, "id": "r2", "description": "HARBOR BOOKS PORTLAND CREDIT"}
        sync = _sync(harness, connection_id, [redescribed, _flipped(dividend, "d2")])
        assert (sync["imported"], sync["skipped_redescribed"]) == (0, 1)
        assert sync["skipped_sign_changed"] == 1
        assert len(_live_rows(harness, PATH)) == 2

    def test_a_re_description_with_a_new_row_under_the_old_text_lands_twice(
        self, harness: FeedHarness
    ) -> None:
        """The accepted ambiguous payload (DESIGN §7.1): the bank re-describes
        a -20.00 "SHOP A" and, the same day, a genuine new -20.00 "SHOP A"
        posts. The new row has the original's identity, so it is taken for
        the original (skipped); the original is then listed, so the
        re-described copy is no re-description and lands. The ledger has two
        rows of -20.00, as the bank does, one under the bank's newer text in
        place of the newer row: no money is counted twice or lost."""
        original = _row("s", 15, "-20.00", "SHOP A")
        connection_id = _connected(harness, [original])
        renamed = {**original, "id": "s2", "description": "SHOP A ONLINE"}
        newer = {**original, "id": "s3"}
        sync = _sync(harness, connection_id, [renamed, newer])
        assert (sync["imported"], sync["skipped"], sync["skipped_redescribed"]) == (1, 1, 0)
        rows = _live_rows(harness, PATH)
        assert sorted(Decimal(r["amount"]) for r in rows) == [Decimal("-20.00")] * 2
        assert sorted(r["description"] for r in rows) == ["SHOP A", "SHOP A ONLINE"]


class TestEpisodes:
    def test_acknowledged_returns_only_on_a_new_original(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        first = _row("a", 4, "-42.00", "PAYROLL CONTRIBUTION")
        second = _row("x", 2, "-10.00", "ADVISORY FEE")
        connection_id = _connected(harness, [first, second])
        _sync(harness, connection_id, [_flipped(first, "b"), second])
        (card,) = _cards()

        resp = harness.client.post(f"/suggestions/{card.id}/decide", json={"decision": "accept"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["suggestion"]["status"] == "accepted"

        # The same original again: nothing new to tell.
        _sync(harness, connection_id, [_flipped(first, "c"), second])
        assert len(_events(migrated_engine)) == 1
        assert [c.status for c in _cards()] == ["accepted"]

        # Another original flips: a new episode, with only it.
        sync = _sync(harness, connection_id, [_flipped(first, "d"), _flipped(second, "y")])
        assert sync["skipped_sign_changed"] == 2
        assert len(_events(migrated_engine)) == 2
        old, new = _cards()
        assert (old.status, new.status) == ("accepted", "open")
        assert new.draft["count"] == 1
        assert new.draft["pairs"][0]["was"] == "-10.0000"

    def test_new_originals_join_the_open_card_and_end_a_snooze(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        first = _row("a", 4, "-42.00", "PAYROLL CONTRIBUTION")
        second = _row("x", 2, "-10.00", "ADVISORY FEE")
        connection_id = _connected(harness, [first, second])
        _sync(harness, connection_id, [_flipped(first, "b"), second])
        (card,) = _cards()
        resp = harness.client.post(f"/suggestions/{card.id}/decide", json={"decision": "snooze"})
        assert resp.status_code == 200, resp.text

        _sync(harness, connection_id, [_flipped(first, "c"), _flipped(second, "y")])
        (card,) = _cards()
        assert card.status == "open" and card.snooze_until is None
        assert (card.draft["count"], card.draft["skipped"]) == (2, 2)
        assert [p["was"] for p in card.draft["pairs"]] == ["-42.0000", "-10.0000"]
        assert len(_events(migrated_engine)) == 2

    def test_a_sign_change_has_nothing_to_edit(self, harness: FeedHarness) -> None:
        original = _row("a", 3, "-42.00", "PAYROLL CONTRIBUTION")
        connection_id = _connected(harness, [original])
        _sync(harness, connection_id, [_flipped(original, "b")])
        (card,) = _cards()
        resp = harness.client.post(
            f"/suggestions/{card.id}/decide",
            json={"decision": "edit_then_accept", "edits": {"count": 0}},
        )
        assert resp.status_code == 422
        assert "nothing to edit" in resp.text


class TestTellingThePerson:
    def _episode(self, harness: FeedHarness) -> tuple[str, Suggestion]:
        original = _row("a", 3, "-42.00", "PAYROLL CONTRIBUTION")
        connection_id = _connected(harness, [original])
        _sync(harness, connection_id, [_flipped(original, "b")])
        (card,) = _cards()
        return connection_id, card

    def test_needs_attention_shows_a_problem_with_its_evidence(self, harness: FeedHarness) -> None:
        _connection_id, card = self._episode(harness)
        summary = harness.client.get("/attention/summary").json()
        (row,) = [t for t in summary["types"] if t["key"] == "sign_changes"]
        assert (row["level"], row["count"], row["counted"]) == ("problem", 1, 1)
        # The inbox counts it and pages it like every kind.
        counts = harness.client.get("/suggestions/counts").json()
        assert (counts["sign_change"], counts["total"]) == (1, 1)
        page = harness.client.get("/suggestions", params={"kind": "sign_change", "limit": 2})
        assert [s["id"] for s in page.json()] == [str(card.id)]
        keys = [t["key"] for t in summary["types"]]
        assert keys.index("sign_changes") < keys.index("payment_variations")

        with db.get_sessionmaker()() as session:
            picture = attention.picture(session, kind="sign_changes")
        (group,) = picture["groups"]
        (item,) = group["items"]
        assert item["id"] == str(card.id) and item["kind"] == "sign_change"
        assert "opposite sign" in item["headline"]
        assert item["pairs"] == [
            {"date": card.draft["pairs"][0]["date"], "was": "negative", "now": "positive"}
        ]
        assert (item["rows"], item["skipped"]) == (1, 1)
        assert "attention=feed" in item["settings_url"]
        assert card.draft["account_id"] in item["settings_url"]
        assert "Reverse amounts in Bank feed settings" in item["advice"]
        (action,) = item["actions"]
        assert action == {
            "label": "Acknowledge",
            "tool": "decide_suggestion",
            "arguments": {"suggestion_id": str(card.id), "decision": "accept"},
        }

        resp = harness.client.post(
            f"/suggestions/{card.id}/decide", json={"decision": action["arguments"]["decision"]}
        )
        assert resp.status_code == 200, resp.text
        summary = harness.client.get("/attention/summary").json()
        (row,) = [t for t in summary["types"] if t["key"] == "sign_changes"]
        assert row["count"] == 0

    def test_whats_new_has_a_line(self, harness: FeedHarness) -> None:
        self._episode(harness)
        with db.get_sessionmaker()() as session:
            brief = digest.whats_new(session)
        (line,) = brief["sign_changes"]
        assert (line["account"], line["rows"], line["skipped"]) == (PATH, 1, 1)
        assert brief["sign_changes_truncated"] is False
        assert brief["suspect_true_ups"] == []


class TestReplay:
    def test_purge_and_replay_reproduce_the_ledger(
        self, harness: FeedHarness, migrated_engine: Engine
    ) -> None:
        """The guard answers the same on replay as live: a purge and replay
        lands the same rows with the same identities, and tells nobody
        again — the cards remember originals by identity, which a replay
        re-derives."""
        a = _row("a", 5, "-42.00", "PAYROLL CONTRIBUTION")
        b = _row("b", 4, "-15.00", "DIVIDEND REINVEST")
        c = _row("c", 2, "8.00", "INTEREST")
        connection_id = _connected(harness, [a, b])
        assert _sync(harness, connection_id, [_flipped(a, "a2"), b, c])["skipped_sign_changed"]
        _sync(harness, connection_id, [_flipped(a, "a3"), b, c])
        live = _ledger(migrated_engine, PATH)
        assert len(live) == 3
        events_before = len(_events(migrated_engine))

        with db.get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, PATH)
            feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
            session.commit()
            _connection, fetch_ids = feed_repair.replay_plan(session, connection_id, None)
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert _ledger(migrated_engine, PATH) == live
        assert totals["skipped_sign_changed"] == 2  # the two fetches that re-sent it
        assert len(_events(migrated_engine)) == events_before
        assert len(_cards()) == 1

        # And a live sync after the replay recognises the same original.
        after = _sync(harness, connection_id, [_flipped(a, "a4"), b, c])
        assert after["skipped_sign_changed"] == 1
        assert len(_events(migrated_engine)) == events_before


# --------------------------------------------------------------------------
# The property: an expected ledger computed without the importer
# --------------------------------------------------------------------------

CHECKING_EXT = "Prop Checking"
SAVINGS_EXT = "Prop Savings"
FLIPPABLE = ("Contribution", "Dividend", "TRANSFER FROM CHECKING")

# Base lines on checking: (days ago, description, amount, arrival fetch,
# refunded?, refund delay). Made unique by (day, description, magnitude) in
# the test, so only an explicit refund is a line's opposite.
_BASE = st.lists(
    st.tuples(
        st.integers(min_value=1, max_value=20),
        st.sampled_from(["Contribution", "Dividend", "Fee", "Cafe"]),
        st.sampled_from(["-12.00", "30.00", "-7.25", "45.00"]),
        st.integers(min_value=0, max_value=2),
        st.booleans(),
        st.integers(min_value=0, max_value=1),
    ),
    min_size=1,
    max_size=6,
)
# Transfers that auto-link: checking "TRANSFER TO SAVINGS" -x and savings
# "TRANSFER FROM CHECKING" +x on one day.
_TRANSFERS = st.lists(
    st.tuples(
        st.integers(min_value=1, max_value=20),
        st.sampled_from(["250.00", "400.00"]),
        st.integers(min_value=0, max_value=2),
    ),
    max_size=2,
)
# Each later sync's window reaches this many days back (the first: all), so
# lines age out of a window and come back into a wider one.
_WINDOWS = st.lists(st.sampled_from([7, 12, 20]), min_size=3, max_size=3)


class Line:
    """One bank line: what the bank means, independent of how it signs it."""

    def __init__(
        self, external: str, days: int, description: str, amount: str, arrival: int
    ) -> None:
        self.external = external
        self.days = days
        self.description = description
        self.amount = Decimal(amount)
        self.arrival = arrival


class TestProperties:
    @settings(
        max_examples=10, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
    )
    @given(
        base=_BASE,
        transfers=_TRANSFERS,
        windows=_WINDOWS,
        flip_from=st.integers(min_value=1, max_value=3),
        flipped=st.sampled_from(FLIPPABLE),
    )
    def test_the_ledger_holds_every_bank_line_once(
        self,
        harness: FeedHarness,
        migrated_engine: Engine,
        base: list[tuple[int, str, str, int, bool, int]],
        transfers: list[tuple[int, str, int]],
        windows: list[int],
        flip_from: int,
        flipped: str,
    ) -> None:
        """Four syncs of a checking and a savings account: base lines,
        genuine refunds (same day and description, opposite amount, arriving
        with or after the line and always listed beside it while the window
        covers them), transfers that auto-link, windows that age lines out
        and back in, and from one sync on the bank flips the sign of one
        description.

        The expectation is computed from the bank lines alone, without the
        importer: each line served at least once lands exactly once, with
        the sign the bank used the first time it was served. So per account
        (a) the identities of its import rows (any status: merged legs keep
        theirs) are exactly those first-sighting identities, computed with
        the test's own recipe, and (b) its balance is their sum: no re-sent
        copy, no lost refund or transfer leg. (c) Re-importing the last fetch
        adds nothing, and (d) purge + replay gives the same (a) and (b)."""
        from purser import ledger
        from tests.test_feed import _feed_hash

        lines: list[Line] = []
        seen: set[tuple[int, str, Decimal]] = set()
        suffix = uuid.uuid4().hex[:6]  # examples share the database
        checking_ext, savings_ext = f"{CHECKING_EXT} {suffix}", f"{SAVINGS_EXT} {suffix}"
        for days, description, amount, arrival, refunded, delay in base:
            key = (days, description, abs(Decimal(amount)))
            if key in seen:
                continue
            seen.add(key)
            lines.append(Line(checking_ext, days, description, amount, arrival))
            if refunded and description != flipped:
                refund = str(-Decimal(amount))
                lines.append(Line(checking_ext, days, description, refund, min(arrival + delay, 3)))
        transfer_days: set[int] = set()
        for days, amount, arrival in transfers:
            if days in transfer_days:
                continue
            transfer_days.add(days)
            lines.append(Line(checking_ext, days, "TRANSFER TO SAVINGS", f"-{amount}", arrival))
            lines.append(Line(savings_ext, days, "TRANSFER FROM CHECKING", amount, arrival))

        epochs = {id(line): int((now() - timedelta(days=line.days)).timestamp()) for line in lines}

        def served(fetch: int) -> list[tuple[Line, Decimal]]:
            reach = None if fetch == 0 else windows[fetch - 1]
            out = []
            for line in lines:
                if line.arrival > fetch or (reach is not None and line.days > reach):
                    continue
                sign = -1 if line.description == flipped and fetch >= flip_from else 1
                out.append((line, sign * line.amount))
            return out

        # The expectation: each line at its first sighting.
        first: dict[int, Decimal] = {}
        for fetch in range(4):
            for line, raw in served(fetch):
                first.setdefault(id(line), raw)
        expected: dict[str, tuple[set[str], Decimal]] = {
            checking_ext: (set(), Decimal(0)),
            savings_ext: (set(), Decimal(0)),
        }
        for line in lines:
            if id(line) not in first:
                continue
            raw = first[id(line)]
            identities, total = expected[line.external]
            identities.add(_feed_hash(line.external, epochs[id(line)], str(raw), line.description))
            expected[line.external] = (identities, total + raw)

        def payload(fetch: int) -> dict[str, list[dict[str, Any]]]:
            rows: dict[str, list[dict[str, Any]]] = {checking_ext: [], savings_ext: []}
            for line, raw in served(fetch):
                rows[line.external].append(
                    {
                        "id": f"unstable-{uuid.uuid4()}",
                        "posted": epochs[id(line)],
                        "amount": str(raw),
                        "description": line.description,
                    }
                )
            return rows

        paths = {checking_ext: f"assets.c{suffix}", savings_ext: f"assets.s{suffix}"}
        _serve_accounts(harness, payload(0))
        connection_id = harness.connect()
        _map_typed(harness, connection_id, checking_ext, paths[checking_ext], "checking")
        _map_typed(harness, connection_id, savings_ext, paths[savings_ext], "savings")
        harness.sync(connection_id)
        for fetch in (1, 2, 3):
            # The window starts RESYNC_OVERLAP_DAYS before the last fetch.
            back = windows[fetch - 1] - service.RESYNC_OVERLAP_DAYS
            with migrated_engine.begin() as conn:
                conn.execute(
                    text("UPDATE connections SET last_fetch_at = :at WHERE id = :id"),
                    {"at": now() - timedelta(days=back), "id": connection_id},
                )
            _serve_accounts(harness, payload(fetch))
            harness.sync(connection_id)

        def check() -> None:
            with db.get_sessionmaker()() as session:
                for external, path in paths.items():
                    account = session.execute(
                        select(Account).where(Account.path == path)
                    ).scalar_one()
                    held = set(
                        session.execute(
                            select(Transaction.content_hash)
                            .join(Posting, Posting.transaction_id == Transaction.id)
                            .where(
                                Posting.account_id == account.id,
                                Transaction.origin == "import",
                                Transaction.source_fetch_id.is_not(None),
                                Transaction.content_hash.is_not(None),
                            )
                        ).scalars()
                    )
                    identities, total = expected[external]
                    assert held == identities, external  # (a)
                    balance = ledger.account_balances(session, [account.id]).get(
                        account.id, Decimal(0)
                    )
                    assert Decimal(balance) == total, external  # (b)

        check()
        with db.get_sessionmaker()() as session:
            last = session.execute(
                select(RawFetch)
                .where(RawFetch.connection_id == uuid.UUID(connection_id))
                .order_by(RawFetch.fetched_at.desc(), RawFetch.id.desc())
                .limit(1)
            ).scalar_one()
            assert importer.import_fetch(session, last)["imported"] == 0  # (c)
            session.commit()
        check()

        with db.get_sessionmaker()() as session:
            for path in paths.values():
                account = feed_repair.resolve_purge_account(session, path)
                feed_repair.execute_purge(
                    session, account, since=None, actor_token_id=None, include_corrections=True
                )
                session.commit()
            _connection, fetch_ids = feed_repair.replay_plan(session, connection_id, None)
            feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        check()  # (d)


# --------------------------------------------------------------------------
# The true-up's suspect_sign hint
# --------------------------------------------------------------------------


def _imported(
    session: Session, account: Account, raw_fetch_id: uuid.UUID, amount: str, desc: str
) -> Transaction:
    from purser import ledger
    from purser.core import ledger as core

    category = ledger.ensure_category_path(session, "income.other", actor_token_id=None)
    return ledger.create_flat_transaction(
        session,
        account_ref=str(account.id),
        category_ref=str(category.id),
        amount=Decimal(amount),
        date=now().date() - timedelta(days=1),
        description=desc,
        requested_status=core.Status.POSTED,
        origin=core.Origin.IMPORT,
        token=None,
        source_fetch_id=raw_fetch_id,
        content_hash=f"test-{uuid.uuid4()}",
    )


def _adjust(session: Session, account: Account, raw: Any, reported: str) -> trueup.Outcome:
    _snapshot(session, account, raw, [("S0", "1000.00")])
    sf = _sf(reported, on=raw.fetched_at.date(), holdings=[("S0", "1000.00")])
    return trueup.true_up(session, account=account, sf_account=sf, raw_fetch=raw, stale_days=4)


def _adjusted_event(session: Session) -> dict[str, Any]:
    (event,) = session.execute(
        select(Event).where(Event.type == "account.balance_adjusted")
    ).scalars()
    return dict(event.payload)


class TestSuspectSign:
    def test_an_adjustment_of_twice_a_backwards_row_names_it(
        self, clean_db: None, db_session: Session
    ) -> None:
        """A contribution of 500.00 imported as -500.00: the broker's cash is
        500.00, the postings -500.00, so the true-up is +1000.00 = -2 x the
        row. The adjustment still posts; the hint names the row."""
        account, connection = _feed_broker(db_session)
        raw = _fetch(db_session, connection)
        backwards = _imported(db_session, account, raw.id, "-500.00", "CONTRIBUTION")
        out = _adjust(db_session, account, raw, "1500.00")
        assert out.status == trueup.ADJUSTED and out.amount == Decimal("1000.0000")
        payload = _adjusted_event(db_session)
        assert payload["suspect_sign"] == [str(backwards.id)]
        with db_session.begin_nested():
            brief = digest.whats_new(db_session)
        (line,) = brief["suspect_true_ups"]
        assert line["transaction_ids"] == [str(backwards.id)]
        assert line["amount"] == "1000.0000"

    def test_rows_sharing_one_description_can_explain_it_together(
        self, clean_db: None, db_session: Session
    ) -> None:
        account, connection = _feed_broker(db_session)
        raw = _fetch(db_session, connection)
        rows = [
            _imported(db_session, account, raw.id, "-250.00", "CONTRIBUTION"),
            _imported(db_session, account, raw.id, "-250.00", "Contribution"),
        ]
        _adjust(db_session, account, raw, "1500.00")
        assert sorted(_adjusted_event(db_session)["suspect_sign"]) == sorted(
            str(r.id) for r in rows
        )

    def test_a_missing_buy_row_is_no_suspect(self, clean_db: None, db_session: Session) -> None:
        """A deposit of 1500.00 whose 1000.00 buy the broker never sent gives
        -1000.00: the true-up's ordinary job, no hint."""
        account, connection = _feed_broker(db_session)
        raw = _fetch(db_session, connection)
        _imported(db_session, account, raw.id, "1500.00", "DEPOSIT")
        out = _adjust(db_session, account, raw, "1500.00")
        assert out.amount == Decimal("-1000.0000")
        assert "suspect_sign" not in _adjusted_event(db_session)

    def test_an_odd_last_place_never_rounds_into_a_match(
        self, clean_db: None, db_session: Session
    ) -> None:
        """d = +1000.0001: half of it rounds to 500.0000 (or .0001), which a
        row of -500.00 would have matched before; 2a = -d never holds."""
        account, connection = _feed_broker(db_session)
        raw = _fetch(db_session, connection)
        _imported(db_session, account, raw.id, "-500.00", "CONTRIBUTION")
        out = _adjust(db_session, account, raw, "1500.0001")
        assert out.amount == Decimal("1000.0001")
        assert "suspect_sign" not in _adjusted_event(db_session)

    def test_rows_of_another_fetch_are_not_read(self, clean_db: None, db_session: Session) -> None:
        account, connection = _feed_broker(db_session)
        earlier = _fetch(db_session, connection)
        _imported(db_session, account, earlier.id, "-500.00", "CONTRIBUTION")
        raw = _fetch(db_session, connection)
        _adjust(db_session, account, raw, "1500.00")
        assert "suspect_sign" not in _adjusted_event(db_session)
