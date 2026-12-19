"""Lots on an account whose holdings come from the feed: the writes (#1324,
decisions 364 and 365; plan-1324 PR A1).

The feed stays the share count and value. A capture gives the feed's
symbol a position its lots attach to; it is reconciled with the feed's count
on its as-of day and never recounts; lots are checked against Purser's own
count only on the days Purser's events are the count. Synthetic data only."""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, event, given, note, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purser import db, ledger
from purser.core import lots as core_lots
from purser.holdings import awards, captures, held, lots, projection, service
from purser.ledger import LedgerError
from purser.models import (
    Account,
    Connection,
    HoldingsSnapshot,
    Lot,
    Position,
    PositionEvent,
    RawFetch,
)
from tests.conftest import now, today


def _symbol() -> str:
    return f"F{uuid.uuid4().hex[:8].upper()}"


def _account(session: Session, *, manual: bool = False) -> Account:
    account = ledger.create_account(
        session,
        name="Broker",
        type_="brokerage",
        path=f"assets.feedlots_{uuid.uuid4().hex[:10]}",
        actor_token_id=None,
    )
    connection = Connection(provider="simplefin")
    session.add(connection)
    session.flush()
    account.connection_id = connection.id
    account.external_id = f"SF-{uuid.uuid4().hex[:8]}"
    if manual:
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
    session.flush()
    return account


def _feed(session: Session, account: Account, on: date, rows: dict[str, str]) -> None:
    """One feed set: symbol as the bank sent it -> shares (worth 10 each)."""
    for symbol, quantity in rows.items():
        session.add(
            HoldingsSnapshot(
                account_id=account.id,
                as_of=on,
                symbol=symbol,
                quantity=Decimal(quantity),
                market_value=Decimal(quantity) * 10,
            )
        )
    session.flush()


def _first_fetch(session: Session, account: Account, on: date, rows: dict[str, str]) -> None:
    """The first fetch after a switch back to the feed: it ends the
    hand-tracked period as the importer does (decision 88), then its set."""
    raw = RawFetch(
        connection_id=account.connection_id,
        source="simplefin",
        content_hash=uuid.uuid4().hex,
        payload_enc=b"synthetic",
    )
    session.add(raw)
    session.flush()
    projection.end_manual_period(session, account, on, reported=set(rows), raw_fetch_id=raw.id)
    _feed(session, account, on, rows)


def _lot(
    acquired: date, quantity: str, *, ref: str | None = None, per_share: str = "8"
) -> captures.LotIn:
    return captures.LotIn(
        acquired_on=acquired,
        quantity=Decimal(quantity),
        external_ref=ref,
        ordinal=None if ref else 1,
        basis_per_share=Decimal(per_share),
    )


def _capture(
    session: Session,
    account: Account,
    symbol: str,
    rows: list[captures.LotIn],
    *,
    as_of: date,
    complete: bool = True,
    minutes: int = 0,
) -> captures.Preview:
    capture = captures.LotCaptureIn(
        account=str(account.id),
        as_of=as_of,
        captured_at=now() - timedelta(minutes=60 - minutes),
        completeness=captures.COMPLETE if complete else captures.PARTIAL,
        positions=(captures.SymbolIn(symbol=symbol, lots=tuple(rows)),),
    )
    planned = captures.preview(session, capture)
    if planned.conflicts:
        return planned
    captures.commit(session, capture, expect_hash=planned.plan_hash, token=None)
    return planned


def _codes(planned: captures.Preview) -> set[str]:
    return {c.code for s in planned.symbols for c in s.plan.conflicts}


def _position(session: Session, account: Account, symbol: str) -> Position:
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return position


def _events(session: Session, position: Position) -> list[PositionEvent]:
    return list(
        session.execute(
            select(PositionEvent)
            .where(PositionEvent.position_id == position.id)
            .order_by(PositionEvent.created_at, PositionEvent.id)
        ).scalars()
    )


def _live_lots(session: Session, position: Position) -> list[Lot]:
    return list(
        session.execute(
            select(Lot).where(Lot.position_id == position.id, Lot.voided_at.is_(None))
        ).scalars()
    )


D = timedelta(days=1)


class TestCaptures:
    def test_a_complete_capture_equal_to_the_feed_count_applies_and_never_recounts(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        planned = _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 400 * D, "60"), _lot(today() - 200 * D, "40")],
            as_of=today() - 5 * D,
        )
        assert _codes(planned) == set()
        [plan] = planned.symbols
        assert [c.kind for c in plan.plan.changes] == ["new_lot", "new_lot"]
        position = _position(db_session, account, symbol)
        assert len(_live_lots(db_session, position)) == 2
        assert _events(db_session, position) == []  # the feed is the count: no recount

    def test_a_reinvestment_is_room_for_the_next_lot(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 9 * D
        )
        _feed(db_session, account, today() - 3 * D, {symbol: "104.25"})
        added = _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 3 * D, "4.25", ref="DRIP-1")],
            as_of=today() - 2 * D,
            complete=False,
            minutes=5,
        )
        assert _codes(added) == set()
        assert len(_live_lots(db_session, _position(db_session, account, symbol))) == 2

    def test_lots_beyond_the_feed_count_are_the_existing_conflict(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        too_many = _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 400 * D, "60"), _lot(today() - 200 * D, "50")],
            as_of=today() - 5 * D,
        )
        assert _codes(too_many) == {"insufficient_unallocated"}
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 5 * D
        )
        extra = _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 100 * D, "1", ref="EXTRA")],
            as_of=today() - 4 * D,
            complete=False,
            minutes=5,
        )
        assert _codes(extra) == {"insufficient_unallocated"}

    def test_fewer_lots_than_the_feed_count_leave_shares_not_in_a_lot(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        planned = _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "70")], as_of=today() - 5 * D
        )
        assert _codes(planned) == set()  # never unexplained_decrease on the feed

    def test_a_feed_drop_never_refuses_a_later_write(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 400 * D, "60"), _lot(today() - 200 * D, "40")],
            as_of=today() - 9 * D,
        )
        _feed(db_session, account, today() - 3 * D, {symbol: "70"})  # a sale: no closed lots yet
        position = _position(db_session, account, symbol)
        first = sorted(_live_lots(db_session, position), key=lambda lot: lot.acquired_on)[0]
        lots.void_lot(db_session, lot_id=first.id, note="captured twice", token=None)
        assert len(_live_lots(db_session, position)) == 1
        assert _events(db_session, position) == []

    def test_rows_of_one_ticker_are_one_count(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "60", f" {symbol.lower()}": "40"})
        planned = _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 5 * D
        )
        assert _codes(planned) == set()
        position = _position(db_session, account, symbol)
        assert held.quantity_on(db_session, position, today() - 5 * D) == Decimal(100)

    def test_a_symbol_that_is_no_ticker_takes_no_lots(self, db_session: Session) -> None:
        account = _account(db_session)
        _feed(db_session, account, today() - 10 * D, {"TARGET 2045 TRUST": "100"})
        with pytest.raises(LedgerError, match="not a ticker"):
            _capture(
                db_session,
                account,
                "TARGET 2045 TRUST",
                [_lot(today() - 400 * D, "100")],
                as_of=today() - 5 * D,
            )

    def test_a_pre_feed_position_becomes_the_feed_holdings_position(
        self, db_session: Session
    ) -> None:
        account = _account(db_session, manual=True)
        symbol = _symbol()
        before = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("50"),
            as_of=today() - 30 * D,
            token=None,
        ).position
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        _first_fetch(db_session, account, today() - 20 * D, {symbol: "50"})
        planned = _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "50")], as_of=today() - 10 * D
        )
        assert _codes(planned) == set()
        positions = list(
            db_session.execute(select(Position).where(Position.account_id == account.id)).scalars()
        )
        assert [p.id for p in positions] == [before.id]
        assert len(_live_lots(db_session, before)) == 1

    def test_event_writes_stay_refused_on_the_feed(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 5 * D
        )
        position = _position(db_session, account, symbol)
        with pytest.raises(LedgerError, match="feed"):
            service.record_event(
                db_session,
                position_id=position.id,
                kind="buy",
                occurred_on=today() - D,
                quantity=Decimal("1"),
                token=None,
            )


class TestSwitches:
    def test_manual_to_feed_keeps_the_lots_and_their_writes(self, db_session: Session) -> None:
        account = _account(db_session, manual=True)
        symbol = _symbol()
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("100"),
            as_of=today() - 30 * D,
            token=None,
        )
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 25 * D
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        _first_fetch(db_session, account, today() - 10 * D, {symbol: "103"})
        added = _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 12 * D, "3", ref="DRIP-2")],
            as_of=today() - 5 * D,
            complete=False,
            minutes=5,
        )
        assert _codes(added) == set()
        assert len(_live_lots(db_session, _position(db_session, account, symbol))) == 2

    def test_back_to_manual_the_first_hand_tracked_day_is_checked(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 10 * D, {symbol: "100"})
        _capture(
            db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 8 * D
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
        first = today() - 9 * D  # the day after the last feed set
        with pytest.raises(service.LotRuleError) as refused:
            service.record_position(
                db_session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=Decimal("80"),
                as_of=first,
                token=None,
            )
        assert refused.value.code == "coverage"
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("100"),
            as_of=first,
            token=None,
        )


class TestSplitsAndVests:
    def test_a_split_on_the_feed_splits_the_lots_and_reverses(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 20 * D, {symbol: "100"})
        _capture(
            db_session,
            account,
            symbol,
            [_lot(today() - 400 * D, "60"), _lot(today() - 200 * D, "40")],
            as_of=today() - 15 * D,
        )
        _feed(db_session, account, today() - 8 * D, {symbol: "200"})
        position = _position(db_session, account, symbol)
        with pytest.raises(LedgerError, match="cash in lieu"):
            service.record_split(
                db_session,
                position_id=position.id,
                occurred_on=today() - 8 * D,
                numerator=2,
                denominator=1,
                cash_in_lieu=Decimal("5.00"),
                token=None,
            )
        split = service.record_split(
            db_session,
            position_id=position.id,
            occurred_on=today() - 8 * D,
            numerator=2,
            denominator=1,
            token=None,
        )
        _facts, book = service._facts_and_book(db_session, position)
        assert sorted(book.remaining(lot) for lot in book.lots) == [Decimal(80), Decimal(120)]
        after = _capture(
            db_session,
            account,
            symbol,
            # Each lot keeps its basis: its basis per share halves.
            [
                _lot(today() - 400 * D, "120", per_share="4"),
                _lot(today() - 200 * D, "80", per_share="4"),
            ],
            as_of=today() - 5 * D,
            minutes=5,
        )
        assert _codes(after) == set()
        service.reverse_event(db_session, event_id=split.split.id, token=None)

    def test_a_vest_on_the_feed_links_its_captured_lot(self, db_session: Session) -> None:
        account = _account(db_session)
        symbol = _symbol()
        vest_day = today() - 30 * D
        capture = awards.AwardCaptureIn(
            account=str(account.id),
            as_of=today() - 2 * D,
            captured_at=now() - timedelta(minutes=30),
            completeness=captures.COMPLETE,
            awards=(
                awards.AwardIn(
                    grant_ref=f"G-{uuid.uuid4().hex[:6]}",
                    symbol=symbol,
                    granted_on=today() - 400 * D,
                    granted_quantity=Decimal(40),
                    schedule=(awards.VestIn(vest_date=vest_day, quantity=Decimal(10)),),
                ),
            ),
        )
        preview = awards.preview_awards(db_session, capture)
        awards.commit_awards(db_session, capture, expect_hash=preview.plan_hash, token=None)
        _feed(db_session, account, vest_day, {symbol: "6"})
        with pytest.raises(LedgerError, match="feed"):
            awards.record_vest(
                db_session,
                award=capture.awards[0].grant_ref,
                account=str(account.id),
                vest_date=vest_day,
                gross_quantity=Decimal(10),
                withheld_quantity=Decimal(4),
                fmv=Decimal(8),
                token=None,
            )
        _capture(
            db_session, account, symbol, [_lot(vest_day, "6", ref="VEST-1")], as_of=today() - 3 * D
        )
        outcome = awards.record_vest(
            db_session,
            award=capture.awards[0].grant_ref,
            account=str(account.id),
            vest_date=vest_day,
            gross_quantity=Decimal(10),
            withheld_quantity=Decimal(4),
            fmv=Decimal(8),
            lot="VEST-1",
            token=None,
        )
        assert outcome.linked and outcome.event_id is None


class TestReadsUnchanged:
    def test_lot_writes_move_no_value_flow_mix_or_net_worth(self, db_session: Session) -> None:
        """A1's writes change no figure Performance, Allocation or net worth
        reads: a capture on a feed day, one dated in a manual past, a split
        on the feed."""
        from purser import networth
        from purser.investments import allocation, series
        from purser.models import SecurityPrice

        account = _account(db_session, manual=True)
        past, fed = _symbol(), _symbol()
        start = today() - 70 * D
        db_session.add(
            SecurityPrice(symbol=past, price_date=start - D, source="manual", close=Decimal(10))
        )
        db_session.flush()
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=past,
            quantity=Decimal(50),
            as_of=today() - 60 * D,
            token=None,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        _first_fetch(db_session, account, today() - 30 * D, {past: "50", fed: "40"})
        _feed(db_session, account, today() - 20 * D, {past: "50", fed: "80"})  # fed split 2:1
        _feed(db_session, account, today() - 2 * D, {past: "50", fed: "80"})

        def figures() -> tuple[str, str, str]:
            db_session.flush()
            days = [start + n * D for n in range(71)]
            worth = networth.net_worth_on(db_session, days)
            scope = series.scope_series(db_session, [account], start, today())
            return (
                repr((scope.accounts, scope.series.days, scope.first_value_day)),
                repr([worth[d]["net_worth"] for d in days]),
                repr(allocation.mix(db_session, account_id=account.id)),
            )

        before = figures()
        # A capture on a feed day.
        assert (
            _codes(
                _capture(
                    db_session,
                    account,
                    fed,
                    [_lot(today() - 400 * D, "40")],
                    as_of=today() - 25 * D,
                )
            )
            == set()
        )
        assert figures() == before
        # A capture dated in the manual past.
        assert (
            _codes(
                _capture(
                    db_session,
                    account,
                    past,
                    [_lot(today() - 300 * D, "50")],
                    as_of=today() - 45 * D,
                    minutes=5,
                )
            )
            == set()
        )
        assert figures() == before
        # A split on the feed.
        service.record_split(
            db_session,
            position_id=_position(db_session, account, fed).id,
            occurred_on=today() - 20 * D,
            numerator=2,
            denominator=1,
            token=None,
        )
        assert figures() == before


class TestRefusals:
    def test_a_closed_feed_account_says_the_feed_is_its_count(self, db_session: Session) -> None:
        account = _account(db_session)
        account.closed_at = now()
        db_session.flush()
        with pytest.raises(LedgerError, match="from the feed"):
            service.require_manual(account)

    def test_a_split_with_cash_in_lieu_is_not_reversed_on_the_feed(
        self, db_session: Session
    ) -> None:
        account = _account(db_session, manual=True)
        symbol = _symbol()
        position = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("3"),
            as_of=today() - 40 * D,
            token=None,
        ).position
        split = service.record_split(
            db_session,
            position_id=position.id,
            occurred_on=today() - 35 * D,
            numerator=3,
            denominator=2,
            cash_in_lieu=Decimal("5.00"),
            token=None,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        with pytest.raises(LedgerError, match="from the feed"):
            service.reverse_event(db_session, event_id=split.split.id, token=None)


# ---------------------------------------------------------------------------
# Random histories never break the lot invariants
# ---------------------------------------------------------------------------

_SETTINGS = settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

Step = tuple[str, int, tuple[str, ...], bool]


@st.composite
def histories(draw: st.DrawFn) -> tuple[bool, list[Step]]:
    """Whether the account starts hand-tracked (a count, lots maybe, then the
    feed's first fetch on day 5), and steps from day 6 on:
    ("feed", day, (count,)), ("capture", day, lot quantities, complete),
    ("split", day), ("void", _, (index,)), ("manual", day) (a switch back to
    hand-tracked holdings) and ("count", day, (count,)) once hand-tracked."""
    manual_past = draw(st.booleans())
    steps: list[Step] = []
    for _ in range(draw(st.integers(2, 8))):
        day = draw(st.integers(6, 40))
        kind = draw(
            st.sampled_from(["feed", "feed", "capture", "capture", "split", "void", "manual"])
        )
        if kind == "feed":
            steps.append(
                (kind, day, (draw(st.sampled_from(["60", "100", "104.5", "150"])),), False)
            )
        elif kind == "capture":
            rows = draw(st.lists(st.sampled_from(["10", "25", "40", "60"]), min_size=1, max_size=3))
            steps.append((kind, day, tuple(rows), draw(st.booleans())))
        elif kind == "void":
            steps.append((kind, day, (str(draw(st.integers(0, 3))),), False))
        else:
            steps.append((kind, day, (), False))
        if kind == "manual" and draw(st.booleans()):
            steps.append(("count", day + 1, (draw(st.sampled_from(["0", "100", "200"])),), False))
    return manual_past, steps


def _invariants(session: Session, account: Account, symbol: str) -> None:
    """Coverage on the days the events are the count (each period's first
    day too), and the other lot rules on every day."""
    position = service.open_position(session, account.id, symbol)
    if position is None:
        return
    facts, book = service._facts_and_book(session, position)
    own = held.own_days(session, account)
    core_lots.check(facts, book, own, own.firsts if own is not None else ())
    assert all(book.remaining(lot) >= 0 for lot in book.lots)


@_SETTINGS
@given(histories())
def test_random_histories_keep_the_lot_invariants(
    migrated_engine: Engine, history: tuple[bool, list[Step]]
) -> None:
    manual_past, steps = history
    note(repr(history))
    start = today() - 45 * D
    with db.get_sessionmaker()() as session:
        account = _account(session, manual=manual_past)
        symbol = _symbol()
        if manual_past:
            service.record_position(
                session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=Decimal(100),
                as_of=start,
                token=None,
            )
            if steps and steps[0][0] == "capture":
                _capture(session, account, symbol, [_lot(start - 300 * D, "60")], as_of=start + D)
            ledger.update_account(
                session, account_id=account.id, holdings_source="feed", actor_token_id=None
            )
            _first_fetch(session, account, start + 5 * D, {symbol: "100"})
        else:
            _feed(session, account, start, {symbol: "100"})
        fed = {start + 5 * D, start}
        pending = False  # switched to manual, no count recorded yet
        for n, (kind, offset, values, complete) in enumerate(steps):
            day = start + offset * D
            position = service.open_position(session, account.id, symbol)
            before = len(_events(session, position)) if position is not None else 0
            on_feed = account.holdings_source == "feed"
            wrote = False
            savepoint = session.begin_nested()
            try:
                if kind == "feed" and on_feed:
                    if day in fed:
                        savepoint.rollback()
                        continue
                    fed.add(day)
                    _feed(session, account, day, {symbol: values[0]})
                    wrote = True
                elif kind == "capture":
                    rows = [
                        captures.LotIn(
                            acquired_on=start - (i + 1) * 30 * D,
                            quantity=Decimal(q),
                            external_ref=f"L{n}-{i}",
                            basis_per_share=Decimal("8"),
                        )
                        for i, q in enumerate(values)
                    ]
                    capture = captures.LotCaptureIn(
                        account=str(account.id),
                        as_of=day,
                        captured_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=n),
                        completeness=captures.COMPLETE if complete else captures.PARTIAL,
                        positions=(captures.SymbolIn(symbol=symbol, lots=tuple(rows)),),
                    )
                    planned = captures.preview(session, capture)
                    if not planned.conflicts:
                        captures.commit(session, capture, expect_hash=planned.plan_hash, token=None)
                        wrote = True
                        event("capture applied")
                        if on_feed:
                            position = _position(session, account, symbol)
                            _f, book = service._facts_and_book(session, position)
                            assert book.covered(day) <= held.quantity_on(session, position, day)
                elif kind == "split" and position is not None:
                    service.record_split(
                        session,
                        position_id=position.id,
                        occurred_on=day,
                        numerator=2,
                        denominator=1,
                        token=None,
                    )
                    wrote = True
                    event("split")
                elif kind == "void" and position is not None:
                    adopted = sorted(
                        (lot for lot in _live_lots(session, position) if lot.capture_id),
                        key=lambda lot: (lot.acquired_on, str(lot.id)),
                    )
                    if adopted:
                        lot = adopted[int(values[0]) % len(adopted)]
                        lots.void_lot(session, lot_id=lot.id, note=None, token=None)
                        wrote = True
                        event("void")
                elif kind == "manual" and on_feed:
                    ledger.update_account(
                        session,
                        account_id=account.id,
                        holdings_source="manual",
                        actor_token_id=None,
                    )
                    wrote = True
                    event("back to manual")
                elif kind == "count" and not on_feed:
                    service.record_position(
                        session,
                        account_ref=str(account.id),
                        symbol=symbol,
                        quantity=Decimal(values[0]),
                        as_of=day,
                        token=None,
                    )
                    wrote = True
                savepoint.commit()
            except LedgerError:
                savepoint.rollback()  # refused: nothing written
                wrote = False
                event(f"{kind} refused")
            session.refresh(account)
            # The switch to hand-tracked holdings writes nothing (decision
            # 88): until a count is recorded, its first day may show lots
            # beyond the events, and every lot write is refused there. Any
            # write that succeeds leaves the invariants holding.
            if kind == "manual" and wrote:
                pending = True
            elif wrote:
                pending = False
            if not pending:
                _invariants(session, account, symbol)
            position = service.open_position(session, account.id, symbol)
            if on_feed and position is not None:
                added = _events(session, position)[before:]
                assert all(e.kind == "split" for e in added), [e.kind for e in added]
        session.rollback()


def test_back_on_manual_a_capture_ignores_the_feed_days(db_session: Session) -> None:
    """A hand-tracked account that was on the feed: a capture compares its
    lots with the events only on the hand-tracked days."""
    account = _account(db_session)
    symbol = _symbol()
    _feed(db_session, account, today() - 30 * D, {symbol: "100"})
    _feed(db_session, account, today() - 10 * D, {symbol: "100"})
    _capture(db_session, account, symbol, [_lot(today() - 400 * D, "100")], as_of=today() - 25 * D)
    ledger.update_account(
        db_session, account_id=account.id, holdings_source="manual", actor_token_id=None
    )
    service.record_position(
        db_session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=Decimal(120),
        as_of=today() - 9 * D,  # the first hand-tracked day
        token=None,
    )
    more = _capture(
        db_session,
        account,
        symbol,
        [_lot(today() - 26 * D, "20", ref="LATER")],
        as_of=today() - 5 * D,
        complete=False,
        minutes=5,
    )
    assert _codes(more) == set()
