"""Guarded feed repair: purge-feed-rows + replay-archive (issue #172,
decision 45).

The round-trip test below IS the production repair rehearsal for the
feed sign inversion (#170): import a sign-wrong payload, set
feed_invert, purge, replay from the archive — amounts flip, content hashes
are preserved (hash-on-raw, decision 43), the masked re-delivery stays
deduplicated (#171), and a second replay is a no-op.
"""

import hashlib
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from purser import crypto, qif_import
from purser.admin import feed_repair
from purser.admin.feed_repair import RepairRefused
from purser.db import get_sessionmaker
from purser.feed import importer
from purser.models import Account, Posting, RawFetch, Transaction, Valuation
from tests.conftest import now, today

from .test_feed import (
    FeedHarness,
    _account_id_by_path,
    _recent_epoch,
    _set_feed_invert,
    account_of,
    multi_payload_of,
    payload_of,
)

SINGLE_QIF = """!Type:Bank
D01/15/2026
T-50.00
PGrocery Store
^
"""


@pytest.fixture
def harness(clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> FeedHarness:
    return FeedHarness(client, monkeypatch)


def _tx_rows(client: TestClient, account: str) -> list[dict]:
    return client.get(
        "/transactions", params={"account": account, "status": ["pending", "posted"]}
    ).json()["items"]


def _valuations(account_id: uuid.UUID) -> list[tuple[date, Decimal, str]]:
    with get_sessionmaker()() as session:
        rows = session.execute(
            select(Valuation.as_of, Valuation.value, Valuation.source)
            .where(Valuation.account_id == account_id)
            .order_by(Valuation.as_of, Valuation.value)
        ).all()
    return [(as_of, Decimal(value), source) for as_of, value, source in rows]


def _content_hashes(account_path: str) -> set[str]:
    with get_sessionmaker()() as session:
        account = session.execute(select(Account).where(Account.path == account_path)).scalar_one()
        return set(
            session.execute(
                select(Transaction.content_hash)
                .join(Transaction.postings)
                .where(
                    Transaction.content_hash.is_not(None),
                )
                .where(Transaction.postings.any(account_id=account.id))
            ).scalars()
        )


class TestPurge:
    def test_purge_refuses_categories_and_closed(self, harness: FeedHarness) -> None:
        harness.use_payload(payload_of([]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        resp = harness.client.post(
            "/categories",
            json={"name": "Stuff", "type": "category_expense", "path": "expenses.stuff"},
        )
        assert resp.status_code == 201, resp.text
        with get_sessionmaker()() as session, pytest.raises(RepairRefused, match="category"):
            feed_repair.resolve_purge_account(session, "expenses.stuff")
        acct_id = _account_id_by_path(harness.client, "assets.checking")
        assert harness.client.post(f"/accounts/{acct_id}/close", json={}).status_code == 200
        with get_sessionmaker()() as session, pytest.raises(RepairRefused, match="closed"):
            feed_repair.resolve_purge_account(session, "assets.checking")

    def test_purge_spares_qif_rows_and_respects_since(self, harness: FeedHarness) -> None:
        rows = [
            {"id": "t1", "posted": _recent_epoch(9), "amount": "-10.00", "description": "older"},
            {"id": "t2", "posted": _recent_epoch(2), "amount": "-20.00", "description": "newer"},
        ]
        harness.use_payload(payload_of(rows))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        assert harness.sync(cid)["imported"] == 2
        with get_sessionmaker()() as session:
            qif_import.import_qif(
                session,
                content=SINGLE_QIF,
                account_map={"__default__": "assets.checking"},
                token=None,
            )
            session.commit()
        assert len(_tx_rows(harness.client, "assets.checking")) == 3

        from datetime import timedelta

        since = today() - timedelta(days=5)
        with get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, "assets.checking")
            plan = feed_repair.purge_preflight(session, account, since)
            assert plan["doomed_count"] == 1  # only the newer feed row
            summary = feed_repair.execute_purge(session, account, since=since, actor_token_id=None)
            session.commit()
        assert summary["transactions_deleted"] == 1
        remaining = {t["description"] for t in _tx_rows(harness.client, "assets.checking")}
        assert remaining == {"older", "Grocery Store"}  # QIF row untouched

        # Full purge takes the older feed row too, still sparing QIF.
        with get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, "assets.checking")
            summary = feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
            session.commit()
        assert summary["transactions_deleted"] == 1
        remaining = {t["description"] for t in _tx_rows(harness.client, "assets.checking")}
        assert remaining == {"Grocery Store"}

    @staticmethod
    def _linked_sale(harness: FeedHarness, *, quantity: str = "10") -> dict[str, str]:
        """A brokerage account tracked by hand whose feed sent a SOLD row of
        500.00, and a sale that linked it as its cash."""
        sold_on = today() - timedelta(days=6)
        while sold_on.weekday() >= 4:
            sold_on -= timedelta(days=1)
        sold_epoch = int(
            datetime(sold_on.year, sold_on.month, sold_on.day, 15, tzinfo=UTC).timestamp()
        )
        harness.use_payload(
            payload_of(
                [{"id": "s1", "posted": sold_epoch, "amount": "500.00", "description": "SOLD"}]
            )
        )
        cid = harness.connect()
        resp = harness.client.post(
            f"/connections/{cid}/map",
            json={
                "external_id": "Demo Checking",
                "create": {"name": "Plan", "type": "brokerage", "path": "assets.plan"},
            },
        )
        assert resp.status_code == 200, resp.text
        plan = _account_id_by_path(harness.client, "assets.plan")
        assert (
            harness.client.patch(
                f"/accounts/{plan}", json={"holdings_source": "manual"}
            ).status_code
            == 200
        )
        assert harness.sync(cid)["imported"] == 1
        (sold,) = _tx_rows(harness.client, "assets.plan")
        position = harness.client.post(
            f"/accounts/{plan}/positions",
            json={
                "symbol": "ACME",
                "quantity": quantity,
                "as_of": (sold_on - timedelta(days=30)).isoformat(),
            },
        ).json()["id"]
        price = str(Decimal("500") / Decimal(quantity))
        sale = harness.client.post(
            f"/positions/{position}/events",
            json={
                "kind": "sell",
                "occurred_on": sold_on.isoformat(),
                "quantity": quantity,
                "price": price,
                "transaction_id": sold["id"],
            },
        )
        assert sale.status_code == 201, sale.text
        return {
            "cid": cid,
            "plan": plan,
            "position": position,
            "event": sale.json()["event"]["id"],
            "sold": sold["id"],
            "sold_on": sold_on.isoformat(),
            "quantity": quantity,
            "price": price,
        }

    def test_purge_refuses_a_feed_row_linked_to_a_trade(self, harness: FeedHarness) -> None:
        """A sale that linked a feed row as its cash (decision 103) is undone
        through that row's correction chain. Deleting the row and NULLing the
        chain's lineage would leave the trade impossible to reverse, so the
        purge refuses, naming the trade and the steps that work."""
        sale = self._linked_sale(harness)
        with get_sessionmaker()() as session:
            account = session.get(Account, uuid.UUID(sale["plan"]))
            assert account is not None
            assert feed_repair.purge_preflight(session, account, None)["trade_links"] == 1
            for include in (False, True):
                with pytest.raises(RepairRefused, match="reverse the trade") as refused:
                    feed_repair.execute_purge(
                        session,
                        account,
                        since=None,
                        actor_token_id=None,
                        include_corrections=include,
                    )
                message = str(refused.value)
                assert sale["event"] in message and "ACME" in message
                for step in ("reopen", "manual", "--include-corrections", "replay", "again"):
                    assert step in message, step
                session.rollback()
            # Nothing was deleted: the bank row is still the trade's cash.
            assert session.get(Transaction, uuid.UUID(sale["sold"])) is not None

    def test_the_trade_link_recipe_counts_the_cash_once(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refusal's steps, end to end, on a closed position: reopen,
        reverse, purge with --include-corrections, replay, record the trade
        again linking the re-imported row. The cash counts once, the
        register's heads equal the sums, and the nightly parity check finds
        nothing to rebuild."""
        from purser import balances
        from purser.models import Posting

        sale = self._linked_sale(harness, quantity="40")  # every share: then closed
        position, plan = sale["position"], uuid.UUID(sale["plan"])
        assert (
            harness.client.patch(f"/positions/{position}", json={"closed": True}).status_code == 200
        )
        # 1. reopen (2. the account is already tracked by hand)
        assert (
            harness.client.patch(f"/positions/{position}", json={"closed": False}).status_code
            == 200
        )
        # 3. reverse the trade: the row gets its category back
        assert harness.client.post(f"/position-events/{sale['event']}/reverse").status_code == 200
        with get_sessionmaker()() as session:
            account = session.get(Account, plan)
            assert account is not None
            plan_report = feed_repair.purge_preflight(session, account, None)
            assert (plan_report["trade_links"], plan_report["corrected"]) == (0, 1)
            assert plan_report["correction_rows"] == 4  # link pair + undo pair
            # Without the flag the corrected row is refused, listing it.
            with pytest.raises(RepairRefused, match="--include-corrections") as refused:
                feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
            assert sale["sold"] in str(refused.value)
            session.rollback()
            # 4. purge with --include-corrections
            summary = feed_repair.execute_purge(
                session, account, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
        assert summary["transactions_deleted"] == 5
        assert summary["corrected_purged"] == 1 and summary["correction_rows_purged"] == 4
        assert summary["position_events_unlinked"] == 2  # the sell and its reversal
        assert _tx_rows(harness.client, "assets.plan") == []
        # 5. replay
        with get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, sale["cid"], None)
            assert (
                feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)["imported"] == 1
            )
        (reimported,) = _tx_rows(harness.client, "assets.plan")
        # 6. record the trade again, linking the re-imported row
        again = harness.client.post(
            f"/positions/{position}/events",
            json={
                "kind": "sell",
                "occurred_on": sale["sold_on"],
                "quantity": sale["quantity"],
                "price": sale["price"],
                "transaction_id": reimported["id"],
            },
        )
        assert again.status_code == 201, again.text

        with get_sessionmaker()() as session:
            later = select(Transaction.reverses_id).where(Transaction.reverses_id.is_not(None))
            heads = list(
                session.execute(
                    select(Posting.amount)
                    .join(Transaction, Transaction.id == Posting.transaction_id)
                    .where(
                        Posting.account_id == plan,
                        Transaction.status.in_(["pending", "posted"]),
                        Transaction.id.not_in(later),
                    )
                ).scalars()
            )
            assert [Decimal(a) for a in heads] == [Decimal("500")]  # counted once
            from purser import ledger

            assert ledger.account_balances(session, [plan])[plan] == Decimal("500")
            rebuilt: list[bool] = []
            real_rebuild = balances.rebuild_running

            def spy(session_: object) -> None:
                rebuilt.append(True)
                real_rebuild(session_)  # type: ignore[arg-type]

            monkeypatch.setattr(balances, "rebuild_running", spy)
            balances.heal_and_probe(session)
            session.commit()
            assert rebuilt == []
        listed = _tx_rows(harness.client, "assets.plan")
        assert [Decimal(r["amount"]) for r in listed] == [Decimal("500")]
        assert listed[0]["securities_trade"] is True

    def test_a_person_corrected_feed_row_is_refused_then_purged_whole(
        self, harness: FeedHarness
    ) -> None:
        """A posted feed row a person recategorized (original, reversal,
        replacement). Purging the original alone used to leave the
        replacement beside the replayed row, counted twice: it is refused,
        the preflight names it as a person's correction, and
        --include-corrections purges the chain so the replay counts it once."""
        from purser import ledger

        harness.use_payload(
            payload_of(
                [
                    {
                        "id": "p1",
                        "posted": _recent_epoch(3),
                        "amount": "500.00",
                        "description": "PAYROLL",
                    }
                ]
            )
        )
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        assert harness.sync(cid)["imported"] == 1
        (row,) = _tx_rows(harness.client, "assets.checking")
        with get_sessionmaker()() as session:
            ledger.ensure_category_path(session, "income.bonus", actor_token_id=None)
            session.commit()
        resp = harness.client.patch(f"/transactions/{row['id']}", json={"category": "income.bonus"})
        assert resp.status_code == 200, resp.text
        account_id = uuid.UUID(_account_id_by_path(harness.client, "assets.checking"))
        with get_sessionmaker()() as session:
            account = session.get(Account, account_id)
            assert account is not None
            report = feed_repair.purge_preflight(session, account, None)
            assert report["corrected"] == 1 and report["person_corrected"] == [row["id"]]
            with pytest.raises(RepairRefused, match="corrected after import"):
                feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
            session.rollback()
            summary = feed_repair.execute_purge(
                session, account, since=None, actor_token_id=None, include_corrections=True
            )
            session.commit()
        assert summary["transactions_deleted"] == 3 and summary["lineage_nulled"] == 0
        with get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, cid, None)
            feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        listed = _tx_rows(harness.client, "assets.checking")
        assert [Decimal(r["amount"]) for r in listed] == [Decimal("500")]
        with get_sessionmaker()() as session:
            assert ledger.account_balances(session, [account_id])[account_id] == Decimal("500")


class TestReplay:
    def test_replay_plan_refuses_unknown_connection(self, harness: FeedHarness) -> None:
        with get_sessionmaker()() as session:
            with pytest.raises(RepairRefused, match="not found"):
                feed_repair.replay_plan(session, str(uuid.uuid4()), None)
            with pytest.raises(RepairRefused, match="UUID"):
                feed_repair.replay_plan(session, "not-a-uuid", None)

    def test_purge_then_replay_roundtrip_with_invert_and_masked_dup(
        self, harness: FeedHarness
    ) -> None:
        """The #170/#171/#172 production rehearsal."""
        epoch_a, epoch_b = _recent_epoch(6), _recent_epoch(2)
        first = payload_of(
            [
                {
                    "id": "t-a",
                    "posted": epoch_a,
                    "amount": "-750.00",
                    "description": "EFT FUNDS RECEIVED ER13529574 (Cash)",
                },
            ],
            account_id="Example College Savings",
        )
        # Later fetch: same row re-delivered masked + a second real deposit.
        second = multi_payload_of(
            [
                account_of(
                    [
                        {
                            "id": "t-a2",
                            "posted": epoch_a,
                            "amount": "-750.00",
                            "description": "EFT FUNDS RECEIVED ERXXXX9574 (Cash)",
                        },
                        {
                            "id": "t-b",
                            "posted": epoch_b,
                            "amount": "-750.00",
                            "description": "EFT FUNDS RECEIVED ER99887766 (Cash)",
                        },
                    ],
                    account_id="Example College Savings",
                )
            ]
        )
        harness.use_payload(first)
        cid = harness.connect()
        harness.map_new(cid, "Example College Savings", "assets.college_savings")
        assert harness.sync(cid)["imported"] == 1

        harness.use_payload(second)
        sync2 = harness.sync(cid)
        # Masked re-delivery deduped at live-sync time (#171); real row lands.
        assert sync2["imported"] == 1
        assert sync2["skipped_masked_duplicate"] == 1

        # Wrong signs are in the ledger (the bug this repairs).
        amounts = sorted(t["amount"] for t in _tx_rows(harness.client, "assets.college_savings"))
        assert amounts == ["-750.0000", "-750.0000"]
        hashes_before = _content_hashes("assets.college_savings")
        assert len(hashes_before) == 2

        # Repair: set feed_invert -> purge -> replay from the archive.
        _set_feed_invert(
            harness.client,
            _account_id_by_path(harness.client, "assets.college_savings"),
            True,
        )
        with get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, "assets.college_savings")
            summary = feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
            session.commit()
        assert summary["transactions_deleted"] == 2
        assert _tx_rows(harness.client, "assets.college_savings") == []

        with get_sessionmaker()() as session:
            _connection, fetch_ids = feed_repair.replay_plan(session, cid, None)
            assert len(fetch_ids) >= 2
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert totals["imported"] == 2
        assert totals["skipped_masked_duplicate"] == 1  # the masked re-delivery again

        rows = _tx_rows(harness.client, "assets.college_savings")
        assert sorted(t["amount"] for t in rows) == ["750.0000", "750.0000"]
        # Identities preserved: hash-on-raw means the replayed rows carry the
        # SAME content hashes, so future live syncs dedup forever.
        assert _content_hashes("assets.college_savings") == hashes_before

        # Replay is idempotent: a second run re-lands nothing.
        with get_sessionmaker()() as session:
            _connection, fetch_ids = feed_repair.replay_plan(session, cid, None)
            totals2 = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert totals2["imported"] == 0
        assert len(_tx_rows(harness.client, "assets.college_savings")) == 2

    def test_replay_records_no_valuations_the_live_imports_already_did(
        self, harness: FeedHarness
    ) -> None:
        """#328: a loan's reported balance describes the moment its fetch was
        made, and the live import already recorded it. Replaying two archived
        fetches with different balances used to compare each OLD balance with
        the LATEST valuation and insert it again as a new valuation dated the
        old fetch's day; a replay now records none. The live path is unchanged:
        a later sync with a new balance still records one."""
        harness.use_payload(payload_of([], account_id="Loan X", balance="-50000.00"))
        cid = harness.connect()
        resp = harness.client.post(
            f"/connections/{cid}/map",
            json={
                "external_id": "Loan X",
                "create": {"name": "Loan X", "type": "loan", "path": "liabilities.loan_x"},
            },
        )
        assert resp.status_code == 200, resp.text
        loan_id = uuid.UUID(resp.json()["account_id"])

        # Two archived fetches on different days, each imported live as
        # sync_connection does (archive, then import with the fetch window).
        with get_sessionmaker()() as session:
            for days_ago, balance in ((20, "-50000.00"), (5, "-49500.00")):
                canonical = json.dumps(
                    payload_of([], account_id="Loan X", balance=balance), sort_keys=True
                )
                raw = RawFetch(
                    connection_id=uuid.UUID(cid),
                    fetched_at=now() - timedelta(days=days_ago),
                    content_hash=hashlib.sha256(canonical.encode()).hexdigest(),
                    payload_enc=crypto.encrypt(canonical),
                )
                session.add(raw)
                session.flush()
                importer.import_fetch(
                    session, raw, window_start=(now() - timedelta(days=days_ago + 7)).date()
                )
            session.commit()
        live = _valuations(loan_id)
        assert live == [
            ((now() - timedelta(days=20)).date(), Decimal("-50000.0000"), "api"),
            ((now() - timedelta(days=5)).date(), Decimal("-49500.0000"), "api"),
        ]

        with get_sessionmaker()() as session:
            _connection, fetch_ids = feed_repair.replay_plan(session, cid, None)
            assert len(fetch_ids) == 2
            totals = feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
        assert totals["fetches_replayed"] == 2
        assert totals["holdings_snapshots"] == 0
        assert _valuations(loan_id) == live  # no valuation rows inserted

        # The live sync path still values the loan by its reported balance.
        harness.use_payload(payload_of([], account_id="Loan X", balance="-49000.00"))
        harness.sync(cid)
        after_sync = _valuations(loan_id)
        assert len(after_sync) == 3
        assert after_sync[:2] == live
        assert after_sync[2][1:] == (Decimal("-49000.0000"), "api")


def _card_rows(prefix: str, days: list[int], amount: str) -> list[dict]:
    return [
        {
            "id": f"{prefix}{n}",
            "posted": _recent_epoch(d),
            "amount": amount,
            "description": f"{prefix.upper()} CHARGE {n}",
        }
        for n, d in enumerate(days)
    ]


def _ledger(path: str) -> list[tuple[str | None, date, Decimal, str]]:
    """The account's live rows: identity, date, amount and status."""
    with get_sessionmaker()() as session:
        account = session.execute(select(Account).where(Account.path == path)).scalar_one()
        rows = session.execute(
            select(Transaction.content_hash, Transaction.date, Posting.amount, Transaction.status)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status.in_(["pending", "posted"]),
            )
        ).all()
    return sorted(
        ((h, d, Decimal(a), s) for h, d, a, s in rows), key=lambda r: (r[1], r[2], r[0] or "")
    )


def _purge_then_replay(
    harness: FeedHarness, path: str, connections: list[str], **purge: object
) -> dict:
    """The documented repair pair, run the way the CLI runs it."""
    with get_sessionmaker()() as session:
        account = feed_repair.resolve_purge_account(session, path)
        summary = feed_repair.execute_purge(
            session, account, since=purge.pop("since", None), actor_token_id=None, **purge
        )
        session.commit()
    for cid in connections:
        with get_sessionmaker()() as session:
            _c, fetch_ids = feed_repair.replay_plan(session, cid, None)
            feed_repair.execute_replay(session, fetch_ids, actor_token_id=None)
    return summary


class TestPurgeAfterFeedReplaced:
    """#786: an account whose feed was replaced (decision 134) holds rows the
    earlier bank account delivered. The replay re-imports under the CURRENT
    mapping only, so a purge must not delete what it cannot rebuild."""

    @staticmethod
    def _replaced(harness: FeedHarness, *, two_logins: bool = False) -> dict[str, str]:
        """assets.card takes bank account OLD (3 rows), then an admin moves
        its feed to bank account NEW (2 rows, one of them a later sync)."""
        old = account_of(_card_rows("old", [20, 18, 15], "-12.00"), account_id="OLD")
        new_first = account_of(_card_rows("new", [6], "-30.00"), account_id="NEW")
        new_later = account_of(_card_rows("new", [6, 2], "-30.00"), account_id="NEW")
        harness.use_payload(multi_payload_of([old] if two_logins else [old, new_first]))
        c_old = harness.connect()
        harness.map_new(c_old, "OLD", "assets.card")
        assert harness.sync(c_old)["imported"] == 3
        c_new = c_old
        if two_logins:
            harness.use_payload(multi_payload_of([new_first]))
            c_new = harness.connect()
            harness.sync(c_new)
        card = _account_id_by_path(harness.client, "assets.card")
        resp = harness.client.post(
            f"/connections/{c_new}/map", json={"external_id": "NEW", "account_id": card}
        )
        assert resp.status_code == 200, resp.text
        harness.use_payload(multi_payload_of([new_later] if two_logins else [old, new_later]))
        harness.sync(c_new)
        amounts = sorted(r["amount"] for r in _tx_rows(harness.client, "assets.card"))
        assert amounts == ["-12.0000"] * 3 + ["-30.0000"] * 2
        return {"c_old": c_old, "c_new": c_new, "card": card}

    @staticmethod
    def _plan(path: str, since: date | None = None, **choice: str) -> dict:
        with get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, path)
            return feed_repair.purge_preflight(session, account, since, **choice)  # type: ignore[arg-type]

    @staticmethod
    def _refused(path: str, since: date | None = None) -> str:
        with get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, path)
            with pytest.raises(RepairRefused, match="--keep-earlier-feeds") as refused:
                feed_repair.execute_purge(session, account, since=since, actor_token_id=None)
            session.rollback()
        return str(refused.value)

    @pytest.mark.parametrize("then", ["unmapped", "ignored"])
    def test_a_default_purge_refuses_rows_the_replay_cannot_rebuild(
        self, harness: FeedHarness, then: str
    ) -> None:
        """The repro: before #786 the purge deleted OLD's three rows with
        NEW's two and the replay re-landed only NEW's, so OLD's history left
        the ledger (still in the archive). Now the dry run counts them and the
        purge refuses, naming them; --keep-earlier-feeds purges what the
        replay rebuilds, and the ledger comes back whole; --include-earlier-
        feeds deletes them knowingly, which is the old outcome."""
        ids = self._replaced(harness)
        if then == "ignored":  # the earlier bank account is ignored, not just waiting
            resp = harness.client.post(
                f"/connections/{ids['c_old']}/ignore", json={"external_id": "OLD", "ignored": True}
            )
            assert resp.status_code == 200, resp.text
        before = _ledger("assets.card")

        plan = self._plan("assets.card")
        assert (plan["doomed_count"], plan["earlier_feed_rows"]) == (5, 3)
        assert plan["earlier_feed_dates"] == [
            (today() - timedelta(days=20)).isoformat(),
            (today() - timedelta(days=15)).isoformat(),
        ]
        message = self._refused("assets.card")
        assert "3 feed row(s)" in message and "--include-earlier-feeds" in message
        assert all(sample in message for sample in plan["earlier_feed_sample"])
        assert _ledger("assets.card") == before  # nothing deleted

        kept = self._plan("assets.card", earlier_feeds="keep")
        assert (kept["doomed_count"], kept["earlier_feed_rows"]) == (2, 3)
        summary = _purge_then_replay(harness, "assets.card", [ids["c_new"]], earlier_feeds="keep")
        assert summary["transactions_deleted"] == 2 and summary["earlier_feed_rows"] == 3
        assert _ledger("assets.card") == before  # the replay re-landed NEW's two

        summary = _purge_then_replay(
            harness, "assets.card", [ids["c_new"]], earlier_feeds="include"
        )
        assert summary["transactions_deleted"] == 5
        amounts = sorted(r["amount"] for r in _tx_rows(harness.client, "assets.card"))
        assert amounts == ["-30.0000"] * 2  # OLD's rows are gone, as the operator chose

    def test_a_feed_on_another_login_is_refused_and_its_replay_rebuilds_nothing(
        self, harness: FeedHarness
    ) -> None:
        """NEW arrives through a second connection. The replay takes one
        connection: replaying the new one re-lands NEW's rows, replaying the
        old one re-lands nothing, because OLD feeds no account now."""
        ids = self._replaced(harness, two_logins=True)
        before = _ledger("assets.card")
        assert self._plan("assets.card")["earlier_feed_rows"] == 3
        self._refused("assets.card")
        _purge_then_replay(
            harness, "assets.card", [ids["c_new"], ids["c_old"]], earlier_feeds="keep"
        )
        assert _ledger("assets.card") == before
        _purge_then_replay(
            harness, "assets.card", [ids["c_new"], ids["c_old"]], earlier_feeds="include"
        )
        amounts = sorted(r["amount"] for r in _tx_rows(harness.client, "assets.card"))
        assert amounts == ["-30.0000"] * 2

    def test_since_decides_which_rows_are_at_stake(self, harness: FeedHarness) -> None:
        """A --since after the earlier feed's last row purges NEW's rows only,
        with no choice to make; one inside the earlier feed's dates is refused
        for the earlier rows it reaches."""
        ids = self._replaced(harness)
        before = _ledger("assets.card")
        inside = today() - timedelta(days=19)
        assert self._plan("assets.card", inside)["earlier_feed_rows"] == 2
        assert "2 feed row(s)" in self._refused("assets.card", inside)
        after = today() - timedelta(days=10)
        plan = self._plan("assets.card", after)
        assert (plan["doomed_count"], plan["earlier_feed_rows"]) == (2, 0)
        summary = _purge_then_replay(harness, "assets.card", [ids["c_new"]], since=after)
        assert summary["transactions_deleted"] == 2
        assert _ledger("assets.card") == before

    def test_an_account_that_lost_its_feed_keeps_all_its_rows_by_default(
        self, harness: FeedHarness
    ) -> None:
        """Mapping OLD onto another account leaves assets.card with no feed:
        a replay rebuilds none of its rows, so every one is an earlier feed's."""
        harness.use_payload(
            multi_payload_of([account_of(_card_rows("old", [9, 4], "-12.00"), account_id="OLD")])
        )
        cid = harness.connect()
        harness.map_new(cid, "OLD", "assets.card")
        harness.sync(cid)
        harness.map_new(cid, "OLD", "assets.other")  # takes OLD from assets.card
        plan = self._plan("assets.card")
        assert (plan["doomed_count"], plan["earlier_feed_rows"]) == (2, 2)
        assert "takes no feed now" in self._refused("assets.card")
        assert self._plan("assets.card", earlier_feeds="keep")["doomed_count"] == 0

    def test_identity_moved_rows_follow_their_successor(self, harness: FeedHarness) -> None:
        """A pending the bank then posted unchanged is voided with its
        identity moved to the posted row (#282), so it carries no hash: it is
        judged by the row that does, the current feed's or an earlier one's."""
        pending = {**_card_rows("old", [3], "-12.00")[0], "pending": True}
        posted = {k: v for k, v in pending.items() if k != "pending"}
        harness.use_payload(multi_payload_of([account_of([pending], account_id="OLD")]))
        cid = harness.connect()
        harness.map_new(cid, "OLD", "assets.card")
        assert harness.sync(cid)["imported"] == 1
        harness.use_payload(multi_payload_of([account_of([posted], account_id="OLD")]))
        harness.sync(cid)
        with get_sessionmaker()() as session:
            statuses = sorted(
                (t.status, t.content_hash is None)
                for t in session.execute(
                    select(Transaction).where(Transaction.origin == "import")
                ).scalars()
            )
        assert statuses == [("posted", False), ("void", True)]
        plan = self._plan("assets.card")
        assert (plan["doomed_count"], plan["earlier_feed_rows"]) == (2, 0)

        harness.use_payload(
            multi_payload_of(
                [
                    account_of([posted], account_id="OLD"),
                    account_of(_card_rows("new", [1], "-30.00"), account_id="NEW"),
                ]
            )
        )
        harness.sync(cid)
        card = _account_id_by_path(harness.client, "assets.card")
        resp = harness.client.post(
            f"/connections/{cid}/map", json={"external_id": "NEW", "account_id": card}
        )
        assert resp.status_code == 200, resp.text
        plan = self._plan("assets.card")
        assert (plan["doomed_count"], plan["earlier_feed_rows"]) == (3, 2)

    def test_an_unchanged_feed_is_proven_without_opening_the_archive(
        self, harness: FeedHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The rows' own facts prove the current bank account delivered them,
        so a purge of an account that never changed feeds decrypts no payload;
        only a row they cannot prove (the second of two identical charges,
        occurrence 2, decision 68) costs one decryption of its fetch."""
        twice = _card_rows("new", [5], "-4.50") * 2
        harness.use_payload(
            multi_payload_of([account_of(_card_rows("new", [9, 7], "-30.00") + twice)])
        )
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        assert harness.sync(cid)["imported"] == 4
        opened: list[bytes] = []
        real = crypto.decrypt_json

        def counting(token: bytes) -> dict:
            opened.append(token)
            return real(token)

        monkeypatch.setattr(crypto, "decrypt_json", counting)
        plan = self._plan("assets.checking")
        assert (plan["doomed_count"], plan["earlier_feed_rows"]) == (4, 0)
        assert len(opened) == 1  # the occurrence-2 row's fetch, once

    def test_the_cli_reports_refuses_and_takes_one_choice(self, harness: FeedHarness) -> None:
        from typer.testing import CliRunner

        from purser.cli import app

        self._replaced(harness)
        runner = CliRunner()
        dry = runner.invoke(app, ["admin", "purge-feed-rows", "assets.card"])
        assert dry.exit_code == 0, dry.output
        assert "earlier feed delivered" in dry.output and ": 3, dated" in dry.output
        assert "refused without --keep-earlier-feeds" in dry.output
        refused = runner.invoke(app, ["admin", "purge-feed-rows", "assets.card", "--yes"])
        assert refused.exit_code == 1 and "--include-earlier-feeds" in refused.output
        both = runner.invoke(
            app,
            [
                "admin",
                "purge-feed-rows",
                "assets.card",
                "--keep-earlier-feeds",
                "--include-earlier-feeds",
            ],
        )
        assert both.exit_code == 2 and "exclude each other" in both.output
        kept = runner.invoke(
            app, ["admin", "purge-feed-rows", "assets.card", "--keep-earlier-feeds", "--yes"]
        )
        assert kept.exit_code == 0, kept.output
        assert "Purged assets.card: 2 transactions" in kept.output
        assert "3 rows an earlier feed delivered: kept." in kept.output


# A bank row: days ago, cents charged, merchant. Charges only, so no two rows
# ever pair as a transfer; a repeated row is a second occurrence (decision 68).
_CENTS = st.integers(min_value=1, max_value=99_999)
_MERCHANT = st.sampled_from(["COFFEE BAR", "GROCER", "FUEL STOP"])
_CHARGE = st.tuples(st.integers(min_value=1, max_value=40), _CENTS, _MERCHANT)
# Inside the resync overlap: rows the later sync delivers for the first time.
_RECENT_CHARGE = st.tuples(st.integers(min_value=0, max_value=5), _CENTS, _MERCHANT)


class TestPurgeReplayProperty:
    @settings(
        max_examples=12,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    @given(
        old=st.lists(_CHARGE, max_size=5),
        new_early=st.lists(_CHARGE, max_size=4),
        new_late=st.lists(_RECENT_CHARGE, max_size=3),
        replaced=st.booleans(),
    )
    def test_a_default_purge_deletes_nothing_a_replay_cannot_rebuild(
        self,
        harness: FeedHarness,
        old: list[tuple[int, int, str]],
        new_early: list[tuple[int, int, str]],
        new_late: list[tuple[int, int, str]],
        replaced: bool,
    ) -> None:
        """For an account that never changed feeds, purge + replay reproduces
        its ledger exactly, as before #786. For one whose feed was replaced, a
        default purge either refuses with nothing deleted (an earlier feed's
        rows are at stake) or deletes only what the replay re-lands; and a
        purge that keeps the earlier feed's rows, then the replay, reproduces
        the ledger exactly."""
        tag = uuid.uuid4().hex[:8]  # examples share the database
        old_id, new_id, path = f"OLD {tag}", f"NEW {tag}", f"assets.p{tag}"

        def rows(charges: list[tuple[int, int, str]], prefix: str) -> list[dict]:
            return [
                {
                    "id": f"{prefix}-{uuid.uuid4()}",  # unstable, as SimpleFIN's are
                    "posted": _recent_epoch(days),
                    "amount": f"-{Decimal(cents) / 100:.2f}",
                    "description": merchant,
                }
                for days, cents, merchant in charges
            ]

        old_rows, early = rows(old, "o"), rows(new_early, "n")
        harness.use_payload(
            multi_payload_of(
                [account_of(old_rows, account_id=old_id), account_of(early, account_id=new_id)]
            )
        )
        cid = harness.connect()
        account_id = harness.map_new(cid, old_id, path)["account_id"]
        harness.sync(cid)
        if replaced:
            resp = harness.client.post(
                f"/connections/{cid}/map", json={"external_id": new_id, "account_id": account_id}
            )
            assert resp.status_code == 200, resp.text
        harness.use_payload(
            multi_payload_of(
                [
                    account_of(old_rows, account_id=old_id),
                    account_of(early + rows(new_late, "l"), account_id=new_id),
                ]
            )
        )
        harness.sync(cid)
        before = _ledger(path)

        earlier = TestPurgeAfterFeedReplaced._plan(path)["earlier_feed_rows"]
        assert earlier == (len(old) if replaced else 0)  # every OLD row, nothing else
        if earlier:
            with get_sessionmaker()() as session:
                account = feed_repair.resolve_purge_account(session, path)
                with pytest.raises(RepairRefused, match="--keep-earlier-feeds"):
                    feed_repair.execute_purge(session, account, since=None, actor_token_id=None)
                session.rollback()
            assert _ledger(path) == before
        else:
            _purge_then_replay(harness, path, [cid])
            assert _ledger(path) == before
        _purge_then_replay(harness, path, [cid], earlier_feeds="keep")
        assert _ledger(path) == before


class TestOverTheParameterLimit:
    def test_a_long_feed_history_is_purged_in_one_transaction(self, harness: FeedHarness) -> None:
        """#924: 16,500 feed rows (they failed at 16,383 on the driver's
        parameter limit, in the dry run and in the guarded delete)."""
        from tests.test_admin_delete_account import OVER_THE_LIMIT, bulk_rows

        harness.use_payload(payload_of([]))
        cid = harness.connect()
        harness.map_new(cid, "Demo Checking", "assets.checking")
        harness.sync(cid)
        with get_sessionmaker()() as session:
            fetch_id = session.execute(
                select(RawFetch.id).where(RawFetch.connection_id == cid).limit(1)
            ).scalar_one()
        bulk_rows("assets.checking", source_fetch_id=fetch_id)
        with get_sessionmaker()() as session:
            account = feed_repair.resolve_purge_account(session, "assets.checking")
            plan = feed_repair.purge_preflight(session, account, None, "include")
            assert plan["doomed_count"] == OVER_THE_LIMIT
            summary = feed_repair.execute_purge(
                session, account, since=None, actor_token_id=None, earlier_feeds="include"
            )
            session.commit()
        assert summary["transactions_deleted"] == OVER_THE_LIMIT
