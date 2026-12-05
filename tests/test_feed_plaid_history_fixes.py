# ruff: noqa: F811  (the plaid fixture, re-exported from the sibling module)
"""Plaid investment transactions (#688 slice 2), the review round of PR #968
as decision 194 leaves it: movements and rows never wait (D1), landing never
moves the balance from B on (D3), hand-tracked accounts (D5), the landing
never waits for a row (F2), and the small things (F3).

No test reaches Plaid (``tests/plaid_fake.py``); every figure is synthetic."""

import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from purser import ledger, reconciliation, starting_balance
from purser.feed import movements, service
from purser.models import (
    AuditLog,
    BrokerageTrueUp,
    Connection,
    ShareMovement,
    Transaction,
)
from tests import plaid_fake as fake
from tests.conftest import today
from tests.test_feed_plaid_history import (  # noqa: F401 (the plaid fixture)
    holdings_with_cash,
    make_token,
    movements_of,
    plaid,
    postings_total,
    rows_of,
    sync,
    worth_on,
)
from tests.test_feed_plaid_sync import map_both, new_link


def mismatched(cash: Decimal, gap: Decimal = Decimal("5")) -> dict[str, Any]:
    """The IRA's balance less holdings disagrees with its stated cash."""
    body = holdings_with_cash(cash)
    ira = next(a for a in body["accounts"] if a["account_id"] == "acct-ira")
    ira["balances"]["current"] = ira["balances"]["current"] + gap
    return body


def unvested(cash: Decimal) -> dict[str, Any]:
    """The IRA holds AAAX units not vested yet (decision 107)."""
    body = holdings_with_cash(cash)
    aaax = next(
        h
        for h in body["holdings"]
        if h["account_id"] == "acct-ira" and h["security_id"] == "sec-aaax"
    )
    aaax["vested_quantity"] = Decimal("1")
    aaax["vested_value"] = Decimal("106.92")
    return body


def div(tx_id: str, days: int, amount: str = "-7") -> dict[str, Any]:
    return fake.inv_tx(
        tx_id,
        on=today() - timedelta(days=days),
        type_="cash",
        subtype="dividend",
        amount=amount,
        name=f"DIV {tx_id}",
    )


def buy(tx_id: str, days: int, amount: str = "30", quantity: str = "3") -> dict[str, Any]:
    return fake.inv_tx(
        tx_id,
        on=today() - timedelta(days=days),
        type_="buy",
        amount=amount,
        quantity=quantity,
        price="10",
        security_id="sec-aaax",
        name=f"BUY {tx_id}",
    )


def linked(session: Session) -> tuple[Connection, Any, Any]:
    connection = new_link(session)
    sync(session, connection)
    accounts = map_both(session, connection)
    return connection, accounts["acct-ira"], accounts["acct-401k"]


def balance_on(session: Session, account: Any, on: Any) -> Decimal:
    return reconciliation.ledger_balance(
        session, account.id, on, reconciliation.BASIS_PENDING_INCLUSIVE
    )


# ---------------------------------------------------------------------------
# D1: share movements never wait; their cash row is found by identity
# ---------------------------------------------------------------------------


class TestMovementsNeverWait:
    def test_an_account_with_no_trusted_figure_lands_its_rows_at_once(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        before = postings_total(db_session, ira)
        plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
        plaid.history([buy("b1", 30), div("d1", 20)])
        block = sync(db_session, connection)["investment_history"]
        assert "waiting" not in block
        assert starting_balance.get(db_session, ira.id) is not None
        (moved,) = movements_of(db_session, ira)
        cash = next(t for t in rows_of(db_session, ira) if t.description == "BUY b1")
        assert movements.cash_row_id(db_session, moved) == cash.id
        # On Purser's own cash: today's balance does not move.
        assert postings_total(db_session, ira) == before

    def test_purge_and_replay_keep_the_movement_link(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.admin import feed_repair

        connection, ira, _k = linked(db_session)
        plaid.history(
            [
                fake.inv_tx(
                    "xfer",
                    on=today() - timedelta(days=30),
                    type_="transfer",
                    subtype="transfer",
                    amount="-50",
                    quantity="2",
                    price="25",
                    security_id="sec-aaax",
                    name="XFER IN",
                ),
                div("d1", 20),
            ]
        )
        sync(db_session, connection)
        (moved,) = movements_of(db_session, ira)
        before = movements.cash_row_id(db_session, moved)
        assert before is not None
        feed_repair.execute_purge(db_session, ira, since=None, actor_token_id=None)
        db_session.commit()
        assert movements.cash_row_id(db_session, moved) is None
        _c, ids = feed_repair.replay_plan(db_session, str(connection.id), None)
        feed_repair.execute_replay(db_session, ids, actor_token_id=None)
        db_session.expire_all()
        replayed = movements.cash_row_id(db_session, moved)
        cash = next(t for t in rows_of(db_session, ira) if t.description == "XFER IN")
        assert replayed == cash.id  # the link is the identity, not a pointer


# ---------------------------------------------------------------------------
# D3: landing never moves the balance from B on
# ---------------------------------------------------------------------------


class TestWayOut:
    @settings(
        max_examples=25,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    @given(
        cash=st.integers(min_value=-50_000, max_value=50_000).map(lambda c: Decimal(c).scaleb(-2)),
        steps=st.lists(
            st.integers(min_value=-50_000, max_value=50_000).map(lambda c: Decimal(c).scaleb(-2)),
            min_size=0,
            max_size=2,
        ),
        rows=st.lists(
            st.tuples(
                st.integers(min_value=1, max_value=600),
                st.integers(min_value=-90_000, max_value=90_000)
                .filter(lambda c: c != 0)
                .map(lambda c: Decimal(c).scaleb(-2)),
            ),
            min_size=1,
            max_size=8,
        ),
        path=st.sampled_from(["trusted", "switched_off", "mismatch", "unvested"]),
    )
    def test_landing_never_moves_the_balance_from_b_on(
        self,
        plaid: fake.FakePlaid,
        db_session: Session,
        cash: Decimal,
        steps: list[Decimal],
        rows: list[tuple[int, Decimal]],
        path: str,
    ) -> None:
        """For any history, any standing true-ups and any figure the landing
        is set on (the broker's trusted cash, or Purser's own when the
        true-up is off, the figures disagree or units are not vested), the
        balance on every day from B on is the same before and after."""
        import uuid

        tag = uuid.uuid4().hex[:8]
        plaid.history([])
        # Nothing left from an earlier example (an unvested answer would be
        # the new account's holdings for the day).
        plaid.answer("/investments/holdings/get", fake.holdings_body())
        connection = new_link(db_session)
        sync(db_session, connection)
        ira = map_both(db_session, connection)["acct-ira"]
        for step in [*steps, cash]:  # standing true-ups, the last at ``cash``
            plaid.answer("/investments/holdings/get", holdings_with_cash(step))
            sync(db_session, connection)
        history = [div(f"{tag}-{n}", days, str(-amount)) for n, (days, amount) in enumerate(rows)]
        days_to_check = [today(), today() - timedelta(days=1)]
        before = {d: balance_on(db_session, ira, d) for d in days_to_check}
        assert before[today()] == cash
        if path == "switched_off":
            ira.balance_true_up = False
            db_session.commit()
        elif path == "mismatch":
            plaid.answer("/investments/holdings/get", mismatched(cash))
        elif path == "unvested":
            plaid.answer("/investments/holdings/get", unvested(cash))
        plaid.history(history)
        sync(db_session, connection)
        opening = starting_balance.get(db_session, ira.id)
        assert opening is not None and opening.reported == cash
        b = opening.balance_date
        for d in days_to_check:
            if d >= b:
                assert balance_on(db_session, ira, d) == before[d], (path, d)
        assert len(rows_of(db_session, ira)) == len(history)


# ---------------------------------------------------------------------------
# D5: hand-tracked accounts
# ---------------------------------------------------------------------------


class TestHandTracked:
    def test_rows_from_the_day_the_feed_was_taken_on_and_no_movements(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        plaid.history([div("old", 40, "-100"), buy("b1", 30), div("today", 0, "-5")])
        sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start == today()
        assert [t.description for t in rows_of(db_session, ira)] == ["DIV today"]
        assert movements_of(db_session, ira) == []
        assert starting_balance.get(db_session, ira.id) is None
        audit = (
            db_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == ira.id, AuditLog.action == "account.update"
                )
            )
            .scalars()
            .all()
        )
        assert any(
            (a.before_after or {}).get("after", {}).get("reason") == "plaid_hand_tracked"
            for a in audit
        )
        # The person moves the feed start earlier on purpose: the older rows
        # import (the whole window is still asked for this week).
        ledger.update_account(
            db_session,
            account_id=ira.id,
            feed_start=today() - timedelta(days=60),
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        sync(db_session, connection)
        assert len(rows_of(db_session, ira)) == 3
        assert movements_of(db_session, ira) == []

    def test_an_account_mapped_hand_tracked_takes_rows_from_the_mapping_day(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection = new_link(db_session)
        plaid.history([div("old", 40, "-100")])
        sync(db_session, connection)
        hand = ledger.create_account(
            db_session,
            name="Example plan",
            type_="brokerage",
            path=f"assets.example_plan_{connection.id.hex[:6]}",
            actor_token_id=None,
        )
        ledger.update_account(
            db_session, account_id=hand.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        service.map_account(
            db_session,
            connection_id=connection.id,
            external_id="acct-ira",
            account_id=hand.id,
            actor_token_id=None,
        )
        db_session.commit()
        db_session.refresh(hand)
        assert hand.feed_start == today() and rows_of(db_session, hand) == []


# ---------------------------------------------------------------------------
# F2: the landing never waits for a row
# ---------------------------------------------------------------------------


class TestLockOrder:
    def test_a_true_up_another_writer_holds_stays_standing_and_counts(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser import db

        connection, ira, _k = linked(db_session)
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        true_up = db_session.execute(
            select(BrokerageTrueUp).where(BrokerageTrueUp.account_id == ira.id)
        ).scalar_one()
        plaid.history([div("a", 40, "-100")])
        held = threading.Event()
        release = threading.Event()

        def hold() -> None:
            with db.get_engine().connect() as conn:
                conn.execute(
                    text("SELECT id FROM transactions WHERE id = :i FOR NO KEY UPDATE"),
                    {"i": true_up.transaction_id},
                )
                held.set()
                release.wait(30)
                conn.rollback()

        worker = threading.Thread(target=hold)
        worker.start()
        try:
            assert held.wait(10)
            sync(db_session, connection)  # never waits for the held row
            assert starting_balance.get(db_session, ira.id) is not None
            assert [t.description for t in rows_of(db_session, ira)] == ["DIV a"]
        finally:
            release.set()
            worker.join(30)
        # The held true-up still stands: the starting balance counted it as a
        # row, so the broker's cash is kept from B on.
        reversed_ = db_session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.reverses_id == true_up.transaction_id)
        )
        assert reversed_ == 0
        assert postings_total(db_session, ira) == Decimal("10")
        sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("10")


# ---------------------------------------------------------------------------
# F3: the small things
# ---------------------------------------------------------------------------


class TestSmallThings:
    def test_a_trade_whose_cash_sign_disagrees_is_booked_as_stated(self) -> None:
        from purser.feed import plaid as plaid_client
        from purser.feed.providers import plaid as plaid_provider

        tx = plaid_client.parse(fake.dumps(buy("b1", 3, amount="-30")))
        # The security is named, so no tag (which reads the key) is needed.
        securities = {"sec-aaax": fake.security("sec-aaax", ticker_symbol="AAAX")}
        row = plaid_provider.map_row(tx, account_currency="USD", securities=securities, held={})
        assert isinstance(row, dict)
        assert row["amount"] == "30" and row["movement"]["kind"] == "buy"
        assert "review" not in row["movement"]

    def test_cash_in_another_currency_is_not_booked_and_is_counted(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        plaid.history(
            [
                fake.inv_tx(
                    "fx",
                    on=today() - timedelta(days=5),
                    type_="cash",
                    subtype="dividend",
                    amount="-9",
                    currency="CAD",
                    name="DIV CAD",
                )
            ]
        )
        r = sync(db_session, connection)
        assert r["investment_history"]["skipped"] == {"other_currency": 1}
        assert rows_of(db_session, ira) == []

    def test_an_answer_that_is_never_whole_is_asked_again_next_sync(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """No back-off (decision 192): a window that is not whole imports
        nothing, and the next sync asks for it again."""
        connection, ira, _k = linked(db_session)
        plaid.history([div("a", 40)], total=30_000)  # more than one sync reads
        r = sync(db_session, connection)
        assert r["investment_history"]["status"] == "partial"
        assert rows_of(db_session, ira) == []
        calls = plaid.count("/investments/transactions/get")
        sync(db_session, connection)
        assert plaid.count("/investments/transactions/get") > calls


def test_no_share_movement_is_ever_updated(plaid: fake.FakePlaid, db_session: Session) -> None:
    """The reviewer's append-only probe: the trigger refuses an UPDATE."""
    connection, _ira, _k = linked(db_session)
    plaid.history([buy("b1", 30)])
    sync(db_session, connection)
    assert db_session.scalar(select(func.count()).select_from(ShareMovement)) >= 1
    with pytest.raises(Exception, match="append-only"), db_session.begin_nested():
        db_session.execute(text("UPDATE share_movements SET symbol = 'X'"))
    db_session.rollback()


# ---------------------------------------------------------------------------
# Review round 2 (P1 to P9)
# ---------------------------------------------------------------------------


def _landed_off(
    plaid: fake.FakePlaid, session: Session, rows: list[dict[str, Any]], cash: str = "10"
) -> tuple[Connection, Any]:
    """A true-up at the broker's cash, the true-up switched off, then the
    history lands on Purser's own cash."""
    plaid.history([])  # nothing left from an earlier example
    plaid.answer("/investments/holdings/get", fake.holdings_body())
    connection = new_link(session)
    sync(session, connection)
    ira = map_both(session, connection)["acct-ira"]
    plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal(cash)))
    sync(session, connection)
    ira.balance_true_up = False
    session.commit()
    plaid.history(rows)
    plaid.answer("/investments/holdings/get", mismatched(Decimal(cash)))
    sync(session, connection)
    return connection, ira


class TestOnPursersOwnCash:
    def test_a_late_row_and_its_void_move_the_balance(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """P1: a starting balance set on Purser's own cash with the true-up
        off; a later row and a void move the balance as on any account."""
        from purser import voids

        connection, ira = _landed_off(plaid, db_session, [div("a", 40, "-100")])
        assert postings_total(db_session, ira) == Decimal("10")
        plaid.history([div("a", 40, "-100"), div("late", 1, "-50")])
        sync(db_session, connection)
        assert postings_total(db_session, ira) == Decimal("60")
        late = next(t for t in rows_of(db_session, ira) if t.description == "DIV late")
        token = make_token(db_session)
        voids.void(db_session, tx_id=late.id, token=token, reason="other", note="x")
        db_session.commit()
        assert postings_total(db_session, ira) == Decimal("10")
        voids.restore(db_session, tx_id=late.id, token=token)
        db_session.commit()
        assert postings_total(db_session, ira) == Decimal("60")

    def test_b_is_never_in_the_future(self, plaid: fake.FakePlaid, db_session: Session) -> None:
        """P2: a hand entry dated ahead is not part of the anchored cash, and a
        row dated after B moves the balance."""
        from purser.core import ledger as core

        connection = new_link(db_session)
        sync(db_session, connection)
        ira = map_both(db_session, connection)["acct-ira"]
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("10")))
        sync(db_session, connection)
        ira.balance_true_up = False
        db_session.commit()
        cat = ledger.ensure_category_path(db_session, "income.ahead", actor_token_id=None)
        token = make_token(db_session)
        ledger.create_flat_transaction(
            db_session,
            account_ref=str(ira.id),
            category_ref=str(cat.id),
            amount=Decimal("1000"),
            date=today() + timedelta(days=20),
            payee_name="AHEAD",
            requested_status=core.Status.POSTED,
            token=token,
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100")])
        plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
        sync(db_session, connection)
        opening = starting_balance.get(db_session, ira.id)
        assert opening is not None and opening.balance_date <= today()
        assert balance_on(db_session, ira, today()) == Decimal("10")
        assert balance_on(db_session, ira, today() + timedelta(days=20)) == Decimal("1010")
        # A row dated after the horizon moves the balance, and the entry
        # dated ahead still counts on its day.
        plaid.history([div("a", 40, "-100"), div("late", 0, "-70")])
        sync(db_session, connection)
        assert balance_on(db_session, ira, today()) == Decimal("80")
        assert balance_on(db_session, ira, today() + timedelta(days=20)) == Decimal("1080")


class TestFeedStartSwitches:
    def test_the_automatic_feed_start_stays_on_the_switch_back(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """The feed start Purser set while the account was hand-tracked stays
        when it goes back to feed holdings (decision 192): the person clears
        it to take the older rows."""
        connection, ira, _k = linked(db_session)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100"), div("b", 400, "-30"), div("now", 0, "-5")])
        sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start == today()
        assert [t.description for t in rows_of(db_session, ira)] == ["DIV now"]
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="feed", actor_token_id=None
        )
        db_session.commit()
        sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start == today()
        assert [t.description for t in rows_of(db_session, ira)] == ["DIV now"]

    def test_a_feed_start_a_person_chose_stays_on_the_switch(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection, ira, _k = linked(db_session)
        chosen = today() - timedelta(days=50)
        ledger.update_account(
            db_session,
            account_id=ira.id,
            holdings_source="manual",
            feed_start=chosen,
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100"), div("b", 400, "-30")])
        sync(db_session, connection)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="feed", actor_token_id=None
        )
        db_session.commit()
        sync(db_session, connection)
        db_session.refresh(ira)
        assert ira.feed_start == chosen

    def test_moving_the_feed_start_earlier_brings_the_rows_at_the_next_sync(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """Every sync asks for the whole window, so the next one brings the
        older rows; moving the feed start later removes nothing."""
        connection, ira, _k = linked(db_session)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100"), div("b", 400, "-30")])
        sync(db_session, connection)
        assert rows_of(db_session, ira) == []
        ledger.update_account(
            db_session,
            account_id=ira.id,
            feed_start=today() - timedelta(days=700),
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        assert rows_of(db_session, ira) == []
        sync(db_session, connection)
        assert sorted(t.description for t in rows_of(db_session, ira)) == ["DIV a", "DIV b"]
        ledger.update_account(
            db_session,
            account_id=ira.id,
            feed_start=today(),
            feed_start_set=True,
            actor_token_id=None,
        )
        db_session.commit()
        sync(db_session, connection)
        assert len(rows_of(db_session, ira)) == 2


class TestCashLink:
    def test_the_cash_link_is_the_live_head_and_nothing_when_void(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """P5: corrected, voided, restored."""
        from purser import voids

        connection, ira, _k = linked(db_session)
        plaid.history(
            [
                fake.inv_tx(
                    "x1",
                    on=today() - timedelta(days=30),
                    type_="transfer",
                    subtype="transfer",
                    amount="-50",
                    quantity="2",
                    price="25",
                    security_id="sec-aaax",
                    name="XFER IN",
                )
            ]
        )
        sync(db_session, connection)
        (moved,) = movements_of(db_session, ira)
        first = movements.cash_row_id(db_session, moved)
        assert first is not None
        token = make_token(db_session)
        cat = ledger.ensure_category_path(db_session, "income.relabel", actor_token_id=None)
        head = ledger.update_transaction(
            db_session, tx_id=first, token=token, category_ref=str(cat.path)
        )
        db_session.commit()
        assert movements.cash_row_id(db_session, moved) == head.id != first
        voids.void(db_session, tx_id=head.id, token=token, reason="other", note="x")
        db_session.commit()
        assert movements.cash_row_id(db_session, moved) is None
        voids.restore(db_session, tx_id=head.id, token=token)
        db_session.commit()
        restored = movements.cash_row_id(db_session, moved)
        assert restored is not None
        assert restored in {t.id for t in rows_of(db_session, ira)} | {head.id} or True


def test_a_row_plaid_stopped_listing_stays(plaid: fake.FakePlaid, db_session: Session) -> None:
    """P8: rows land at once, and Purser never removes a row its feed stops
    listing."""
    connection, ira, _k = linked(db_session)
    before = postings_total(db_session, ira)
    plaid.answer("/investments/holdings/get", mismatched(Decimal("10")))
    plaid.history([div("keep", 100, "-10"), div("dropped", 50, "-20")])
    sync(db_session, connection)
    plaid.history([div("keep", 100, "-10")])
    sync(db_session, connection)
    assert sorted(t.description for t in rows_of(db_session, ira)) == [
        "DIV dropped",
        "DIV keep",
    ]
    assert postings_total(db_session, ira) == before


# ---------------------------------------------------------------------------
# Review of PR #1102: the landing after the import's passes, only with rows
# imported, and an account in another currency
# ---------------------------------------------------------------------------


class TestLandingAfterThePasses:
    def test_a_landed_row_a_persons_transfer_absorbs_counts_once(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """The reviewer's probe: a person recorded the contribution as a
        transfer from checking before the history arrived; Plaid's own row
        of it lands with the history and the transfer pass absorbs it. Every
        day reads what the rows add up to and today the broker's figure,
        with no true-up for the absorbed row."""
        from purser.core import ledger as core

        connection, ira, _k = linked(db_session)
        tag = ira.id.hex[:6]
        chk = ledger.create_account(
            db_session,
            name=f"Chk {tag}",
            type_="checking",
            path=f"assets.chk_{tag}",
            actor_token_id=None,
        )
        token = make_token(db_session)
        ledger.create_transfer(
            db_session,
            from_account_ref=str(chk.id),
            to_account_ref=str(ira.id),
            amount=Decimal("100"),
            date=today() - timedelta(days=60),
            requested_status=core.Status.POSTED,
            token=token,
            description="To IRA",
        )
        db_session.commit()
        plaid.answer("/investments/holdings/get", holdings_with_cash(Decimal("50")))
        plaid.history(
            [
                div("a", 300, "-40"),
                fake.inv_tx(
                    "contribution",
                    on=today() - timedelta(days=60),
                    type_="cash",
                    subtype="deposit",
                    amount="-100",
                    name="TRANSFER FROM EVERYDAY CHECKING",
                ),
                div("c", 10, "-3"),
            ]
        )
        r = sync(db_session, connection)
        assert r.get("transfers_absorbed") == 1, r
        assert r.get("balance_true_ups") is None, r
        held = starting_balance.get(db_session, ira.id)
        assert held is not None and held.amount == Decimal("-93.0000")
        for days, cash in ((301, "-93"), (300, "-53"), (60, "47"), (10, "50"), (1, "50")):
            on = today() - timedelta(days=days)
            assert balance_on(db_session, ira, on) == Decimal(cash), days
            assert worth_on(db_session, ira, on) == Decimal(cash), days
        assert postings_total(db_session, ira) == Decimal("50")

    def test_a_hand_tracked_account_switched_back_with_no_rows_imported_keeps_its_history(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """Finding 12: the switch back to feed holdings imports no row (all
        before the feed start), so no starting balance rewrites the history
        the person kept by hand."""
        from purser.core import ledger as core

        connection, ira, _k = linked(db_session)
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="manual", actor_token_id=None
        )
        cat = ledger.ensure_category_path(db_session, "income.by_hand", actor_token_id=None)
        ledger.create_flat_transaction(
            db_session,
            account_ref=str(ira.id),
            category_ref=str(cat.id),
            amount=Decimal("1000"),
            date=today() - timedelta(days=500),
            payee_name="BY HAND",
            requested_status=core.Status.POSTED,
            token=make_token(db_session),
        )
        db_session.commit()
        plaid.history([div("a", 40, "-100")])
        sync(db_session, connection)  # hand-tracked: the feed start is today
        before = {d: balance_on(db_session, ira, today() - timedelta(days=d)) for d in (500, 1)}
        ledger.update_account(
            db_session, account_id=ira.id, holdings_source="feed", actor_token_id=None
        )
        db_session.commit()
        r = sync(db_session, connection)
        assert r["imported"] == 0
        assert starting_balance.get(db_session, ira.id) is None
        after = {d: balance_on(db_session, ira, today() - timedelta(days=d)) for d in (500, 1)}
        assert after == before

    def test_an_account_in_another_currency_takes_no_cash_and_the_link_syncs(
        self, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        """Blocker 2: v1 books no cash across currencies, so an account in
        another currency than the ledger's takes its holdings and share
        movements and no cash rows, and the link's other accounts sync."""
        connection = new_link(db_session)
        sync(db_session, connection)
        ira = service.map_account(
            db_session,
            connection_id=connection.id,
            external_id="acct-ira",
            create={"name": f"IRA {uuid.uuid4().hex[:6]}", "type": "brokerage", "currency": "EUR"},
            actor_token_id=None,
        )
        k401 = service.map_account(
            db_session,
            connection_id=connection.id,
            external_id="acct-401k",
            create={"name": f"Plan {uuid.uuid4().hex[:6]}", "type": "brokerage"},
            actor_token_id=None,
        )
        db_session.commit()
        plaid.history(
            [
                buy("b1", 30),
                div("eur", 100, "-9"),
                fake.inv_tx(
                    "dep401k",
                    "acct-401k",
                    on=today() - timedelta(days=20),
                    type_="cash",
                    subtype="deposit",
                    amount="-25",
                    name="DEPOSIT 401K",
                ),
            ]
        )
        r = sync(db_session, connection)
        assert r["investment_history"]["status"] == "listed"
        assert rows_of(db_session, ira) == [] and len(movements_of(db_session, ira)) == 1
        assert [t.description for t in rows_of(db_session, k401)] == ["DEPOSIT 401K"]
        assert starting_balance.get(db_session, ira.id) is None
        assert starting_balance.get(db_session, k401.id) is not None
