"""Plaid investment transactions (#688 slice 2): cash rows through the shared
importer under Plaid's own row ids, the trade mark at import, share movements
in ``share_movements``, late history and the opening cash a history sets.

No test reaches Plaid (``tests/plaid_fake.py``); every figure is synthetic."""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from purser import ledger
from purser.feed import importer, movements, service
from purser.models import (
    Account,
    BrokerageOpeningCash,
    BrokerageTrueUp,
    Connection,
    PlaidItem,
    Posting,
    ShareMovement,
    Transaction,
)
from tests import plaid_fake as fake
from tests.conftest import today
from tests.test_feed_plaid_sync import map_both, new_link, set_keys


def postings_total(session: Session, account: Account) -> Decimal:
    """The account's balance: its live rows (a voided or superseded row
    counts nothing)."""
    return ledger.account_balances(session, [account.id]).get(account.id, Decimal(0))


@pytest.fixture
def plaid(clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch) -> fake.FakePlaid:
    import structlog

    from purser.feed import plaid as plaid_client
    from purser.logging import configure_logging

    # An earlier test in this process may have run the CLI, which binds the
    # log output to its runner's stdout, closed since: the refused calls
    # these tests make are logged, so they get a logger on today's stdout.
    configure_logging("INFO")
    monkeypatch.setattr(plaid_client, "log", structlog.get_logger(plaid_client.__name__))
    fake.clear_plaid(db_session)
    db_session.execute(update(Connection).values(status="disabled"))
    db_session.commit()
    set_keys(db_session)
    return fake.FakePlaid().standard().install(monkeypatch)


def sync(session: Session, connection: Connection) -> dict[str, Any]:
    result = service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
    session.commit()
    return result


def rows_of(session: Session, account: Account) -> list[Transaction]:
    return list(
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(Posting.account_id == account.id, Transaction.origin == "import")
            .order_by(Transaction.date)
        )
        .scalars()
        .unique()
    )


def movements_of(session: Session, account: Account) -> list[ShareMovement]:
    return list(
        session.execute(
            select(ShareMovement)
            .where(ShareMovement.account_id == account.id)
            .order_by(ShareMovement.occurred_on, ShareMovement.created_at)
        ).scalars()
    )


def category_path(session: Session, tx: Transaction, account: Account) -> str:
    other = next(p for p in tx.postings if p.account_id != account.id)
    return session.get(Account, other.account_id).path


class TestHistoryLands:
    def test_rows_movements_trade_mark_and_opening_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        sync(db_session, connection)
        accounts = map_both(db_session, connection)
        ira, k401 = accounts["acct-ira"], accounts["acct-401k"]
        sync(db_session, connection)  # the true-up puts the IRA's cash at 0.01
        assert postings_total(db_session, ira) == Decimal("0.0100")
        true_up = db_session.execute(
            select(BrokerageTrueUp).where(BrokerageTrueUp.account_id == ira.id)
        ).scalar_one()

        history = [
            *fake.ira_history(today()),
            fake.inv_tx(
                "itx-401k",
                "acct-401k",
                on=today() - timedelta(days=50),
                type_="cash",
                subtype="deposit",
                amount="-100",
                name="DEPOSIT",
            ),
        ]
        plaid.history(history)
        result = sync(db_session, connection)
        block = result["investment_history"]
        assert block["status"] == "listed" and block["total"] == 5
        assert block["rows_imported"] == 4 and block["movements"] == 1
        # The 401(k)'s balance less holdings disagrees with its reported cash:
        # no figure to set its opening cash from, so its rows wait.
        assert block["waiting"] == [
            {
                "account_id": str(k401.id),
                "reason": "cash_mismatch",
                "rows": 1,
                "reported_cash": "12345.6700",
                "balance_less_holdings": "10852.0173",
            }
        ]
        assert rows_of(db_session, k401) == [] and movements_of(db_session, k401) == []

        rows = {r.description: r for r in rows_of(db_session, ira)}
        assert set(rows) == {"CONTRIBUTION", "BUY AAAX", "DIVIDEND AAAX", "ACCOUNT FEE"}
        # The amount exactly as Plaid states it, negated into the ledger's
        # sign: the buy's fee of 2 is not in it.
        buy = rows["BUY AAAX"]
        assert [p.amount for p in buy.postings if p.account_id == ira.id] == [Decimal("-300.0000")]
        assert category_path(db_session, buy, ira) == ledger.SECURITIES_PATH
        assert category_path(db_session, rows["DIVIDEND AAAX"], ira) == "income.uncategorized"
        assert category_path(db_session, rows["ACCOUNT FEE"], ira) == "expenses.uncategorized"
        assert category_path(db_session, rows["CONTRIBUTION"], ira) == "income.uncategorized"

        (moved,) = movements_of(db_session, ira)
        assert (moved.kind, moved.symbol, moved.security_ref) == ("buy", "AAAX", "sec-aaax")
        assert moved.quantity == Decimal("3.000000")  # half-even at the column's scale
        assert (moved.price, moved.fees, moved.amount) == (
            Decimal("100.000000"),
            Decimal("2.0000"),
            Decimal("-300.0000"),
        )
        assert movements.cash_row_id(db_session, moved) == buy.id
        assert moved.posted_on == buy.date
        assert moved.occurred_on == buy.date - timedelta(days=2)  # the order's own date

        # The true-up is taken back; the opening cash stands before the first
        # row; today's balance is still the broker's cash.
        head = db_session.execute(
            select(Transaction)
            .where(Transaction.reverses_id.is_not(None))
            .where(
                Transaction.id.in_(
                    select(Transaction.id).where(
                        Transaction.reverses_id.in_(
                            select(Transaction.id).where(
                                Transaction.reverses_id == true_up.transaction_id
                            )
                        )
                    )
                )
            )
        ).scalar_one()
        assert all(p.amount == 0 for p in head.postings)
        opening = db_session.get(BrokerageOpeningCash, ira.id)
        assert opening is not None and opening.target_cash == Decimal("0.0100")
        # 0.01 less the rows: 500 - 300 + 8.72 - 3 = 205.72.
        assert opening.amount == Decimal("-205.7100")
        entry = db_session.get(Transaction, opening.transaction_id)
        assert entry.date == min(r.date for r in rows.values()) - timedelta(days=1)
        assert postings_total(db_session, ira) == Decimal("0.0100")
        assert "balance_true_ups" not in result  # in step: nothing to adjust

    def test_a_second_sync_and_a_replay_add_nothing(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        sync(db_session, connection)
        ira = map_both(db_session, connection)["acct-ira"]
        plaid.history(fake.ira_history(today()))
        sync(db_session, connection)

        def counts() -> tuple[int, int, int, Decimal]:
            txs = db_session.scalar(
                select(func.count(func.distinct(Transaction.id)))
                .join(Posting, Posting.transaction_id == Transaction.id)
                .where(Posting.account_id == ira.id)
            )
            moved = db_session.scalar(
                select(func.count())
                .select_from(ShareMovement)
                .where(ShareMovement.account_id == ira.id)
            )
            ops = db_session.scalar(select(func.count()).select_from(BrokerageOpeningCash))
            return int(txs or 0), int(moved or 0), int(ops or 0), postings_total(db_session, ira)

        before = counts()
        again = sync(db_session, connection)
        assert again["imported"] == 0 and "movements" not in again["investment_history"]
        for raw in [
            *service.latest_sync_gap_fetches(db_session, connection.id),
            service.latest_sync_fetch(db_session, connection.id),
        ]:
            importer.import_fetch(db_session, raw, replay=True)
        db_session.commit()
        assert counts() == before


def linked_and_mapped(
    session: Session, plaid: fake.FakePlaid
) -> tuple[Connection, Account, Account]:
    connection = new_link(session)
    sync(session, connection)
    accounts = map_both(session, connection)
    return connection, accounts["acct-ira"], accounts["acct-401k"]


def buy_and_cancel(
    cancel_amount: str = "-30", cancels: str | None = "itx-b"
) -> list[dict[str, Any]]:
    d = today() - timedelta(days=20)
    return [
        fake.inv_tx(
            "itx-b",
            on=d,
            type_="buy",
            amount="30",
            quantity="3",
            price="10",
            security_id="sec-aaax",
            name="BUY AAAX",
        ),
        fake.inv_tx(
            "itx-c",
            on=d + timedelta(days=1),
            type_="cancel",
            amount=cancel_amount,
            quantity="3",
            security_id="sec-aaax",
            name="CANCEL BUY AAAX",
            cancels=cancels,
        ),
    ]


class TestCancellations:
    def test_a_cancel_that_agrees_cancels_its_movement_with_a_new_row(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked_and_mapped(db_session, plaid)
        # The cancel arrives before the buy in the payload: cancellations
        # are taken after every other row.
        plaid.history(list(reversed(buy_and_cancel())))
        block = sync(db_session, connection)["investment_history"]
        assert block["movements"] == 1 and block["cancels"] == 1
        buy, cancel = movements_of(db_session, ira)
        assert cancel.kind == "cancel" and cancel.cancels_id == buy.id
        assert cancel.quantity == -buy.quantity and cancel.review is None
        # Neither counts: the shares sum to nothing, the cash rows too, both
        # marked as the trade they are.
        assert sum(m.quantity for m in (buy, cancel)) == 0
        cash = rows_of(db_session, ira)
        assert sorted(p.amount for t in cash for p in t.postings if p.account_id == ira.id) == [
            Decimal("-30.0000"),
            Decimal("30.0000"),
        ]
        assert {category_path(db_session, t, ira) for t in cash} == {ledger.SECURITIES_PATH}
        assert postings_total(db_session, ira) == Decimal("0.0100")  # the broker's cash

    @pytest.mark.parametrize(
        ("cancel_amount", "cancels"),
        [("-25", "itx-b"), ("-30", "itx-missing"), ("-30", None)],
        ids=["economics_differ", "target_unknown", "names_nothing"],
    )
    def test_a_cancel_that_cannot_be_matched_stays_unresolved_and_is_surfaced(
        self, plaid: fake.FakePlaid, db_session: Session, cancel_amount: str, cancels: str | None
    ) -> None:
        from purser import attention
        from purser.feed import health, inventory

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.history(buy_and_cancel(cancel_amount, cancels))
        block = sync(db_session, connection)["investment_history"]
        assert block["cancels_unresolved"] == 1 and "cancels" not in block
        _buy, unresolved = movements_of(db_session, ira)
        assert unresolved.review == "unresolved_cancel" and unresolved.cancels_id is None
        assert unresolved.quantity == 0
        # Recorded, not applied: its cash is not imported either.
        assert [t.description for t in rows_of(db_session, ira)] == ["BUY AAAX"]
        assert postings_total(db_session, ira) == Decimal("0.0100")
        # A second sync changes nothing.
        again = sync(db_session, connection)
        assert again["imported"] == 0 and len(movements_of(db_session, ira)) == 2

        status = inventory.feed_status(db_session)
        flagged = next(a for a in status["attention"] if a.get("account") == ira.path)
        assert flagged["problems"] == ["unresolved_cancel 1"]
        login = next(lg for lg in status["logins"] if lg["provider"] == "plaid")
        assert login["action"] == "check_history" and login["status"] == "ok"
        problems = [
            login
            for login in health.login_problems(db_session)
            if login["connection_id"] == connection.id
        ]
        assert [(p["code"], p["action"]) for p in problems] == [
            ("history.attention", "check_history")
        ]
        group = next(
            g for g in attention.picture(db_session)["groups"] if g["key"] == "bank_connections"
        )
        item = group["items"][0]
        assert (item["code"], item["action"], item["actions"]) == (
            "history.attention",
            "check_history",
            [],
        )
        assert item["institution"] == fake.INSTITUTION and item["id"].startswith("bl_")


class TestLateHistory:
    def test_history_still_arriving_is_pending_not_a_failure(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.not_ready()
        result = sync(db_session, connection)
        assert result["history_pending"] is True
        assert result["investment_history"]["status"] == "not_ready"
        assert connection.status == "active" and result["issues"] == []
        assert rows_of(db_session, ira) == []
        plaid.history(fake.ira_history(today()))
        later = sync(db_session, connection)
        assert later["investment_history"]["rows_imported"] == 4
        assert postings_total(db_session, ira) == Decimal("0.0100")

    def test_every_page_is_read_and_archived_in_one_bundle(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.models import RawFetch

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        start = today() - timedelta(days=700)
        rows = [
            fake.inv_tx(
                f"itx-{n:04d}",
                on=start + timedelta(days=n % 690),
                type_="cash",
                subtype="interest",
                amount="-0.01",
                name=f"INTEREST {n}",
            )
            for n in range(1171)
        ]
        plaid.history(rows)
        fetches = db_session.scalar(
            select(func.count())
            .select_from(RawFetch)
            .where(RawFetch.connection_id == connection.id)
        )
        block = sync(db_session, connection)["investment_history"]
        assert block["pages"] == 3 and block["total"] == 1171
        assert block["rows_imported"] == 1171
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(RawFetch)
                .where(RawFetch.connection_id == connection.id)
            )
            == fetches + 1
        )
        offsets = [
            b["options"]["offset"]
            for e, _h, b in plaid.calls
            if e == "/investments/transactions/get"
        ][-3:]
        assert offsets == [0, 500, 1000]
        assert postings_total(db_session, ira) == Decimal("0.0100")

    def test_a_window_answered_in_part_imports_nothing(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.history(fake.ira_history(today()), total=9)  # Plaid says 9, sends 4
        result = sync(db_session, connection)
        assert result["investment_history"]["status"] == "partial"
        assert result["history_pending"] is True
        assert rows_of(db_session, ira) == [] and movements_of(db_session, ira) == []

    def test_the_whole_window_first_then_the_overlap(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from datetime import UTC, datetime

        connection, _ira, _k = linked_and_mapped(db_session, plaid)

        def last_window() -> tuple[str, str]:
            body = [b for e, _h, b in plaid.calls if e == "/investments/transactions/get"][-1]
            return body["start_date"], body["end_date"]

        sync(db_session, connection)
        start, end = last_window()
        whole = (datetime.fromisoformat(end).date() - datetime.fromisoformat(start).date()).days
        assert whole == plaid_provider.HISTORY_DAYS
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None and item.transactions_through is not None
        through = item.transactions_through
        item.history_pull_until = datetime.now(UTC) - timedelta(minutes=1)
        db_session.commit()
        assert "history_pending" not in sync(db_session, connection)
        start, _end = last_window()
        assert datetime.fromisoformat(start).date() == through.date() - timedelta(
            days=plaid_provider.OVERLAP_DAYS
        )
        # Mapping an account asks for the whole window again for a week.
        from purser.feed import plaid_link

        plaid_link.extend_history_pull(db_session, connection.id)
        db_session.commit()
        sync(db_session, connection)
        start, end = last_window()
        assert (
            datetime.fromisoformat(end).date() - datetime.fromisoformat(start).date()
        ).days == plaid_provider.HISTORY_DAYS


def make_token(session: Session) -> Any:
    from purser.models import ApiToken, User

    user = User(email=f"plaid_{uuid.uuid4().hex[:8]}@example.com")
    session.add(user)
    session.flush()
    token = ApiToken(
        user_id=user.id,
        name=f"tok_{uuid.uuid4().hex[:8]}",
        token_hash=uuid.uuid4().hex,
        scopes=["read", "write"],
        kind="session",
    )
    session.add(token)
    session.flush()
    return token


class TestInteractions:
    """What history arriving does beside the starting balance, the true-up,
    voids, purges and replays, and hand-tracked trades (#688 slice 2,
    design review point 7)."""

    def test_a_void_of_a_history_row_leaves_todays_balance_alone(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import voids

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.history(fake.ira_history(today()))
        sync(db_session, connection)
        div = next(t for t in rows_of(db_session, ira) if t.description == "DIVIDEND AAAX")
        token = make_token(db_session)
        voids.void(
            db_session,
            tx_id=div.id,
            token=token,
            reason="duplicate_of" and "other",
            note="synthetic test row",
        )
        db_session.commit()
        # The opening cash takes the voided dividend back (it is dated before
        # the broker's figure), so today's cash is still the broker's.
        assert postings_total(db_session, ira) == Decimal("0.0100")
        opening = db_session.get(BrokerageOpeningCash, ira.id)
        assert opening is not None and opening.amount == Decimal("-196.9900")
        # A re-import keeps the void (the id is the row's identity).
        assert sync(db_session, connection)["imported"] == 0
        assert postings_total(db_session, ira) == Decimal("0.0100")
        # The opening cash itself is never voided or edited.
        with pytest.raises(ledger.LedgerError, match="opening cash"):
            voids.void(
                db_session,
                tx_id=opening.transaction_id,
                token=token,
                reason="other",
                note="synthetic test row",
            )
        db_session.rollback()

    def test_purge_and_replay_rebuild_the_same_ledger(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.admin import feed_repair

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.history(
            [t for t in fake.ira_history(today()) if t["type"] != "buy"]  # unmarked rows only
        )
        sync(db_session, connection)
        before = (postings_total(db_session, ira), len(rows_of(db_session, ira)))
        moved = len(movements_of(db_session, ira))
        feed_repair.execute_purge(db_session, ira, since=None, actor_token_id=None)
        db_session.commit()
        # The purge took the rows; the opening cash took their place, so the
        # balance today did not move.
        assert rows_of(db_session, ira) == []
        assert postings_total(db_session, ira) == before[0]
        _c, fetch_ids = feed_repair.replay_plan(db_session, str(connection.id), None)
        feed_repair.execute_replay(db_session, fetch_ids, actor_token_id=None)
        assert (postings_total(db_session, ira), len(rows_of(db_session, ira))) == before
        assert len(movements_of(db_session, ira)) == moved
        feed_repair.execute_replay(db_session, fetch_ids, actor_token_id=None)
        assert (postings_total(db_session, ira), len(rows_of(db_session, ira))) == before

    def test_deleting_the_account_takes_its_movements_and_opening_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.admin import account_delete

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.history(fake.ira_history(today()))
        sync(db_session, connection)
        assert movements_of(db_session, ira)
        summary = account_delete.execute_delete(db_session, ira, actor_token_id=None)
        db_session.commit()
        assert summary["share_movements_deleted"] == 1
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(ShareMovement)
                .where(ShareMovement.account_id == ira.id)
            )
            == 0
        )
        assert db_session.get(BrokerageOpeningCash, ira.id) is None

    def test_an_account_switched_off_lands_on_its_own_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked_and_mapped(db_session, plaid)
        sync(db_session, connection)  # the true-up puts the cash at 0.01
        ira.balance_true_up = False
        db_session.commit()
        plaid.history(fake.ira_history(today()))
        block = sync(db_session, connection)["investment_history"]
        (landed,) = block["opening_cash"]
        assert landed["anchor"] == "ledger" and landed["true_ups_reversed"] == 1
        opening = db_session.get(BrokerageOpeningCash, ira.id)
        assert opening is not None and opening.anchor == "ledger"
        assert opening.reported is None and opening.target_cash == Decimal("0.0100")
        # Purser's own cash before the rows landed: today's balance unmoved.
        assert postings_total(db_session, ira) == Decimal("0.0100")
        assert len(rows_of(db_session, ira)) == 4

    def test_a_hand_tracked_account_keeps_decision_104_and_record_buy(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.holdings import service as holdings

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        d = today() - timedelta(days=10)
        # The person takes the feed's rows from before today on purpose.
        ledger.update_account(
            db_session,
            account_id=ira.id,
            feed_start=d - timedelta(days=1),
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        # A buy recorded in Purser first, its cash posted by Purser...
        holdings.record_buy(
            db_session,
            account_ref=str(ira.id),
            symbol="AAAX",
            quantity=Decimal("3"),
            price=Decimal("10"),
            trade_date=d,
            funded_from="cash",
            token=None,
        )
        db_session.commit()
        plaid.history(
            [
                # ...then the broker's copy: it takes the trade's cash over.
                fake.inv_tx(
                    "itx-copy",
                    on=d + timedelta(days=1),
                    type_="buy",
                    amount="30",
                    quantity="3",
                    price="10",
                    security_id="sec-aaax",
                    name="BUY AAAX",
                ),
                # A second buy no trade records yet: refused the mark, uncategorized.
                fake.inv_tx(
                    "itx-later",
                    on=d + timedelta(days=3),
                    type_="buy",
                    amount="50",
                    quantity="5",
                    price="10",
                    security_id="sec-aaax",
                    name="BUY MORE",
                ),
            ]
        )
        result = sync(db_session, connection)
        assert result["linked_trade_cash"] == 1
        assert result["investment_history"]["plain"] == {"manual_holdings": 1}
        assert db_session.get(BrokerageOpeningCash, ira.id) is None
        later = next(t for t in rows_of(db_session, ira) if t.description == "BUY MORE")
        assert category_path(db_session, later, ira) == "expenses.uncategorized"
        # #639: a buy recorded later links that row as its cash.
        bought = holdings.record_buy(
            db_session,
            account_ref=str(ira.id),
            symbol="AAAX",
            quantity=Decimal("5"),
            price=Decimal("10"),
            trade_date=d + timedelta(days=2),
            funded_from="cash",
            transaction_id=later.id,
            token=None,
        )
        db_session.commit()
        assert bought is not None
        assert postings_total(db_session, ira) == Decimal("-80.0000")  # each buy's cash once
        # A hand-tracked account records no share movements: its trades are
        # its position events (D5).
        assert movements_of(db_session, ira) == []

    def test_an_account_mapped_after_history_lands_at_mapping(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        plaid.history(fake.ira_history(today()))
        sync(db_session, connection)  # nothing mapped: nothing imported
        ira = map_both(db_session, connection)["acct-ira"]
        assert len(rows_of(db_session, ira)) == 4
        assert postings_total(db_session, ira) == Decimal("0.0100")
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None and item.history_pull_until > item.linked_at


# ---------------------------------------------------------------------------
# Property tests: the opening cash under any arrival of history
# ---------------------------------------------------------------------------

from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

_cents = (
    st.integers(min_value=-500_000, max_value=500_000)
    .filter(lambda c: c != 0)
    .map(lambda c: Decimal(c).scaleb(-2))
)
_history_row = st.tuples(
    st.integers(min_value=1, max_value=700),  # days before the broker's figure
    _cents,
    st.sampled_from(
        [
            ("cash", "dividend"),
            ("cash", "deposit"),
            ("fee", "account fee"),
            ("buy", "buy"),
            ("sell", "sell"),
            (None, None),
        ]
    ),
)


def holdings_with_cash(cash: Decimal) -> dict[str, Any]:
    """The standard holdings answer with the IRA's cash at ``cash``: its
    currency position and its balance move together, so it reconciles."""
    body = fake.holdings_body()
    ira = next(a for a in body["accounts"] if a["account_id"] == "acct-ira")
    ira["balances"]["current"] = Decimal("320.75") + cash
    usd = next(
        h
        for h in body["holdings"]
        if h["account_id"] == "acct-ira" and h["security_id"] == "sec-usd"
    )
    usd["institution_value"] = cash
    usd["quantity"] = cash
    return body


def live_rows_through(session: Session, account: Account) -> Decimal:
    """The account's live rows other than Purser's own entries (the opening
    cash and true-ups): what the history says."""
    from purser.feed import opening_cash

    total = session.scalar(
        select(
            func.coalesce(func.sum(opening_cash._counted_rows(account.id).subquery().c.amount), 0)
        )
    )
    return Decimal(total)


class TestOpeningCashProperties:
    @settings(
        max_examples=20,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(
        cash_steps=st.lists(_cents, min_size=1, max_size=3),
        rows=st.lists(_history_row, min_size=1, max_size=12),
        arrivals=st.lists(
            st.lists(st.booleans(), min_size=12, max_size=12), min_size=1, max_size=4
        ),
        order=st.randoms(use_true_random=False),
    )
    def test_todays_balance_never_moves_and_the_cash_adds_up(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        cash_steps: list[Decimal],
        rows: list[tuple[int, Decimal, tuple[str | None, str | None]]],
        arrivals: list[list[bool]],
        order: Any,
    ) -> None:
        from purser.admin import feed_repair

        tag = uuid.uuid4().hex[:8]
        plaid.history([])
        connection = new_link(db_session)
        sync(db_session, connection)
        ira = map_both(db_session, connection)["acct-ira"]
        # Holdings only, the broker's cash moving between syncs: one true-up
        # each time it moves.
        for cash in cash_steps:
            plaid.answer("/investments/holdings/get", holdings_with_cash(cash))
            sync(db_session, connection)
        target = cash_steps[-1]
        assert postings_total(db_session, ira) == target

        history = [
            fake.inv_tx(
                f"{tag}-{n}",
                on=today() - timedelta(days=days),
                type_=kind[0],
                subtype=kind[1],
                amount=str(-amount if kind[0] != "fee" else amount),
                quantity="1" if kind[0] in ("buy", "sell") else "0",
                price="1",
                security_id="sec-aaax",
                name=f"ROW {n}",
            )
            for n, (days, amount, kind) in enumerate(rows)
        ]
        # History arrives in any pieces, in any order, page after page.
        for pattern in [*arrivals, [True] * 12]:
            piece = [tx for tx, take in zip(history, pattern, strict=False) if take]
            order.shuffle(piece)
            plaid.history(piece)
            sync(db_session, connection)
            # Today's balance is the broker's cash, whatever has arrived...
            assert postings_total(db_session, ira) == target
            opening = db_session.get(BrokerageOpeningCash, ira.id)
            if opening is not None:
                # ...and the opening cash plus the rows is the cash it was
                # derived from.
                assert Decimal(opening.amount) + live_rows_through(db_session, ira) == Decimal(
                    opening.target_cash
                )
                assert Decimal(opening.target_cash) == target
        assert len(rows_of(db_session, ira)) == len(history)
        # Every standing true-up was taken back when the history landed.
        from sqlalchemy import exists
        from sqlalchemy.orm import aliased

        reversal = aliased(Transaction)
        standing = db_session.scalar(
            select(func.count())
            .select_from(BrokerageTrueUp)
            .where(
                BrokerageTrueUp.account_id == ira.id,
                ~exists().where(reversal.reverses_id == BrokerageTrueUp.transaction_id),
            )
        )
        assert standing == 0

        # Idempotent under replay, and under purge and replay.
        def picture() -> tuple[Decimal, int, int]:
            return (
                postings_total(db_session, ira),
                len(rows_of(db_session, ira)),
                len(movements_of(db_session, ira)),
            )

        before = picture()
        _c, fetch_ids = feed_repair.replay_plan(db_session, str(connection.id), None)
        feed_repair.execute_replay(db_session, fetch_ids, actor_token_id=None)
        assert picture() == before
        try:
            feed_repair.execute_purge(db_session, ira, since=None, actor_token_id=None)
        except feed_repair.RepairRefused:
            # A row marked a securities trade (a buy or a sale) holds the
            # purge back, as for any marked feed row (decision 119): nothing
            # changed.
            db_session.rollback()
            assert any(kind[0] in ("buy", "sell") for _d, _a, kind in rows)
            assert picture() == before
            return
        db_session.commit()
        assert postings_total(db_session, ira) == target  # the opening cash took their place
        feed_repair.execute_replay(db_session, fetch_ids, actor_token_id=None)
        assert picture() == before


# ---------------------------------------------------------------------------
# The mapping table, row by row (pure: the adapter alone)
# ---------------------------------------------------------------------------

from purser.feed.providers import plaid as plaid_provider  # noqa: E402

SECURITIES = {
    "sec-aaax": fake.security("sec-aaax", name="Example Equity Fund", ticker_symbol="AAAX"),
    "sec-bbbx": fake.security("sec-bbbx", name="Example Bond Fund", ticker_symbol="BBBX"),
}


def mapped(tx: dict[str, Any], held: dict[str, str] | None = None) -> dict[str, Any] | str:
    # Through the wire format, as Plaid's body is parsed (parse_float=Decimal).
    from purser.feed import plaid as plaid_client

    parsed = plaid_client.parse(fake.dumps(tx))
    return plaid_provider.map_row(
        parsed, account_currency="USD", securities=SECURITIES, held=held or {}
    )


def row(tx: dict[str, Any]) -> dict[str, Any]:
    out = mapped(tx)
    assert isinstance(out, dict), out
    return out


class TestMappingTable:
    """One test per row of the design's table (issue #688, section 6)."""

    @pytest.mark.parametrize(
        "subtype", ["buy", "contribution", "buy to cover", "dividend reinvestment"]
    )
    def test_buy_is_cash_out_marked_a_trade_and_a_buy_movement(self, subtype: str) -> None:
        r = row(
            fake.inv_tx(
                "t1",
                on=today(),
                type_="buy",
                subtype=subtype,
                amount="30",
                quantity="3",
                price="10",
                fees="2",
                security_id="sec-aaax",
            )
        )
        # The amount exactly as stated (30), its fee (2) never added.
        assert r["amount"] == "-30" and r[plaid_provider.TRADE] is True
        m = r["movement"]
        assert (m["kind"], m["quantity"], m["price"], m["fees"]) == ("buy", "3", "10", "2")
        assert m["amount"] == "-30" and m["symbol"] == "AAAX"

    def test_a_buy_quantity_takes_its_sign_from_the_type(self) -> None:
        r = row(
            fake.inv_tx(
                "t1",
                on=today(),
                type_="buy",
                amount="30",
                quantity="-3",
                price="10",
                security_id="sec-aaax",
            )
        )
        assert r["movement"]["quantity"] == "3"

    @pytest.mark.parametrize("subtype", ["sell", "distribution", "exercise", "sell short"])
    def test_sell_is_cash_in_marked_a_trade_and_a_negative_movement(self, subtype: str) -> None:
        # The spike's controlled sell: amount -20, quantity -2, fees 2; a
        # positive quantity is a sale all the same (the type says so).
        for quantity in ("-2", "2"):
            r = row(
                fake.inv_tx(
                    "t2",
                    on=today(),
                    type_="sell",
                    subtype=subtype,
                    amount="-20",
                    quantity=quantity,
                    price="10",
                    fees="2",
                    security_id="sec-aaax",
                )
            )
            assert r["amount"] == "20" and r[plaid_provider.TRADE] is True
            assert (r["movement"]["kind"], r["movement"]["quantity"]) == ("sell", "-2")

    @pytest.mark.parametrize("subtype", ["deposit", "withdrawal", "contribution"])
    def test_cash_movements_are_cash_rows_only_even_with_a_quantity(self, subtype: str) -> None:
        # The spike's cash contribution carried quantity -1200 at price 1.
        r = row(
            fake.inv_tx(
                "t3",
                on=today(),
                type_="cash",
                subtype=subtype,
                amount="-1200",
                quantity="-1200",
                price="1",
            )
        )
        assert r["amount"] == "1200" and "movement" not in r and plaid_provider.TRADE not in r

    @pytest.mark.parametrize(
        "subtype", ["dividend", "interest", "long-term capital gain", "qualified dividend"]
    )
    def test_income_is_a_cash_row_in(self, subtype: str) -> None:
        r = row(
            fake.inv_tx(
                "t4",
                on=today(),
                type_="cash",
                subtype=subtype,
                amount="-8.72",
                security_id="sec-aaax",
            )
        )
        assert r["amount"] == "8.72" and "movement" not in r

    @pytest.mark.parametrize(
        ("type_", "subtype"),
        [
            ("fee", "account fee"),
            ("fee", "management fee"),
            ("cash", "tax"),
            ("cash", "tax withheld"),
            ("cash", "account fee"),
        ],
    )
    def test_fees_and_taxes_are_cash_by_their_sign_with_no_movement(
        self, type_: str, subtype: str
    ) -> None:
        # The spike's account fee: amount 3, quantity 3, price 1. A fee or a
        # quantity on a cash row never moves shares.
        r = row(
            fake.inv_tx(
                "t5",
                on=today(),
                type_=type_,
                subtype=subtype,
                amount="3",
                quantity="3",
                price="1",
                fees="3",
            )
        )
        assert r["amount"] == "-3" and "movement" not in r

    @pytest.mark.parametrize("subtype", ["transfer", "send", "request"])
    def test_transfers_move_shares_by_the_rows_sign(self, subtype: str) -> None:
        shares_in = row(
            fake.inv_tx(
                "t6",
                on=today(),
                type_="transfer",
                subtype=subtype,
                amount="10",
                quantity="1",
                price="10",
                fees="2",
                security_id="sec-aaax",
            )
        )
        assert shares_in["movement"]["kind"] == "transfer_in"
        assert shares_in["amount"] == "-10" and plaid_provider.TRADE not in shares_in
        shares_out = row(
            fake.inv_tx(
                "t7",
                on=today(),
                type_="transfer",
                subtype=subtype,
                amount=None,
                quantity="-4",
                security_id="sec-aaax",
            )
        )
        assert shares_out["movement"]["kind"] == "transfer_out"
        assert shares_out["movement"]["quantity"] == "-4" and shares_out["amount"] == "0"

    def test_a_split_is_its_share_delta_with_no_cash(self) -> None:
        r = row(
            fake.inv_tx(
                "t8",
                on=today(),
                type_="transfer",
                subtype="split",
                amount="0",
                quantity="6",
                security_id="sec-aaax",
            )
        )
        assert r["amount"] == "0" and (r["movement"]["kind"], r["movement"]["quantity"]) == (
            "split",
            "6",
        )
        reverse = row(
            fake.inv_tx(
                "t9",
                on=today(),
                type_="transfer",
                subtype="split",
                quantity="-6",
                security_id="sec-aaax",
            )
        )
        assert reverse["movement"]["quantity"] == "-6"

    @pytest.mark.parametrize(
        "subtype", ["merger", "spin off", "assignment", "exercise", "expire", "adjustment"]
    )
    def test_corporate_actions_move_each_security_by_its_delta(self, subtype: str) -> None:
        old = row(
            fake.inv_tx(
                "t10",
                on=today(),
                type_="transfer",
                subtype=subtype,
                quantity="-10",
                security_id="sec-aaax",
            )
        )
        new = row(
            fake.inv_tx(
                "t11",
                on=today(),
                type_="transfer",
                subtype=subtype,
                quantity="5",
                security_id="sec-bbbx",
                amount="-1.5",
            )
        )
        assert (old["movement"]["kind"], old["movement"]["symbol"]) == ("transfer_out", "AAAX")
        assert (new["movement"]["kind"], new["movement"]["symbol"]) == ("transfer_in", "BBBX")
        assert new["amount"] == "1.5"  # cash in lieu, when it carries cash

    def test_a_cancel_is_a_cash_row_naming_the_movement_it_cancels(self) -> None:
        r = row(
            fake.inv_tx(
                "t12",
                on=today(),
                type_="cancel",
                amount="-30",
                quantity="3",
                security_id="sec-aaax",
                cancels="t1",
            )
        )
        assert r["amount"] == "30" and plaid_provider.TRADE not in r
        assert (r["movement"]["kind"], r["movement"]["cancels"]) == ("cancel", "t1")

    def test_type_missing_is_uncategorized_cash_and_a_flagged_adjustment(self) -> None:
        r = row(
            fake.inv_tx(
                "t13", on=today(), type_=None, amount="5", quantity="-2", security_id="sec-aaax"
            )
        )
        assert r["amount"] == "-5" and plaid_provider.TRADE not in r
        m = r["movement"]
        assert (m["kind"], m["quantity"], m["review"]) == ("adjustment", "-2", "type_missing")
        cash_only = row(fake.inv_tx("t14", on=today(), type_=None, amount="5", quantity=None))
        assert "movement" not in cash_only
        unknown = row(
            fake.inv_tx("t15", on=today(), type_="lending", quantity="1", security_id="sec-aaax")
        )
        assert unknown["movement"]["review"] == "type_unknown"


class TestNullableRows:
    """Plaid allows null security id, name, quantity, amount, price, fees,
    type and subtype: no row crashes, and none is dropped silently."""

    def test_a_row_with_nothing_to_record_is_skipped_with_its_reason(self) -> None:
        bare = fake.inv_tx(
            "t1", on=today(), type_=None, amount=None, quantity=None, price=None, fees=None
        )
        assert mapped(bare) == plaid_provider.SKIP_NOTHING
        assert mapped({**bare, "investment_transaction_id": None}) == plaid_provider.SKIP_NO_ID
        assert mapped({**bare, "date": None}) == plaid_provider.SKIP_NO_DATE

    def test_a_buy_without_a_quantity_imports_its_cash_and_says_so(self) -> None:
        r = row(
            fake.inv_tx(
                "t2", on=today(), type_="buy", amount="30", quantity=None, security_id="sec-aaax"
            )
        )
        assert r["amount"] == "-30" and "movement" not in r
        assert r["x-unmapped"] == plaid_provider.SKIP_NO_SHARES

    def test_shares_with_no_security_are_a_flagged_adjustment(self) -> None:
        r = row(fake.inv_tx("t3", on=today(), type_="buy", amount="30", quantity="3"))
        m = r["movement"]
        assert (m["kind"], m["symbol"], m["review"]) == ("adjustment", "UNKNOWN", "no_security")

    def test_cash_in_another_currency_is_never_booked_as_the_accounts(self) -> None:
        r = row(
            fake.inv_tx(
                "t4",
                on=today(),
                type_="buy",
                amount="30",
                quantity="3",
                security_id="sec-aaax",
                currency="CAD",
            )
        )
        assert r["amount"] == "0" and r["movement"]["kind"] == "buy"
        assert r["x-unmapped"] == plaid_provider.SKIP_OTHER_CURRENCY
        assert (
            mapped(fake.inv_tx("t5", on=today(), type_="cash", amount="-9", currency="CAD"))
            == plaid_provider.SKIP_OTHER_CURRENCY
        )

    def test_numbers_keep_every_digit_until_they_are_stored(self) -> None:
        # The spike saw 18 fractional digits in a quantity: no float ever.
        r = row(
            fake.inv_tx(
                "t6",
                on=today(),
                type_="buy",
                amount="46.32",
                quantity="0.123456789012345678",
                price="375.19876",
                security_id="sec-aaax",
            )
        )
        assert r["movement"]["quantity"] == "0.123456789012345678"
        assert r["amount"] == "-46.32"

    def test_the_trade_date_dates_a_movement_and_the_posting_date_its_cash(self) -> None:
        posted = today() - timedelta(days=1)
        r = row(
            fake.inv_tx(
                "t7",
                on=posted,
                type_="buy",
                amount="30",
                quantity="3",
                security_id="sec-aaax",
                at=(posted - timedelta(days=1)).isoformat() + "T14:00:00Z",
            )
        )
        assert r["movement"]["occurred_on"] == (posted - timedelta(days=1)).isoformat()
        assert r["movement"]["posted_on"] == posted.isoformat()
        no_time = row(
            fake.inv_tx(
                "t8", on=posted, type_="buy", amount="30", quantity="3", security_id="sec-aaax"
            )
        )
        assert no_time["movement"]["occurred_on"] == posted.isoformat()
        assert no_time["movement"]["occurred_at"] is None

    def test_a_held_security_keeps_the_snapshot_spelling(self) -> None:
        r = mapped(
            fake.inv_tx(
                "t9", on=today(), type_="buy", amount="1", quantity="1", security_id="sec-aaax"
            ),
            held={"sec-aaax": "AAAX #aaax01"},
        )
        assert isinstance(r, dict) and r["movement"]["symbol"] == "AAAX #aaax01"
