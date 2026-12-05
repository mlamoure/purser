"""Plaid investment transactions (#688 slice 2): cash rows through the shared
importer under Plaid's own row ids, the trade mark at import, share movements
in ``share_movements``, late history and the starting balance a history sets
(decision 194).

No test reaches Plaid (``tests/plaid_fake.py``); every figure is synthetic."""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from purser import ledger, starting_balance
from purser.feed import importer, movements, service
from purser.models import (
    Account,
    AccountStartingBalance,
    BrokerageTrueUp,
    Connection,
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
    def test_rows_movements_trade_mark_and_starting_balance(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        sync(db_session, connection)
        accounts = map_both(db_session, connection)
        ira, k401 = accounts["acct-ira"], accounts["acct-401k"]
        sync(db_session, connection)  # the true-up puts the IRA's cash at 0.01
        assert postings_total(db_session, ira) == Decimal("0.0100")
        k401_before = postings_total(db_session, k401)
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
        assert block["status"] == "listed"
        assert block["rows_imported"] == 5 and block["movements"] == 1
        # The 401(k)'s balance less holdings disagrees with its reported cash:
        # no trusted figure, so its rows land on Purser's own cash, and its
        # balance from the fetch's day on does not move (decision 194).
        assert [r.description for r in rows_of(db_session, k401)] == ["DEPOSIT"]
        assert movements_of(db_session, k401) == []
        assert postings_total(db_session, k401) == k401_before
        held = starting_balance.get(db_session, k401.id)
        assert held is not None and held.reported == k401_before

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

        # The true-up is taken back; the starting balance stands before the
        # first row; today's balance is still the broker's cash.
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
        opening = starting_balance.get(db_session, ira.id)
        assert opening is not None and opening.reported == Decimal("0.0100")
        # 0.01 less the rows: 500 - 300 + 8.72 - 3 = 205.72.
        assert opening.amount == Decimal("-205.7100")
        assert opening.horizon == min(r.date for r in rows.values())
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
            ops = db_session.scalar(select(func.count()).select_from(AccountStartingBalance))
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
    """A cancellation is recorded as Plaid states it (decision 193)."""

    def test_a_cancel_is_recorded_as_stated_and_its_cash_is_a_trade(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.feed import movements

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        # The cancel arrives before the buy in the payload: payload order is
        # kept, and the link is read, never stored as an id.
        plaid.history(list(reversed(buy_and_cancel())))
        block = sync(db_session, connection)["investment_history"]
        assert block["movements"] == 1 and block["cancels"] == 1
        buy, cancel = movements_of(db_session, ira)
        assert (cancel.kind, cancel.cancels_ref, cancel.quantity) == (
            "cancel",
            "itx-b",
            Decimal("3.000000"),
        )
        # A reader finds the movement it cancels by its identity on the account.
        assert movements.identity(str(cancel.cancels_ref)) == buy.identity_hash
        # Both cash rows land as stated, both marked as securities trades.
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
    def test_any_cancel_is_recorded_and_its_cash_imports_with_nothing_held(
        self, plaid: fake.FakePlaid, db_session: Session, cancel_amount: str, cancels: str | None
    ) -> None:
        from purser.feed import health, inventory

        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.history(buy_and_cancel(cancel_amount, cancels))
        block = sync(db_session, connection)["investment_history"]
        assert block["cancels"] == 1
        _buy, cancel = movements_of(db_session, ira)
        assert (cancel.kind, cancel.cancels_ref) == ("cancel", cancels)
        assert sorted(t.description for t in rows_of(db_session, ira)) == [
            "BUY AAAX",
            "CANCEL BUY AAAX",
        ]
        # A second sync changes nothing.
        again = sync(db_session, connection)
        assert again["imported"] == 0 and len(movements_of(db_session, ira)) == 2
        # Nothing asks a person to look at it.
        status = inventory.feed_status(db_session)
        assert not any(a.get("account") == ira.path for a in status["attention"])
        assert not [
            p for p in health.login_problems(db_session) if p["connection_id"] == connection.id
        ]


class TestLateHistory:
    def test_history_still_arriving_is_pending_not_a_failure(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked_and_mapped(db_session, plaid)
        plaid.not_ready()
        result = sync(db_session, connection)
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
        assert rows_of(db_session, ira) == [] and movements_of(db_session, ira) == []

    def test_every_sync_asks_for_the_whole_window(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """No polling policy (decision 192): Plaid's ids make a repeated row
        free, so every sync whose holdings came asks for all 24 months."""
        from datetime import datetime

        connection, _ira, _k = linked_and_mapped(db_session, plaid)

        def last_window() -> int:
            body = [b for e, _h, b in plaid.calls if e == "/investments/transactions/get"][-1]
            start, end = body["start_date"], body["end_date"]
            return (datetime.fromisoformat(end).date() - datetime.fromisoformat(start).date()).days

        plaid.history(fake.ira_history(today()))
        sync(db_session, connection)
        assert last_window() == plaid_provider.HISTORY_DAYS
        sync(db_session, connection)
        assert last_window() == plaid_provider.HISTORY_DAYS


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
        # The starting balance counted the dividend when it was set, so the
        # void takes it out of the starting balance's sums (decision 174)
        # and today's cash is still the broker's.
        assert postings_total(db_session, ira) == Decimal("0.0100")
        opening = starting_balance.get(db_session, ira.id)
        assert opening is not None and opening.amount == Decimal("-196.9900")
        # A re-import keeps the void (the id is the row's identity).
        assert sync(db_session, connection)["imported"] == 0
        assert postings_total(db_session, ira) == Decimal("0.0100")
        # The starting balance itself is never voided or edited.
        with pytest.raises(ledger.LedgerError, match="starting balance"):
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
        # The purge took the rows; the starting balance stays, so the
        # balance is short by them until the replay puts them back.
        assert rows_of(db_session, ira) == []
        assert starting_balance.get(db_session, ira.id) is not None
        _c, fetch_ids = feed_repair.replay_plan(db_session, str(connection.id), None)
        feed_repair.execute_replay(db_session, fetch_ids, actor_token_id=None)
        assert (postings_total(db_session, ira), len(rows_of(db_session, ira))) == before
        assert len(movements_of(db_session, ira)) == moved
        feed_repair.execute_replay(db_session, fetch_ids, actor_token_id=None)
        assert (postings_total(db_session, ira), len(rows_of(db_session, ira))) == before

    def test_deleting_the_account_takes_its_movements_and_starting_balance(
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
        assert starting_balance.get(db_session, ira.id) is None

    def test_an_account_switched_off_lands_on_its_own_cash(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked_and_mapped(db_session, plaid)
        sync(db_session, connection)  # the true-up puts the cash at 0.01
        ira.balance_true_up = False
        db_session.commit()
        plaid.history(fake.ira_history(today()))
        sync(db_session, connection)
        opening = starting_balance.get(db_session, ira.id)
        assert opening is not None and opening.reported == Decimal("0.0100")
        assert opening.balance_date == today()
        assert opening.amount == Decimal("-205.7100")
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
        assert starting_balance.get(db_session, ira.id) is None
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


# ---------------------------------------------------------------------------
# Property tests: the starting balance a history sets (decision 194)
# ---------------------------------------------------------------------------

from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

_cents = (
    st.integers(min_value=-500_000, max_value=500_000)
    .filter(lambda c: c != 0)
    .map(lambda c: Decimal(c).scaleb(-2))
)
_history_row = st.tuples(
    st.integers(min_value=1, max_value=700),  # days before today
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


def balance_on(session: Session, account: Account, day: Any) -> Decimal:
    from purser import reconciliation

    return Decimal(
        reconciliation.ledger_balance(
            session, account.id, day, reconciliation.BASIS_PENDING_INCLUSIVE
        )
    )


def worth_on(session: Session, account: Account, on: Any) -> Decimal:
    """The account's line in net worth on ``on`` (0 when it has none)."""
    from purser import networth

    day = networth.net_worth_on(session, [on])[on]
    return next(
        (Decimal(b["value"]) for b in day["breakdown"] if b["account_id"] == account.id),
        Decimal(0),
    )


class TestStartingBalanceProperties:
    @settings(
        max_examples=20,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(
        cash_steps=st.lists(_cents, min_size=1, max_size=3),
        rows=st.lists(_history_row, min_size=1, max_size=12),
        cutoff=st.integers(min_value=2, max_value=701),
        b_back=st.integers(min_value=0, max_value=2),
        with_transfer=st.booleans(),
        order=st.randoms(use_true_random=False),
    )
    def test_from_day_b_on_the_cash_is_the_brokers_and_older_rows_move_nothing(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        cash_steps: list[Decimal],
        rows: list[tuple[int, Decimal, tuple[str | None, str | None]]],
        cutoff: int,
        b_back: int,
        with_transfer: bool,
        order: Any,
    ) -> None:
        """The history lands at once on the broker's trusted cash: on every
        day from the balance day B (today or a few days before) on, the
        account's cash and its line in net worth are the broker's figure plus
        the rows dated after B, a person's transfer one landed row matches
        counted once. Rows older than the horizon that arrive later never
        move a balance on or after the horizon. A replay adds nothing."""
        from datetime import UTC, datetime, time

        from purser.admin import feed_repair
        from purser.core import ledger as core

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
        rows = list(rows)
        if with_transfer:
            # A person recorded a contribution as a transfer from checking;
            # Plaid's own row of it lands with the newer rows.
            td = cutoff - 1
            chk = ledger.create_account(
                db_session,
                name=f"Chk {tag}",
                type_="checking",
                path=f"assets.chk_{tag}",
                actor_token_id=None,
            )
            ledger.create_transfer(
                db_session,
                from_account_ref=str(chk.id),
                to_account_ref=str(ira.id),
                amount=Decimal("100"),
                date=today() - timedelta(days=td),
                requested_status=core.Status.POSTED,
                token=make_token(db_session),
                description="To IRA",
            )
            db_session.commit()
            rows.append((td, Decimal("100.00"), ("cash", "deposit")))
        transfer_row = len(rows) - 1 if with_transfer else None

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
                name="TRANSFER FROM EVERYDAY CHECKING" if n == transfer_row else f"ROW {n}",
            )
            for n, (days, amount, kind) in enumerate(rows)
        ]
        # The newer rows arrive first (in any order); the older ones later.
        first = [tx for tx, (days, _a, _k) in zip(history, rows, strict=True) if days < cutoff]
        if not first:
            first = history
        order.shuffle(first)
        plaid.history(first)
        # The broker's figure is dated B, today or a few days before.
        body = holdings_with_cash(target)
        ira_body = next(a for a in body["accounts"] if a["account_id"] == "acct-ira")
        ira_body["balances"]["last_updated_datetime"] = (
            datetime.combine(today(), time(12), UTC) - timedelta(days=b_back)
        ).isoformat()
        plaid.answer("/investments/holdings/get", body)
        sync(db_session, connection)
        held = starting_balance.get(db_session, ira.id)
        assert held is not None
        b_day = held.balance_date
        assert held.reported == target
        landed = {tx["investment_transaction_id"] for tx in first}
        days = sorted(
            {b_day, today(), held.horizon} | {today() - timedelta(days=d) for d, _a, _k in rows}
        )
        assert b_day == today() - timedelta(days=b_back)

        def expected(day: Any) -> Decimal:
            # A row's ledger amount is Plaid's negated.
            return target + sum(
                (
                    a if k[0] != "fee" else -a
                    for (d, a, k), tx in zip(rows, history, strict=True)
                    if tx["investment_transaction_id"] in landed
                    and b_day < today() - timedelta(days=d) <= day
                ),
                Decimal(0),
            )

        after = {day: balance_on(db_session, ira, day) for day in days if day >= held.horizon}
        for day, balance in after.items():
            if day >= b_day:
                assert balance == expected(day), day
            if day < today():
                # No holdings set before the link's day: net worth is the cash.
                assert worth_on(db_session, ira, day) == balance, day
        assert postings_total(db_session, ira) == expected(today())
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

        # The older rows arrive: no balance on or after the horizon moves.
        plaid.history(history)
        sync(db_session, connection)
        assert len(rows_of(db_session, ira)) == len(history)
        for day, balance in after.items():
            assert balance_on(db_session, ira, day) == balance, day
            if day < today():
                assert worth_on(db_session, ira, day) == balance, day
        assert postings_total(db_session, ira) == expected(today())

        # Idempotent under replay.
        before = (
            postings_total(db_session, ira),
            len(rows_of(db_session, ira)),
            len(movements_of(db_session, ira)),
        )
        _c, fetch_ids = feed_repair.replay_plan(db_session, str(connection.id), None)
        feed_repair.execute_replay(db_session, fetch_ids, actor_token_id=None)
        assert (
            postings_total(db_session, ira),
            len(rows_of(db_session, ira)),
            len(movements_of(db_session, ira)),
        ) == before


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
        assert r["amount"] == "30" and r[plaid_provider.TRADE] is True
        assert (r["movement"]["kind"], r["movement"]["cancels"]) == ("cancel", "t1")
        assert r["movement"]["quantity"] == "3"

    def test_type_missing_is_uncategorized_cash_and_an_adjustment(self) -> None:
        r = row(
            fake.inv_tx(
                "t13", on=today(), type_=None, amount="5", quantity="-2", security_id="sec-aaax"
            )
        )
        assert r["amount"] == "-5" and plaid_provider.TRADE not in r
        m = r["movement"]
        assert (m["kind"], m["quantity"]) == ("adjustment", "-2") and "review" not in m
        cash_only = row(fake.inv_tx("t14", on=today(), type_=None, amount="5", quantity=None))
        assert "movement" not in cash_only
        unknown = row(
            fake.inv_tx("t15", on=today(), type_="lending", quantity="1", security_id="sec-aaax")
        )
        assert unknown["movement"]["kind"] == "adjustment"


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

    def test_shares_with_no_security_are_an_adjustment(self) -> None:
        r = row(fake.inv_tx("t3", on=today(), type_="buy", amount="30", quantity="3"))
        m = r["movement"]
        assert (m["kind"], m["symbol"]) == ("adjustment", "UNKNOWN") and "review" not in m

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
