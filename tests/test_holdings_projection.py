"""Manual holdings, end to end against real Postgres (issue #390, decision 88):
the position service, its timeline validation, the snapshot projection, and
switching an account's holdings source.

Properties (hypothesis):
- regenerating the projection yields identical rows, and a second pass
  changes nothing;
- every materialized date carries every position held that day, and the
  newest set at or before any day is the timeline on that day;
- feed rows are never touched, and no manual row is dated on or before the
  account's last feed snapshot.

Fixtures are synthetic: TEST / ACME-style symbols, made-up prices.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser import db
from purser.core import holdings as core
from purser.holdings import prices as price_service
from purser.holdings import projection, service
from purser.ledger import LedgerError
from purser.models import Account, HoldingsSnapshot, Position, PositionEvent, SecurityPrice
from tests.conftest import today


def _symbol(prefix: str = "T") -> str:
    """A symbol of its own per test/example: security_prices is global."""
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"


def _brokerage(session: Session, *, manual: bool = True) -> Account:
    from purser import ledger

    account = ledger.create_account(
        session,
        name="Broker",
        type_="brokerage",
        path=f"assets.broker_{uuid.uuid4().hex[:10]}",
        actor_token_id=None,
    )
    if manual:
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
    session.flush()
    return account


def _manual_rows(session: Session, account_id: uuid.UUID) -> list[tuple]:
    return [
        (r.as_of, r.position_id, r.quantity, r.cost_basis, r.market_value, r.price, r.price_as_of)
        for r in session.execute(
            select(HoldingsSnapshot)
            .where(HoldingsSnapshot.account_id == account_id, HoldingsSnapshot.source == "manual")
            .order_by(HoldingsSnapshot.as_of, HoldingsSnapshot.position_id)
        ).scalars()
    ]


def _price(session: Session, symbol: str, on: date, close: str, source: str = "tiingo") -> None:
    session.add(SecurityPrice(symbol=symbol, price_date=on, source=source, close=Decimal(close)))
    session.flush()


def _mapped(session: Session, account: Account) -> Account:
    """Give ``account`` a feed mapping: only a mapped account can take its
    holdings from the feed (decision 88)."""
    from purser.models import Connection

    connection = Connection(provider="simplefin")
    session.add(connection)
    session.flush()
    account.connection_id = connection.id
    account.external_id = f"SF-{uuid.uuid4().hex[:8]}"
    session.flush()
    return account


def _feed_snapshot(
    session: Session, account_id: uuid.UUID, on: date, symbol: str, quantity: str, market: str
) -> None:
    session.add(
        HoldingsSnapshot(
            account_id=account_id,
            as_of=on,
            symbol=symbol,
            quantity=Decimal(quantity),
            market_value=Decimal(market),
        )
    )
    session.flush()


# ---------------------------------------------------------------------------
# The service: timeline validation, C5, reversals, close
# ---------------------------------------------------------------------------


class TestRecordAndValidate:
    def test_record_position_opens_once_then_records(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        symbol = _symbol()
        first = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol.lower(),
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=5),
            token=None,
        )
        again = service.record_position(
            db_session,
            account_ref=account.path,
            symbol=symbol,
            quantity=Decimal("12"),
            as_of=today(),
            token=None,
        )
        assert first.created and not again.created
        assert first.position.id == again.position.id
        assert first.position.symbol == symbol  # normalized upper case
        assert first.position.opened_on == today() - timedelta(days=5)

    def test_future_dated_events_are_refused(self, db_session: Session) -> None:
        """C5: the projection runs to today, so a future event is refused."""
        account = _brokerage(db_session)
        with pytest.raises(LedgerError, match="in the future"):
            service.record_position(
                db_session,
                account_ref=str(account.id),
                symbol=_symbol(),
                quantity=Decimal("1"),
                as_of=today() + timedelta(days=1),
                token=None,
            )

    def test_backdated_event_that_breaks_a_later_point_names_the_date(
        self, db_session: Session
    ) -> None:
        account = _brokerage(db_session)
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=20),
            token=None,
        )
        sell_day = today() - timedelta(days=5)
        service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=sell_day,
            quantity=Decimal("8"),
            token=None,
        )
        with pytest.raises(LedgerError, match=sell_day.isoformat()):
            service.record_event(
                db_session,
                position_id=recorded.position.id,
                kind="set_quantity",
                occurred_on=today() - timedelta(days=10),
                quantity=Decimal("3"),
                token=None,
            )

    def test_backdating_moves_opened_on_earlier(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("1"),
            as_of=today(),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="buy",
            occurred_on=today() - timedelta(days=30),
            quantity=Decimal("1"),
            token=None,
        )
        assert recorded.position.opened_on == today() - timedelta(days=30)

    def test_shape_rules(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("1"),
            as_of=today(),
            token=None,
        )
        pid = recorded.position.id
        cases = [
            ({"kind": "set_quantity", "price": Decimal("1")}, "no price or fees"),
            ({"kind": "buy", "cost_basis": Decimal("1")}, "cost_basis applies"),
            ({"kind": "buy", "quantity": Decimal("0")}, "above zero"),
            (
                {"kind": "sell", "quantity": Decimal("0.00000000001"), "proceeds_to": "none"},
                "10 decimal places",
            ),
            ({"kind": "dividend"}, "kind must be one of"),
            ({"kind": "split"}, "ratio"),  # #624: a split takes a ratio (record_split)
        ]
        for overrides, message in cases:
            args = {"kind": "buy", "quantity": Decimal("1"), **overrides}
            with pytest.raises(LedgerError, match=message):
                service.record_event(
                    db_session, position_id=pid, occurred_on=today(), token=None, **args
                )

    def test_positions_need_a_manual_brokerage_account(self, db_session: Session) -> None:
        feed = _brokerage(db_session, manual=False)
        with pytest.raises(LedgerError, match="takes its holdings from the feed"):
            service.create_position(
                db_session, account_ref=str(feed.id), symbol=_symbol(), token=None
            )
        from purser import ledger

        checking = ledger.create_account(
            db_session,
            name="Chk",
            type_="checking",
            path=f"assets.chk_{uuid.uuid4().hex[:8]}",
            actor_token_id=None,
        )
        with pytest.raises(LedgerError, match="checking account"):
            service.create_position(
                db_session, account_ref=str(checking.id), symbol=_symbol(), token=None
            )

    def test_one_open_position_per_symbol(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        symbol = _symbol()
        service.create_position(db_session, account_ref=str(account.id), symbol=symbol, token=None)
        with pytest.raises(service.PositionConflict):
            service.create_position(
                db_session, account_ref=str(account.id), symbol=symbol, token=None
            )

    def test_events_are_append_only_in_the_database(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("1"),
            as_of=today(),
            token=None,
        )
        db_session.commit()
        from sqlalchemy.exc import DBAPIError

        with pytest.raises(DBAPIError, match="append-only"):
            db_session.execute(
                text("UPDATE position_events SET quantity = 2 WHERE id = :id"),
                {"id": recorded.event.id},
            )
        db_session.rollback()


class TestReplace:
    """#401: correcting a same-day event with ``replaces`` keeps its place."""

    def _day(self, session: Session) -> tuple[Account, Position, PositionEvent, PositionEvent]:
        account = _brokerage(session)
        day = today() - timedelta(days=5)
        opening = service.record_position(
            session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("100"),
            cost_basis=Decimal("1000"),
            as_of=day,
            token=None,
        )
        buy = service.record_event(
            session,
            position_id=opening.position.id,
            kind="buy",
            occurred_on=day,
            quantity=Decimal("10"),
            price=Decimal("12"),
            token=None,
        )
        return account, opening.position, opening.event, buy

    def _held(self, session: Session, account: Account, position: Position) -> tuple:
        state = next(
            s
            for s in service.position_states(session, account, include_closed=True, stale_days=7)
            if s.position.id == position.id
        )
        return state.quantity, state.cost_basis

    def test_the_issue_example(self, db_session: Session) -> None:
        account, position, opening, _ = self._day(db_session)
        assert self._held(db_session, account, position) == (Decimal("110"), Decimal("1120"))
        service.reverse_event(db_session, event_id=opening.id, token=None)
        fixed = service.record_event(
            db_session,
            position_id=position.id,
            kind="set_quantity",
            occurred_on=opening.occurred_on,
            quantity=Decimal("100"),
            cost_basis=Decimal("900"),
            replaces=opening.id,
            token=None,
        )
        assert fixed.replaces_id == opening.id
        assert self._held(db_session, account, position) == (Decimal("110"), Decimal("1020"))

    def test_without_replaces_it_still_goes_last(self, db_session: Session) -> None:
        account, position, opening, _ = self._day(db_session)
        service.reverse_event(db_session, event_id=opening.id, token=None)
        service.record_event(
            db_session,
            position_id=position.id,
            kind="set_quantity",
            occurred_on=opening.occurred_on,
            quantity=Decimal("100"),
            cost_basis=Decimal("900"),
            token=None,
        )
        assert self._held(db_session, account, position) == (Decimal("100"), Decimal("900"))

    def test_what_replaces_may_name(self, db_session: Session) -> None:
        account, position, opening, buy = self._day(db_session)

        def replace(target: uuid.UUID, on: date | None = None) -> PositionEvent:
            return service.record_event(
                db_session,
                position_id=position.id,
                kind="set_quantity",
                occurred_on=on or opening.occurred_on,
                quantity=Decimal("100"),
                replaces=target,
                token=None,
            )

        with pytest.raises(LedgerError, match="not reversed; reverse it first"):
            replace(opening.id)
        reversal = service.reverse_event(db_session, event_id=opening.id, token=None)
        with pytest.raises(LedgerError, match="names a reversal"):
            replace(reversal.id)
        with pytest.raises(LedgerError, match="carries the same date"):
            replace(opening.id, on=opening.occurred_on - timedelta(days=1))
        with pytest.raises(LedgerError, match="no event"):
            replace(uuid.uuid4())
        replace(opening.id)
        with pytest.raises(LedgerError, match="already replaced"):
            replace(opening.id)
        del account, buy


class TestReverseAndClose:
    def test_reversal_restores_the_history_and_the_rows(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        symbol = _symbol()
        _price(db_session, symbol, today() - timedelta(days=10), "10")
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("5"),
            as_of=today() - timedelta(days=10),
            token=None,
        )
        before = _manual_rows(db_session, account.id)
        mistake = service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="buy",
            occurred_on=today() - timedelta(days=4),
            quantity=Decimal("3"),
            price=Decimal("11"),
            token=None,
        )
        assert _manual_rows(db_session, account.id) != before
        reversal = service.reverse_event(db_session, event_id=mistake.id, token=None)
        assert reversal.reverses_id == mistake.id
        assert _manual_rows(db_session, account.id) == before
        with pytest.raises(LedgerError, match="already reversed"):
            service.reverse_event(db_session, event_id=mistake.id, token=None)
        with pytest.raises(LedgerError, match="cannot itself be reversed"):
            service.reverse_event(db_session, event_id=reversal.id, token=None)

    def test_a_reversal_that_breaks_a_later_point_is_refused(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        position = service.create_position(
            db_session,
            account_ref=str(account.id),
            symbol=_symbol(),
            opened_on=today() - timedelta(days=9),
            token=None,
        )
        buy = service.record_event(
            db_session,
            position_id=position.id,
            kind="buy",
            occurred_on=today() - timedelta(days=9),
            quantity=Decimal("4"),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today() - timedelta(days=2),
            quantity=Decimal("1"),
            token=None,
        )
        with pytest.raises(LedgerError, match="fewer than zero"):
            service.reverse_event(db_session, event_id=buy.id, token=None)

    def test_close_needs_zero_today(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("2"),
            as_of=today() - timedelta(days=3),
            token=None,
        )
        with pytest.raises(LedgerError, match="still holds 2"):
            service.update_position(
                db_session, position_id=recorded.position.id, close=True, token=None
            )
        service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today(),
            quantity=Decimal("2"),
            token=None,
        )
        closed = service.update_position(
            db_session, position_id=recorded.position.id, close=True, token=None
        )
        assert closed.closed_at is not None
        with pytest.raises(LedgerError, match="closed"):
            service.record_event(
                db_session,
                position_id=closed.id,
                kind="buy",
                occurred_on=today(),
                quantity=Decimal("1"),
                token=None,
            )


# ---------------------------------------------------------------------------
# The projection
# ---------------------------------------------------------------------------


class TestProjection:
    def test_rows_carry_price_and_value_and_a_tombstone_on_sell_out(
        self, db_session: Session
    ) -> None:
        account = _brokerage(db_session)
        symbol = _symbol()
        for n, close in ((12, "10"), (8, "12"), (2, "15")):
            _price(db_session, symbol, today() - timedelta(days=n), close)
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("3"),
            as_of=today() - timedelta(days=10),
            cost_basis=Decimal("25.50"),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today() - timedelta(days=5),
            quantity=Decimal("3"),
            token=None,
        )
        rows = _manual_rows(db_session, account.id)
        pid = recorded.position.id
        assert rows == [
            (
                today() - timedelta(days=10),
                pid,
                Decimal("3.000000"),
                Decimal("25.5000"),
                Decimal("30.0000"),
                Decimal("10.000000"),
                today() - timedelta(days=12),
            ),
            (
                today() - timedelta(days=8),
                pid,
                Decimal("3.000000"),
                Decimal("25.5000"),
                Decimal("36.0000"),
                Decimal("12.000000"),
                today() - timedelta(days=8),
            ),
            # Sold out: the tombstone, then nothing — the newer close on day -2
            # concerns no held position.
            (
                today() - timedelta(days=5),
                pid,
                Decimal("0"),
                Decimal("0"),
                Decimal("0"),
                None,
                None,
            ),
        ]

    def test_no_price_means_null_market_value_never_zero(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("7"),
            as_of=today(),
            token=None,
        )
        (row,) = _manual_rows(db_session, account.id)
        assert row[2] == Decimal("7") and row[4] is None

    def test_feed_implied_price_fills_the_gap(self, db_session: Session) -> None:
        """A feed snapshot of the same symbol elsewhere implies a close
        (market value / quantity), computed on read and never stored."""
        symbol = _symbol()
        other = _brokerage(db_session, manual=False)
        _feed_snapshot(db_session, other.id, today() - timedelta(days=1), symbol, "4", "50.00")
        account = _brokerage(db_session)
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("2"),
            as_of=today(),
            token=None,
        )
        (row,) = _manual_rows(db_session, account.id)
        assert row[5] == Decimal("12.5") and row[4] == Decimal("25.0000")
        stored = db_session.execute(
            select(SecurityPrice).where(SecurityPrice.symbol == symbol)
        ).all()
        assert stored == []

    def test_newest_close_wins_over_an_older_manual_one(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        symbol = _symbol()
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("1"),
            as_of=today() - timedelta(days=6),
            token=None,
        )
        price_service.record_price(
            db_session,
            symbol=symbol,
            price_date=today() - timedelta(days=6),
            close=Decimal("100"),
            token=None,
        )
        _price(db_session, symbol, today() - timedelta(days=1), "90")
        _price(db_session, symbol, today() - timedelta(days=6), "99")  # loses the same-day tie
        account = projection.lock_account(db_session, account.id)
        projection.project_account(db_session, account)
        rows = _manual_rows(db_session, account.id)
        assert [(r[0], r[5]) for r in rows] == [
            (today() - timedelta(days=6), Decimal("100")),
            (today() - timedelta(days=1), Decimal("90")),
        ]

    def test_a_second_pass_changes_nothing_and_marks_nothing(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        symbol = _symbol()
        _price(db_session, symbol, today() - timedelta(days=3), "5")
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("1"),
            as_of=today() - timedelta(days=3),
            token=None,
        )
        db_session.commit()
        db_session.execute(text("UPDATE balance_watermark SET networth_dirty_from = NULL"))
        account = projection.lock_account(db_session, account.id)
        result = projection.project_account(db_session, account)
        assert result == projection.ProjectionResult(None, 0, 0)
        assert (
            db_session.execute(text("SELECT networth_dirty_from FROM balance_watermark")).scalar()
            is None
        )
        db_session.rollback()

    def test_a_backdated_write_marks_net_worth_from_its_date(self, db_session: Session) -> None:
        account = _brokerage(db_session)
        symbol = _symbol()
        _price(db_session, symbol, today() - timedelta(days=40), "5")
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("1"),
            as_of=today() - timedelta(days=2),
            token=None,
        )
        db_session.execute(text("UPDATE balance_watermark SET networth_dirty_from = NULL"))
        service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="set_quantity",
            occurred_on=today() - timedelta(days=30),
            quantity=Decimal("4"),
            token=None,
        )
        cursor = db_session.execute(
            text("SELECT networth_dirty_from FROM balance_watermark")
        ).scalar()
        assert cursor == today() - timedelta(days=30)
        db_session.rollback()


class TestSwitchingSource:
    def test_feed_to_manual_keeps_feed_history_and_starts_after_it(
        self, db_session: Session
    ) -> None:
        symbol = _symbol()
        account = _brokerage(db_session, manual=False)
        last_feed = today() - timedelta(days=4)
        _feed_snapshot(db_session, account.id, today() - timedelta(days=9), symbol, "3", "30.00")
        _feed_snapshot(db_session, account.id, last_feed, symbol, "3", "33.00")
        from purser import ledger

        ledger.update_account(
            db_session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("5"),
            as_of=today() - timedelta(days=20),  # backdated into feed territory
            token=None,
        )
        rows = _manual_rows(db_session, account.id)
        assert rows and min(r[0] for r in rows) == last_feed + timedelta(days=1)
        feed = db_session.execute(
            select(HoldingsSnapshot.as_of, HoldingsSnapshot.market_value).where(
                HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.source == "feed"
            )
        ).all()
        assert sorted(feed) == [
            (today() - timedelta(days=9), Decimal("30.0000")),
            (last_feed, Decimal("33.0000")),
        ]
        # The first manual set is valued with the feed-implied close (33/3).
        assert rows[0][4] == Decimal("55.0000")

    def test_manual_to_feed_touches_no_row_and_freezes_positions(self, db_session: Session) -> None:
        """The switch back writes and deletes nothing: the hand-tracked set
        stays in effect (no dip) until the feed's first fetch ends the manual
        period. It records the day, the importer's line between the two."""
        from purser import ledger
        from purser.models import AuditLog

        account = _brokerage(db_session)
        symbol = _symbol()
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("2"),
            as_of=today() - timedelta(days=3),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="buy",
            occurred_on=today(),
            quantity=Decimal("1"),
            token=None,
        )
        before = _manual_rows(db_session, account.id)
        assert {r[0] for r in before} == {today() - timedelta(days=3), today()}
        _mapped(db_session, account)
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        assert _manual_rows(db_session, account.id) == before
        switched_at = account.holdings_source_changed_at
        assert switched_at is not None
        # The database stamps the switch with its own now(), a live instant:
        # a test that itself straddles midnight UTC sees it on the next day.
        assert switched_at.date() in {today(), today() + timedelta(days=1)}
        assert account.manual_period_open is True
        # Both switches ran in this one transaction (one timestamp): pick the
        # manual -> feed row by its content, not by order.
        (row,) = [
            r
            for r in db_session.execute(
                select(AuditLog).where(
                    AuditLog.entity_id == account.id, AuditLog.action == "account.update"
                )
            ).scalars()
            if r.before_after["before"]["holdings_source"] == "manual"
        ]
        assert row.before_after["after"]["holdings_source"] == "feed"
        assert row.before_after["after"]["holdings_source_changed_at"] == switched_at.isoformat()
        with pytest.raises(LedgerError, match="takes its holdings from the feed"):
            service.record_event(
                db_session,
                position_id=recorded.position.id,
                kind="buy",
                occurred_on=today(),
                quantity=Decimal("1"),
                token=None,
            )

    def test_a_switch_to_the_feed_needs_a_feed_mapping(self, db_session: Session) -> None:
        """With no feed to take over, the hand-tracked set would stay in effect
        forever: refused (422)."""
        from purser import ledger

        account = _brokerage(db_session)
        with pytest.raises(LedgerError, match="no feed mapping"):
            ledger.update_account(
                db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
            )
        assert account.holdings_source == "manual"

    def test_ending_the_period_with_nothing_reported_holds_nothing(
        self, db_session: Session
    ) -> None:
        """end_manual_period (the importer's, on a cash-only feed's first
        fetch): a MANUAL tombstone ends each hand-tracked position, so nothing
        manual stays current, the feed floor never moves, and one audit row
        records it; the history before stays."""
        from purser import ledger, networth
        from purser.models import AuditLog

        account = _mapped(db_session, _brokerage(db_session))
        symbol = _symbol()
        _price(db_session, symbol, today() - timedelta(days=5), "50")
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("4"),
            as_of=today() - timedelta(days=5),
            token=None,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        assert networth.holdings_addends(db_session, [account.id], as_of=today())[account.id][
            0
        ] == (Decimal("200"))  # the switch alone changes nothing
        deleted, ended = projection.end_manual_period(
            db_session, account, today(), reported=set(), raw_fetch_id=None
        )
        assert (deleted, ended) == (0, 1)
        zero = db_session.execute(
            select(
                HoldingsSnapshot.source, HoldingsSnapshot.quantity, HoldingsSnapshot.position_id
            ).where(HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.as_of == today())
        ).all()
        assert [tuple(r) for r in zero] == [("manual", Decimal("0.000000"), recorded.position.id)]
        assert projection.feed_floor(db_session, account.id) is None
        assert account.manual_period_open is False
        (audit,) = db_session.execute(
            select(AuditLog).where(
                AuditLog.entity_id == account.id, AuditLog.action == "account.manual_period_end"
            )
        ).scalars()
        assert audit.before_after["after"]["tombstones_written"] == 1
        for day in (today(), today() + timedelta(days=90)):
            assert networth.holdings_addends(db_session, [account.id], as_of=day) == {}
            assert networth.latest_holdings(db_session, account.id, as_of=day) == []
        assert networth.holdings_addends(
            db_session, [account.id], as_of=today() - timedelta(days=1)
        )[account.id][0] == Decimal("200")

    def test_a_sold_out_position_stays_sold_out_across_the_switch(
        self, db_session: Session
    ) -> None:
        from purser import ledger, networth

        account = _brokerage(db_session)
        symbol = _symbol()
        _price(db_session, symbol, today() - timedelta(days=5), "10")
        recorded = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=5),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=recorded.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today(),
            quantity=Decimal("10"),
            token=None,
        )
        assert networth.holdings_addends(db_session, [account.id], as_of=today()) == {}
        _mapped(db_session, account)
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        assert networth.holdings_addends(db_session, [account.id], as_of=today()) == {}
        assert networth.latest_holdings(db_session, account.id) == []

    def test_only_brokerage_accounts_switch(self, db_session: Session) -> None:
        from purser import ledger

        card = ledger.create_account(
            db_session,
            name="Card",
            type_="credit_card",
            path=f"liabilities.card_{uuid.uuid4().hex[:8]}",
            actor_token_id=None,
        )
        with pytest.raises(LedgerError, match="only to brokerage"):
            ledger.update_account(
                db_session, account_id=card.id, holdings_source="manual", actor_token_id=None
            )


# ---------------------------------------------------------------------------
# Properties against the database
# ---------------------------------------------------------------------------

_kinds = st.sampled_from(["set_quantity", "buy", "sell"])
_qty = st.decimals(min_value=Decimal("0.5"), max_value=Decimal("50"), places=2)


@st.composite
def histories(draw: st.DrawFn) -> dict:
    positions = draw(st.integers(min_value=1, max_value=3))
    events = [
        (
            draw(st.integers(min_value=0, max_value=positions - 1)),
            draw(_kinds),
            draw(st.integers(min_value=0, max_value=25)),  # days ago
            draw(_qty),
        )
        for _ in range(draw(st.integers(min_value=1, max_value=8)))
    ]
    closes = draw(
        st.lists(
            st.tuples(
                st.integers(min_value=0, max_value=positions - 1),
                st.integers(min_value=0, max_value=30),
                st.decimals(min_value=Decimal("1"), max_value=Decimal("500"), places=2),
                st.sampled_from(["manual", "tiingo"]),
            ),
            max_size=6,
        )
    )
    feed_days_ago = draw(st.none() | st.integers(min_value=0, max_value=20))
    return {"positions": positions, "events": events, "closes": closes, "feed": feed_days_ago}


def _build(session: Session, spec: dict) -> Account:
    symbols = [_symbol("P") for _ in range(spec["positions"])]
    account = _brokerage(session, manual=False)
    if spec["feed"] is not None:
        # The account's own feed history: the projection must start after it.
        _feed_snapshot(
            session, account.id, today() - timedelta(days=spec["feed"]), symbols[0], "1", "10.00"
        )
    from purser import ledger

    ledger.update_account(
        session, account_id=account.id, holdings_source="manual", actor_token_id=None
    )
    for index, days_ago, close, source in spec["closes"]:
        session.merge(
            SecurityPrice(
                symbol=symbols[index],
                price_date=today() - timedelta(days=days_ago),
                source=source,
                close=close,
            )
        )
    session.flush()
    positions = [
        service.create_position(
            session,
            account_ref=str(account.id),
            symbol=s,
            opened_on=today() - timedelta(days=30),
            token=None,
        )
        for s in symbols
    ]
    for index, kind, days_ago, quantity in spec["events"]:
        try:
            with session.begin_nested():
                service.record_event(
                    session,
                    position_id=positions[index].id,
                    kind=kind,
                    occurred_on=today() - timedelta(days=days_ago),
                    quantity=quantity,
                    token=None,
                    proceeds_to="none" if kind == "sell" else None,
                )
        except LedgerError:
            continue  # refused: the service keeps only valid histories
    return account


@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(histories())
def test_projection_is_regenerable_complete_and_respects_the_feed(
    migrated_engine: Engine, spec: dict
) -> None:
    with db.get_sessionmaker()() as session:
        account = _build(session, spec)
        first = _manual_rows(session, account.id)

        # A second pass changes nothing.
        locked = projection.lock_account(session, account.id)
        assert projection.project_account(session, locked) == projection.ProjectionResult(
            None, 0, 0
        )
        # Regenerated from nothing, the rows are identical.
        session.execute(
            text("DELETE FROM holdings_snapshots WHERE account_id = :a AND source = 'manual'"),
            {"a": account.id},
        )
        projection.project_account(session, locked)
        assert _manual_rows(session, account.id) == first

        # Feed rows untouched; no manual row on or before the last feed date.
        feed = (
            session.execute(
                select(HoldingsSnapshot.as_of).where(
                    HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.source == "feed"
                )
            )
            .scalars()
            .all()
        )
        assert len(feed) == (0 if spec["feed"] is None else 1)
        if feed:
            assert all(row[0] > max(feed) for row in first)

        # Every materialized date carries every position held that day, and
        # the newest set at or before any day is the timeline on that day.
        events = (
            session.execute(
                select(PositionEvent)
                .join(Position, Position.id == PositionEvent.position_id)
                .where(Position.account_id == account.id)
            )
            .scalars()
            .all()
        )
        by_position: dict[uuid.UUID, list[core.Event]] = {}
        for e in events:
            by_position.setdefault(e.position_id, []).append(projection.event_fact(e))
        timelines = {
            pid: core.Timeline(core.quantity_timeline(evs)) for pid, evs in by_position.items()
        }
        dates = sorted({row[0] for row in first})
        for day in dates:
            on_day = {row[1]: row for row in first if row[0] == day}
            for pid, timeline in timelines.items():
                if timeline.quantity_on(day) > 0:
                    assert on_day[pid][2] == timeline.quantity_on(day)
        if dates:
            for offset in range((today() - dates[0]).days + 1):
                day = dates[0] + timedelta(days=offset)
                newest = max(d for d in dates if d <= day)
                latest = {row[1]: row[2] for row in first if row[0] == newest}
                for pid, timeline in timelines.items():
                    assert latest.get(pid, Decimal(0)) == timeline.quantity_on(day)
        session.rollback()


def test_account_purge_removes_positions_events_and_manual_rows(
    clean_db: None, migrated_engine: Engine
) -> None:
    from purser.admin import account_delete

    with db.get_sessionmaker()() as session:
        account = _brokerage(session)
        recorded = service.record_position(
            session,
            account_ref=str(account.id),
            symbol=_symbol(),
            quantity=Decimal("2"),
            as_of=today(),
            token=None,
        )
        price_service.record_price(
            session,
            symbol=recorded.position.symbol,
            price_date=today(),
            close=Decimal("3"),
            token=None,
        )
        session.commit()
        plan = account_delete.preflight(session, account)
        assert plan["positions"] == 1 and plan["position_events"] == 1
        summary = account_delete.execute_delete(session, account, actor_token_id=None)
        session.commit()
        assert summary["positions_deleted"] == 1
        assert summary["position_events_deleted"] == 1
        assert summary["holdings_deleted"] == 1
        # Prices are global: they stay.
        assert (
            session.execute(
                select(SecurityPrice).where(SecurityPrice.symbol == recorded.position.symbol)
            )
            .scalars()
            .all()
        )


class TestConcurrentWrites:
    """A write that waits on the account lock acts on the position as the
    writer before it left it (decision 88): the position is read again
    after the lock, so a close committed meanwhile refuses the write, and a
    backdate that moved opened_on is never overwritten."""

    @staticmethod
    def _sold_out(symbol: str) -> tuple[uuid.UUID, uuid.UUID]:
        """A manual account whose position held 10 and was sold out on T-2
        (so it can be closed), committed; returns (position id, sell id)."""
        with db.get_sessionmaker()() as session:
            account = _brokerage(session)
            recorded = service.record_position(
                session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=Decimal("10"),
                as_of=today() - timedelta(days=5),
                token=None,
            )
            sell = service.record_event(
                session,
                position_id=recorded.position.id,
                kind="sell",
                proceeds_to="none",  # share mechanics only (cash: decision 103)
                occurred_on=today() - timedelta(days=2),
                quantity=Decimal("10"),
                token=None,
            )
            session.commit()
            return recorded.position.id, sell.id

    @staticmethod
    def _race(engine: Engine, first, contender) -> dict[str, object]:
        """Run ``first`` in one session and keep its account lock; start
        ``contender`` in another, wait until it is blocked on that lock, then
        commit the first. Returns the contender's outcome."""
        import threading
        import time

        outcome: dict[str, object] = {}
        maker = db.get_sessionmaker()
        holder = maker()
        try:
            first(holder)

            def run() -> None:
                with maker() as session:
                    try:
                        contender(session)
                        session.commit()
                        outcome["ok"] = True
                    except LedgerError as exc:
                        session.rollback()
                        outcome["ok"] = False
                        outcome["error"] = str(exc)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 15
            blocked = False
            with engine.connect() as conn:
                while time.monotonic() < deadline and not blocked:
                    blocked = (
                        conn.execute(
                            text(
                                "SELECT 1 FROM pg_stat_activity WHERE datname = current_database()"
                                " AND wait_event_type = 'Lock'"
                                " AND query ILIKE '%FROM accounts%FOR NO KEY UPDATE%'"
                            )
                        ).first()
                        is not None
                    )
                    conn.rollback()
                    if not blocked:
                        time.sleep(0.05)
            assert blocked, "the contender never waited on the account lock"
            holder.commit()
        finally:
            holder.close()
        thread.join(timeout=60)
        assert not thread.is_alive()
        return outcome

    def test_a_close_committed_while_a_record_waits_refuses_it(
        self, clean_db: None, migrated_engine: Engine
    ) -> None:
        position_id, _sell = self._sold_out(_symbol("R"))
        outcome = self._race(
            migrated_engine,
            lambda s: service.update_position(s, position_id=position_id, close=True, token=None),
            lambda s: service.record_event(
                s,
                position_id=position_id,
                kind="buy",
                occurred_on=today(),
                quantity=Decimal("7"),
                token=None,
            ),
        )
        assert outcome == {"ok": False, "error": outcome.get("error")}
        assert "closed" in str(outcome["error"])

    def test_a_close_committed_while_a_reversal_waits_refuses_it(
        self, clean_db: None, migrated_engine: Engine
    ) -> None:
        position_id, sell_id = self._sold_out(_symbol("V"))
        outcome = self._race(
            migrated_engine,
            lambda s: service.update_position(s, position_id=position_id, close=True, token=None),
            lambda s: service.reverse_event(s, event_id=sell_id, token=None),
        )
        assert outcome["ok"] is False and "closed" in str(outcome["error"])

    def test_a_backdate_committed_while_another_write_waits_keeps_opened_on(
        self, clean_db: None, migrated_engine: Engine
    ) -> None:
        position_id, _sell = self._sold_out(_symbol("O"))
        outcome = self._race(
            migrated_engine,
            lambda s: service.record_event(
                s,
                position_id=position_id,
                kind="buy",
                occurred_on=today() - timedelta(days=20),
                quantity=Decimal("1"),
                token=None,
            ),
            lambda s: service.record_event(
                s,
                position_id=position_id,
                kind="buy",
                occurred_on=today() - timedelta(days=10),
                quantity=Decimal("1"),
                token=None,
            ),
        )
        assert outcome["ok"] is True
        with db.get_sessionmaker()() as session:
            position = session.get(Position, position_id)
            assert position is not None
            assert position.opened_on == today() - timedelta(days=20)


class TestNoOverlap:
    """A symbol's positions on one account never overlap in time: a new one
    starts after the last date of a closed one, so a date never carries two
    positions in the same symbol (which would count the shares twice)."""

    @staticmethod
    def _closed(session: Session) -> tuple[Account, str]:
        """ACME held 10 from T-20, sold out on T-10, closed."""
        account = _brokerage(session)
        symbol = _symbol()
        _price(session, symbol, today() - timedelta(days=30), "10")
        first = service.record_position(
            session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=20),
            token=None,
        )
        service.record_event(
            session,
            position_id=first.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today() - timedelta(days=10),
            quantity=Decimal("10"),
            token=None,
        )
        service.update_position(session, position_id=first.position.id, close=True, token=None)
        return account, symbol

    def test_a_reversed_event_does_not_extend_a_closed_position(self, db_session: Session) -> None:
        """Only EFFECTIVE events bound a closed position (the projection's own
        definition): a sell-out first dated today by mistake, reversed and
        recorded on its real date, does not block a later position."""
        account = _brokerage(db_session)
        symbol = _symbol()
        _price(db_session, symbol, today() - timedelta(days=60), "10")
        first = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=40),
            token=None,
        )
        wrong = service.record_event(
            db_session,
            position_id=first.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today(),
            quantity=Decimal("10"),
            token=None,
        )
        service.reverse_event(db_session, event_id=wrong.id, token=None)
        service.record_event(
            db_session,
            position_id=first.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today() - timedelta(days=30),
            quantity=Decimal("10"),
            token=None,
        )
        service.update_position(db_session, position_id=first.position.id, close=True, token=None)
        again = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("5"),
            as_of=today() - timedelta(days=20),
            token=None,
        )
        assert again.created
        # The same-day rule stays: nothing may start ON its last effective date.
        with pytest.raises(service.PositionConflict):
            service.record_event(
                db_session,
                position_id=again.position.id,
                kind="set_quantity",
                occurred_on=today() - timedelta(days=30),
                quantity=Decimal("5"),
                token=None,
            )

    def test_a_closed_position_with_no_effective_event_blocks_nothing(
        self, db_session: Session
    ) -> None:
        """Recorded on the wrong account, reversed, closed: it never held
        anything, so the real holding may start on any date."""
        account = _brokerage(db_session)
        symbol = _symbol()
        wrong_day = today() - timedelta(days=100)
        mistaken = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("10"),
            as_of=wrong_day,
            token=None,
        )
        service.reverse_event(db_session, event_id=mistaken.event.id, token=None)
        service.update_position(
            db_session, position_id=mistaken.position.id, close=True, token=None
        )
        real = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("7"),
            as_of=today() - timedelta(days=200),
            token=None,
        )
        assert real.created and real.position.opened_on == today() - timedelta(days=200)

    @pytest.mark.parametrize("days_ago", [15, 10])
    def test_a_new_position_cannot_start_inside_a_closed_ones_history(
        self, db_session: Session, days_ago: int
    ) -> None:
        account, symbol = self._closed(db_session)
        with pytest.raises(service.PositionConflict, match="closed position"):
            service.record_position(
                db_session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=Decimal("10"),
                as_of=today() - timedelta(days=days_ago),
                token=None,
            )

    def test_one_starting_after_it_is_fine_and_counts_once(self, db_session: Session) -> None:
        from purser import networth

        account, symbol = self._closed(db_session)
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("4"),
            as_of=today() - timedelta(days=9),
            token=None,
        )
        on = today() - timedelta(days=5)
        assert networth.holdings_addends(db_session, [account.id], as_of=on)[account.id][0] == (
            Decimal("40")
        )

    def test_a_backdated_event_cannot_reach_into_it_either(self, db_session: Session) -> None:
        account, symbol = self._closed(db_session)
        second = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("4"),
            as_of=today() - timedelta(days=5),
            token=None,
        )
        with pytest.raises(service.PositionConflict, match="closed position"):
            service.record_event(
                db_session,
                position_id=second.position.id,
                kind="set_quantity",
                occurred_on=today() - timedelta(days=12),
                quantity=Decimal("4"),
                token=None,
            )


class TestOverlapBothWays:
    """The overlap check runs on every event and looks both ways (#390
    round 3, finding 9): what counts is the days each position holds shares
    plus its sell-out day, never its last effective event."""

    @staticmethod
    def _held_then_zeroed(session: Session) -> tuple[Account, str, uuid.UUID]:
        """Held 10 from T-40, set to 0 at T-30, a statement's '0 shares'
        re-recorded at T-10, closed."""
        account = _brokerage(session)
        symbol = _symbol()
        _price(session, symbol, today() - timedelta(days=50), "10")
        first = service.record_position(
            session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=40),
            token=None,
        )
        for days in (30, 10):
            service.record_event(
                session,
                position_id=first.position.id,
                kind="set_quantity",
                occurred_on=today() - timedelta(days=days),
                quantity=Decimal("0"),
                token=None,
            )
        service.update_position(session, position_id=first.position.id, close=True, token=None)
        return account, symbol, first.position.id

    def test_a_re_buy_after_the_sell_out_is_fine_despite_a_later_zero(
        self, db_session: Session
    ) -> None:
        from purser import networth

        account, symbol, _closed = self._held_then_zeroed(db_session)
        again = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("3"),
            as_of=today() - timedelta(days=20),
            token=None,
        )
        assert again.created
        for days in (20, 10, 0):
            on = today() - timedelta(days=days)
            assert networth.holdings_addends(db_session, [account.id], as_of=on)[account.id][
                0
            ] == Decimal("30")
        # The sell-out day itself stays refused (the same-day re-buy rule).
        with pytest.raises(service.PositionConflict, match="closed position"):
            service.record_event(
                db_session,
                position_id=again.position.id,
                kind="set_quantity",
                occurred_on=today() - timedelta(days=30),
                quantity=Decimal("3"),
                token=None,
            )

    def test_an_event_inside_the_span_is_refused_though_not_a_backdate(
        self, db_session: Session
    ) -> None:
        """Opened empty before the closed position's span, then given shares
        inside it: no date moved earlier, yet the two would overlap."""
        account, symbol, _closed = self._held_then_zeroed(db_session)
        empty = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("0"),
            as_of=today() - timedelta(days=60),
            token=None,
        )
        with pytest.raises(service.PositionConflict, match="closed position"):
            service.record_event(
                db_session,
                position_id=empty.position.id,
                kind="buy",
                occurred_on=today() - timedelta(days=35),
                quantity=Decimal("2"),
                token=None,
            )

    def test_a_reversal_that_extends_a_position_into_another_is_refused(
        self, db_session: Session
    ) -> None:
        """A position held T-20 to T-15; a closed one held T-10 to T-6.
        Reversing the first one's sell-out would leave it holding shares on
        the closed one's days: refused."""
        account = _brokerage(db_session)
        symbol = _symbol()
        later = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("2"),
            as_of=today() - timedelta(days=10),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=later.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today() - timedelta(days=5),
            quantity=Decimal("2"),
            token=None,
        )
        service.update_position(db_session, position_id=later.position.id, close=True, token=None)
        earlier = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("0"),
            as_of=today() - timedelta(days=25),
            token=None,
        )
        sold = service.record_event(
            db_session,
            position_id=earlier.position.id,
            kind="set_quantity",
            occurred_on=today() - timedelta(days=15),
            quantity=Decimal("0"),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=earlier.position.id,
            kind="set_quantity",
            occurred_on=today() - timedelta(days=20),
            quantity=Decimal("3"),
            token=None,
        )
        with pytest.raises(service.PositionConflict, match="closed position"):
            service.reverse_event(db_session, event_id=sold.id, token=None)

    def test_an_empty_closed_position_reopened_inside_another_is_refused_shares(
        self, db_session: Session
    ) -> None:
        """1b's reopen relies on this: a closed position that never held
        anything, reopened, may not gain shares inside another position's
        span, though its opened_on lies before it."""
        account = _brokerage(db_session)
        symbol = _symbol()
        mistaken = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=100),
            token=None,
        )
        service.reverse_event(db_session, event_id=mistaken.event.id, token=None)
        service.update_position(
            db_session, position_id=mistaken.position.id, close=True, token=None
        )
        held = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("5"),
            as_of=today() - timedelta(days=50),
            token=None,
        )
        service.record_event(
            db_session,
            position_id=held.position.id,
            kind="sell",
            proceeds_to="none",  # share mechanics only (cash: decision 103)
            occurred_on=today() - timedelta(days=20),
            quantity=Decimal("5"),
            token=None,
        )
        service.update_position(db_session, position_id=held.position.id, close=True, token=None)
        mistaken.position.closed_at = None  # reopened, as 1b's reopen does
        db_session.flush()
        with (
            pytest.raises(service.PositionConflict, match="closed position"),
            db_session.begin_nested(),
        ):
            service.record_event(
                db_session,
                position_id=mistaken.position.id,
                kind="set_quantity",
                occurred_on=today() - timedelta(days=30),
                quantity=Decimal("4"),
                token=None,
            )
        # Holding nothing there is no overlap; holding after the sell-out day is fine.
        service.record_event(
            db_session,
            position_id=mistaken.position.id,
            kind="set_quantity",
            occurred_on=today() - timedelta(days=19),
            quantity=Decimal("4"),
            token=None,
        )


def test_timeline_loads_leave_the_encrypted_notes_unread(db_session: Session) -> None:
    """The projection and every timeline check read only the columns a
    timeline needs: the notes are ciphertext, decrypted on load, and none of
    those paths shows them."""
    from sqlalchemy import inspect

    account = _brokerage(db_session)
    recorded = service.record_position(
        db_session,
        account_ref=str(account.id),
        symbol=_symbol(),
        quantity=Decimal("2"),
        as_of=today(),
        note="opening count",
        source_note="broker page",
        token=None,
    )
    db_session.expunge_all()
    rows = projection.position_events(db_session, [recorded.position.id])[recorded.position.id]
    unloaded = inspect(rows[0]).unloaded
    assert {"note", "source_note"} <= unloaded
    # Every column a timeline reads is loaded with the rows: a missing one
    # costs a SELECT per event when event_fact reads it (#404).
    assert not unloaded & {
        "occurred_on",
        "created_at",
        "kind",
        "quantity",
        "price",
        "fees",
        "cost_basis",
        "reverses_id",
        "replaces_id",
        "transaction_id",
    }
    assert rows[0].note == "opening count"  # still there on demand


class TestEarlierManualPeriods:
    """#402: after manual -> feed -> manual, a correction dated in the FIRST
    manual period reaches its rows. The projection writes manual rows
    outside the feed's runs (stretches of feed-dated sets with no manual-only
    date between them), not only after the last feed row."""

    def _round_trip(self, session: Session) -> tuple[Account, str, Position, date, date]:
        from purser import ledger

        account = _mapped(session, _brokerage(session))
        symbol = _symbol()
        d1, feed_from, feed_to = (today() - timedelta(days=n) for n in (20, 12, 8))
        _price(session, symbol, d1, "50")
        recorded = service.record_position(
            session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("4"),
            as_of=d1,
            token=None,
        )
        ledger.update_account(
            session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        projection.end_manual_period(
            session, account, feed_from, reported={symbol}, raw_fetch_id=None
        )
        day = feed_from
        while day <= feed_to:
            session.add(
                HoldingsSnapshot(
                    account_id=account.id,
                    as_of=day,
                    symbol=symbol,
                    quantity=Decimal("4"),
                    market_value=Decimal("200"),
                    source="feed",
                )
            )
            day += timedelta(days=1)
        session.flush()
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        return account, symbol, recorded.position, feed_from, feed_to

    def _values(self, session: Session, account: Account, source: str) -> dict[date, tuple]:
        return {
            r.as_of: (r.quantity, r.market_value)
            for r in session.execute(
                select(HoldingsSnapshot).where(
                    HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.source == source
                )
            ).scalars()
        }

    def test_a_price_in_the_first_period_reaches_its_rows(self, db_session: Session) -> None:
        account, symbol, _, feed_from, feed_to = self._round_trip(db_session)
        feed_before = self._values(db_session, account, "feed")
        price_service.record_price(
            db_session,
            symbol=symbol,
            price_date=today() - timedelta(days=18),
            close=Decimal("60"),
            token=None,
        )
        manual = self._values(db_session, account, "manual")
        first_period = {d: v for d, v in manual.items() if d < feed_from}
        assert first_period[today() - timedelta(days=18)] == (
            Decimal("4.000000"),
            Decimal("240.0000"),
        )
        assert not any(feed_from <= d <= feed_to for d in manual)  # the feed's run stays the feed's
        assert self._values(db_session, account, "feed") == feed_before
        # Later sets keep the recorded close: the feed-implied one is unchanged
        # across the run, so it keeps its first day, six days after the recorded
        # close, and a real close that recent outranks it (decision 94).
        assert manual[feed_to + timedelta(days=1)][1] == Decimal("240.0000")

    def test_a_backdated_sell_in_the_first_period_reaches_its_rows(
        self, db_session: Session
    ) -> None:
        account, _, position, feed_from, feed_to = self._round_trip(db_session)
        service.record_event(
            db_session,
            position_id=position.id,
            kind="sell",
            occurred_on=today() - timedelta(days=17),
            quantity=Decimal("1"),
            price=Decimal("50"),
            token=None,
        )
        manual = self._values(db_session, account, "manual")
        assert manual[today() - timedelta(days=17)] == (Decimal("3.000000"), Decimal("150.0000"))
        assert not any(feed_from <= d <= feed_to for d in manual)
        assert manual[feed_to + timedelta(days=1)][0] == Decimal("3.000000")


class TestPastPeriodsOfAFeedAccount:
    """#842 item 1, decision 340: on an account whose holdings come from the
    feed, the days before the feed's first snapshot (a history imported from
    a file, decision 170) follow a later close dated in them, as a manual
    account's days do: a manual close, a dropped provider close and the
    daily job all reach them, and net worth heals from the close's date. The
    feed's own days are never touched."""

    HELD, FEED_FROM, FEED_TO = 20, 10, 8  # days ago

    def _imported(self, session: Session) -> tuple[Account, str]:
        """A feed account holding 4 shares since ``HELD`` days ago, fed from
        ``FEED_FROM`` to ``FEED_TO`` days ago, with the days before the feed
        written the way the Quicken import writes them."""
        from purser.holdings import history

        account = _mapped(session, _brokerage(session, manual=False))
        symbol = _symbol()
        held = today() - timedelta(days=self.HELD)
        day = today() - timedelta(days=self.FEED_FROM)
        while day <= today() - timedelta(days=self.FEED_TO):
            _feed_snapshot(session, account.id, day, symbol, "4", "400.00")
            day += timedelta(days=1)
        _price(session, symbol, held, "10", source=core.SOURCE_MANUAL)
        history.apply(
            session,
            account,
            [history.plan(session, account, symbol, "EXAMPLE FUND", [history.Step(held, D4)])],
            token=None,
            today=today(),
            source_note="test",
        )
        locked = projection.lock_account(session, account.id)
        projection.project_account(session, locked, today=today(), before_feed=True)
        return account, symbol

    def _manual(self, session: Session, account: Account) -> dict[date, Decimal | None]:
        return {
            r.as_of: r.market_value
            for r in session.execute(
                select(HoldingsSnapshot).where(
                    HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.source == "manual"
                )
            ).scalars()
        }

    def _feed(self, session: Session, account: Account) -> list[tuple]:
        return sorted(
            session.execute(
                select(HoldingsSnapshot.as_of, HoldingsSnapshot.market_value).where(
                    HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.source == "feed"
                )
            ).all()
        )

    def _watermark(self, session: Session) -> date | None:
        found: date | None = session.execute(
            text("SELECT networth_dirty_from FROM balance_watermark")
        ).scalar_one_or_none()
        return found

    def test_a_manual_close_reaches_the_days_before_the_feed(self, db_session: Session) -> None:
        account, symbol = self._imported(db_session)
        assert self._manual(db_session, account) == {
            today() - timedelta(days=self.HELD): Decimal("40.0000")
        }
        feed = self._feed(db_session, account)
        db_session.execute(text("UPDATE balance_watermark SET networth_dirty_from = NULL"))
        corrected = today() - timedelta(days=15)
        recorded = price_service.record_price(
            db_session, symbol=symbol, price_date=corrected, close=Decimal("12"), token=None
        )
        assert recorded.accounts == 1
        assert self._manual(db_session, account) == {
            today() - timedelta(days=self.HELD): Decimal("40.0000"),
            corrected: Decimal("48.0000"),
        }
        assert self._feed(db_session, account) == feed
        assert self._watermark(db_session) == corrected

    def test_a_close_in_the_feeds_days_writes_nothing_there(self, db_session: Session) -> None:
        account, symbol = self._imported(db_session)
        before = self._manual(db_session, account)
        feed = self._feed(db_session, account)
        price_service.record_price(
            db_session,
            symbol=symbol,
            price_date=today() - timedelta(days=self.FEED_TO),
            close=Decimal("99"),
            token=None,
        )
        assert self._manual(db_session, account) == before
        assert self._feed(db_session, account) == feed

    def test_closes_imported_later_reach_them(self, db_session: Session) -> None:
        account, symbol = self._imported(db_session)
        corrected = today() - timedelta(days=16)
        stored = price_service.record_closes(
            db_session, {symbol: {corrected: Decimal("11")}}, token=None, source_note="test"
        )
        assert stored.accounts == 1
        assert self._manual(db_session, account)[corrected] == Decimal("44.0000")

    def test_dropped_provider_closes_leave_them(self, db_session: Session) -> None:
        account, symbol = self._imported(db_session)
        provider_day = today() - timedelta(days=14)
        _price(db_session, symbol, provider_day, "13")
        price_service.record_price(
            db_session,
            symbol=symbol,
            price_date=today() - timedelta(days=self.HELD),
            close=Decimal("10"),
            token=None,
        )
        assert self._manual(db_session, account)[provider_day] == Decimal("52.0000")
        dropped = price_service.drop_provider_closes(db_session, symbol=symbol, token=None)
        assert dropped.accounts == 1
        assert provider_day not in self._manual(db_session, account)

    def test_a_feed_account_never_gains_rows_before_its_feed_history(
        self, db_session: Session
    ) -> None:
        """Fed, then tracked by hand with a holding backdated before the
        feed (#402: no row there), then fed again: a close in those days
        still writes nothing before the feed's first snapshot."""
        from purser import ledger

        symbol = _symbol()
        account = _mapped(db_session, _brokerage(db_session, manual=False))
        first_feed = today() - timedelta(days=9)
        _feed_snapshot(db_session, account.id, first_feed, symbol, "3", "30.00")
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("5"),
            as_of=today() - timedelta(days=20),
            token=None,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        before = self._manual(db_session, account)
        assert min(before) > first_feed
        price_service.record_price(
            db_session,
            symbol=symbol,
            price_date=today() - timedelta(days=15),
            close=Decimal("12"),
            token=None,
        )
        assert self._manual(db_session, account) == before

    # The other ways a feed account comes to have manual periods behind it.

    def _hand_tracked(self, session: Session, *, feed_run: tuple[int, int] | None = None):
        """A mapped account tracked by hand from ``HELD`` days ago (4 shares,
        a recorded close of 10), after a feed run ``feed_run`` (days ago)
        when given, then switched to the feed."""
        from purser import ledger

        account = _mapped(session, _brokerage(session, manual=feed_run is None))
        symbol = _symbol()
        if feed_run is not None:
            day = today() - timedelta(days=feed_run[0])
            while day <= today() - timedelta(days=feed_run[1]):
                _feed_snapshot(session, account.id, day, symbol, "4", "400.00")
                day += timedelta(days=1)
            ledger.update_account(
                session, account_id=account.id, holdings_source="manual", actor_token_id=None
            )
        held = today() - timedelta(days=self.HELD)
        _price(session, symbol, held, "10", source=core.SOURCE_MANUAL)
        service.record_position(
            session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=D4,
            as_of=held,
            token=None,
        )
        ledger.update_account(
            session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        return account, symbol

    def _first_fetch(self, session: Session, account: Account, symbol: str) -> None:
        """The first fetch after the switch, ``FEED_FROM`` days ago, ends the
        period, and the feed runs to ``FEED_TO`` days ago."""
        on = today() - timedelta(days=self.FEED_FROM)
        projection.end_manual_period(session, account, on, reported={symbol}, raw_fetch_id=None)
        day = on
        while day <= today() - timedelta(days=self.FEED_TO):
            _feed_snapshot(session, account.id, day, symbol, "4", "400.00")
            day += timedelta(days=1)

    def _corrected(self, session: Session, symbol: str) -> date:
        corrected = today() - timedelta(days=15)
        price_service.record_price(
            session, symbol=symbol, price_date=corrected, close=Decimal("12"), token=None
        )
        return corrected

    def test_manual_to_feed_after_the_first_fetch(self, db_session: Session) -> None:
        account, symbol = self._hand_tracked(db_session)
        self._first_fetch(db_session, account, symbol)
        feed = self._feed(db_session, account)
        corrected = self._corrected(db_session, symbol)
        manual = self._manual(db_session, account)
        assert manual[corrected] == Decimal("48.0000")
        assert max(manual) < today() - timedelta(days=self.FEED_FROM)
        assert self._feed(db_session, account) == feed

    def test_manual_to_feed_before_any_fetch_stays_as_switched(self, db_session: Session) -> None:
        """The hand-tracked set stays in effect until the first fetch (decision
        88): that period is the current one, and the feed's to end."""
        account, symbol = self._hand_tracked(db_session)
        before = self._manual(db_session, account)
        self._corrected(db_session, symbol)
        assert self._manual(db_session, account) == before

    def test_the_gap_between_two_feed_runs(self, db_session: Session) -> None:
        account, symbol = self._hand_tracked(db_session, feed_run=(30, 25))
        self._first_fetch(db_session, account, symbol)
        feed = self._feed(db_session, account)
        corrected = self._corrected(db_session, symbol)
        manual = self._manual(db_session, account)
        assert manual[corrected] == Decimal("48.0000")
        assert all(today() - timedelta(days=25) < d < today() - timedelta(days=10) for d in manual)
        assert self._feed(db_session, account) == feed

    def test_a_period_a_lost_mapping_ended_stays_as_it_ended(self, db_session: Session) -> None:
        """Unmapped while its period was open, the account's period ends today
        with tombstones (decision 88) and no feed run follows it: it is still
        the account's current period, so nothing re-projects it."""
        account, symbol = self._hand_tracked(db_session)
        projection.lock_account(db_session, account.id)
        assert service.end_period_unmapped(db_session, account, actor_token_id=None)
        before = self._manual(db_session, account)
        assert before[today()] == Decimal("0.0000")  # the tombstone
        self._corrected(db_session, symbol)
        assert self._manual(db_session, account) == before

    def test_a_first_fetch_dated_tomorrow_gets_no_manual_row_after_today(
        self, db_session: Session
    ) -> None:
        """The feed dates a fetch by UTC, so an evening fetch west of UTC
        dates the feed's first set tomorrow. The period before it ends today
        and is not the current one: a sale's cash still in transit writes no
        set on its settle day, inside the feed's run."""
        from purser import ledger

        account = _mapped(db_session, _brokerage(db_session))
        symbol = _symbol()
        _price(db_session, symbol, today() - timedelta(days=10), "50", source=core.SOURCE_MANUAL)
        position = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("100"),
            as_of=today() - timedelta(days=10),
            token=None,
        ).position
        service.record_event(
            db_session,
            position_id=position.id,
            kind="sell",
            occurred_on=today(),
            quantity=Decimal("20"),
            price=Decimal("50"),
            settle_on=today() + timedelta(days=2),
            token=None,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        tomorrow = today() + timedelta(days=1)
        projection.end_manual_period(
            db_session, account, tomorrow, reported={symbol}, raw_fetch_id=None
        )
        _feed_snapshot(db_session, account.id, tomorrow, symbol, "80", "4000.00")
        price_service.record_price(
            db_session, symbol=symbol, price_date=today(), close=Decimal("51"), token=None
        )
        manual = self._manual(db_session, account)
        assert max(manual) == today()
        assert manual[today()] == Decimal("5080.0000")  # 80 x 51 and 1000 in transit


D4 = Decimal("4")


def test_the_daily_job_reaches_the_days_before_the_feed(clean_db: None) -> None:
    """A close stored for a date before a feed account's first snapshot
    reaches that day by the daily job's projection (decision 340), with no
    provider configured: the job re-projects every account with positions."""
    past = TestPastPeriodsOfAFeedAccount()
    maker = db.get_sessionmaker()
    with maker() as session:
        account, symbol = past._imported(session)
        session.commit()
    stored_day = today() - timedelta(days=12)
    with maker() as session:
        # Stored without a projection, as a provider's close for another
        # holder's needs is.
        _price(session, symbol, stored_day, "15")
        session.commit()
    result = price_service.run_fetch(today=today())
    assert result.accounts_failed == 0
    with maker() as session:
        assert past._manual(session, account)[stored_day] == Decimal("60.0000")


class TestValueOutOfRangeLogging:
    def test_logged_on_the_transition_not_on_every_new_set(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#422 item 4: decision 89 logs a value that does not fit an amount
        once. Each day's new set carried it again, so the daily projection
        logged it every day; now only the row where it starts is logged."""
        import structlog
        from structlog.testing import capture_logs

        account = _brokerage(db_session)
        symbol = _symbol()
        start = today() - timedelta(days=3)
        _price(db_session, symbol, start, "10000")
        with capture_logs() as logs:
            # The module logger caches its processors on first use
            # (cache_logger_on_first_use), so a logger an earlier test bound
            # under an earlier configuration (a live server's
            # configure_logging) would bypass capture_logs. A fresh logger
            # reads the patched configuration; production logging is unchanged.
            monkeypatch.setattr(projection, "log", structlog.get_logger(projection.__name__))
            service.record_position(
                db_session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=Decimal("10000000000000"),  # x 10000 does not fit NUMERIC(20,4)
                as_of=start,
                token=None,
            )
            for days in (2, 1):
                _price(db_session, symbol, today() - timedelta(days=days), "10001")
                projection.project_account(db_session, account, today=today())
        logged = [e for e in logs if e["event"] == "holdings.value_out_of_range"]
        assert len(logged) == 1
        assert logged[0]["first"] == start.isoformat()


def test_log_capture_survives_a_logger_cached_under_an_earlier_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setup the transition test relies on: a module logger cached by an
    earlier configuration misses capture_logs, a fresh one does not."""
    import structlog
    from structlog.testing import capture_logs

    from purser.logging import configure_logging

    configure_logging()
    projection.log.info("bind")  # caches the processors of this configuration
    configure_logging()
    with capture_logs() as logs:
        monkeypatch.setattr(projection, "log", structlog.get_logger(projection.__name__))
        projection.log.info("probe")
    assert [e["event"] for e in logs] == ["probe"]
