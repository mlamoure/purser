"""Closed lots: a sale recorded from the broker's closed-lot report (#1324,
decisions 328 and 366; plan-1324 PR B).

A capture may carry closed lots. Each becomes a disposition owned by the
capture: it draws on the lot Purser held at the sale, or stands as a closed
lot of its own. It moves no share count and no cash. Synthetic data only."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import HealthCheck, given, note, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purser import db
from purser.holdings import captures, lots, service
from purser.ledger import LedgerError
from purser.models import HoldingsCapture, Lot, LotDisposition
from tests.conftest import now, today
from tests.test_lots_feed import D, _account, _feed, _lot, _symbol

_minutes = iter(range(1, 10_000))


def _closed(
    acquired: date,
    sold: date,
    quantity: str,
    proceeds: str | None = "450",
    *,
    cost: str | None = None,
    **extra: object,
) -> captures.ClosedIn:
    return captures.ClosedIn(
        acquired_on=acquired,
        sold_on=sold,
        quantity=Decimal(quantity),
        proceeds=Decimal(proceeds) if proceeds is not None else None,
        cost_basis=Decimal(cost) if cost is not None else None,
        **extra,  # type: ignore[arg-type]
    )


def _send(
    session: Session,
    account,  # type: ignore[no-untyped-def]
    symbol: str,
    *,
    as_of: date,
    open_rows: list[captures.LotIn] = (),  # type: ignore[assignment]
    closed: list[captures.ClosedIn] = (),  # type: ignore[assignment]
    complete: bool = False,
    captured_at: datetime | None = None,
) -> captures.Preview:
    capture = captures.LotCaptureIn(
        account=str(account.id),
        as_of=as_of,
        captured_at=captured_at or now() - timedelta(minutes=600 - next(_minutes)),
        completeness=captures.COMPLETE if complete else captures.PARTIAL,
        positions=(captures.SymbolIn(symbol=symbol, lots=tuple(open_rows), closed=tuple(closed)),),
    )
    planned = captures.preview(session, capture)
    if not planned.conflicts:
        captures.commit(session, capture, expect_hash=planned.plan_hash, token=None)
    return planned


def _codes(planned: captures.Preview) -> set[str]:
    return {c.code for s in planned.symbols for c in s.plan.conflicts}


def _rows(session: Session, symbol_position) -> list[LotDisposition]:  # type: ignore[no-untyped-def]
    return list(
        session.execute(
            select(LotDisposition)
            .where(LotDisposition.position_id == symbol_position.id)
            .order_by(LotDisposition.disposed_on, LotDisposition.created_at)
        ).scalars()
    )


def _setup(session: Session):  # type: ignore[no-untyped-def]
    """A feed account holding 100 shares in two captured lots: A (60,
    acquired 400 days ago) and B (40, 200 days ago), 8 a share."""
    account = _account(session)
    symbol = _symbol()
    _feed(session, account, today() - 40 * D, {symbol: "100"})
    _send(
        session,
        account,
        symbol,
        as_of=today() - 30 * D,
        open_rows=[_lot(today() - 400 * D, "60", ref="A"), _lot(today() - 200 * D, "40", ref="B")],
        complete=True,
    )
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return account, symbol, position


def _lot_by_ref(session: Session, position, ref: str) -> Lot:  # type: ignore[no-untyped-def]
    for lot in session.execute(select(Lot).where(Lot.position_id == position.id)).scalars():
        if lot.external_ref == ref:
            return lot
    raise AssertionError(ref)


class TestRecording:
    def test_a_closed_lot_draws_on_the_lot_held_at_the_sale(self, db_session: Session) -> None:
        account, symbol, position = _setup(db_session)
        _feed(db_session, account, today() - 10 * D, {symbol: "70"})
        planned = _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[_closed(today() - 400 * D, today() - 12 * D, "30", "450", external_ref="A")],
        )
        assert _codes(planned) == set()
        [row] = _rows(db_session, position)
        a = _lot_by_ref(db_session, position, "A")
        assert row.lot_id == a.id and row.capture_id is not None and row.event_id is None
        assert row.cost_basis == Decimal(240) and row.proceeds == Decimal(450)
        assert row.realized_gain == Decimal(210) and row.term == "long"
        summary = lots.summary(db_session, position)
        assert summary.over_count == 0 and summary.unallocated == 0
        assert service._facts_and_book(db_session, position)[1].remaining(
            next(f for f in service._facts_and_book(db_session, position)[1].lots if f.id == a.id)
        ) == Decimal(30)
        gains = lots.realized_gains(
            db_session, account_ref=str(account.id), year=(today() - 12 * D).year, symbol=symbol
        )
        assert gains.sales == 1 and gains.by_term["long"].realized_gain == Decimal(210)

    def test_a_lot_sold_before_purser_held_it_is_a_closed_lot_of_its_own(
        self, db_session: Session
    ) -> None:
        account, symbol, position = _setup(db_session)
        # 40 of lot A's first 100 shares, sold before the capture adopted 60.
        planned = _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[_closed(today() - 400 * D, today() - 35 * D, "40", "600", cost="320")],
        )
        assert _codes(planned) == set()
        [row] = _rows(db_session, position)
        assert row.lot_id is None and row.acquired_on == today() - 400 * D
        assert row.cost_basis == Decimal(320) and row.realized_gain == Decimal(280)
        assert row.term == "short"  # sold on its anniversary: long only after it

    def test_shares_that_left_with_no_sale_have_no_proceeds(self, db_session: Session) -> None:
        account, symbol, position = _setup(db_session)
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[_closed(today() - 200 * D, today() - 12 * D, "40", None, external_ref="B")],
        )
        [row] = _rows(db_session, position)
        assert row.proceeds is None and row.realized_gain is None
        gains = lots.realized_gains(
            db_session, account_ref=str(account.id), year=(today() - 12 * D).year, symbol=symbol
        )
        assert gains.by_term["short"].unknown_proceeds_quantity == Decimal(40)

    def test_identical_sales_need_their_occurrence(self, db_session: Session) -> None:
        account, symbol, position = _setup(db_session)
        same = _closed(today() - 600 * D, today() - 50 * D, "5", "100", cost="50")
        with pytest.raises(LedgerError, match="occurrence"):
            _send(db_session, account, symbol, as_of=today() - 5 * D, closed=[same, same])
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[
                _closed(today() - 600 * D, today() - 50 * D, "5", "100", cost="50", occurrence=1),
                _closed(today() - 600 * D, today() - 50 * D, "5", "100", cost="50", occurrence=2),
            ],
        )
        assert len(_rows(db_session, position)) == 2

    def test_the_broker_term_and_wash_sale_figure_are_kept(self, db_session: Session) -> None:
        account, symbol, position = _setup(db_session)
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[
                _closed(
                    today() - 100 * D,
                    today() - 50 * D,
                    "5",
                    "30",
                    cost="50",
                    term="long",
                    wash_sale_adjustment=Decimal("12.50"),
                )
            ],
        )
        [row] = _rows(db_session, position)
        assert row.term == "long" and row.wash_sale_adjustment == Decimal("12.50")
        assert row.realized_gain == Decimal(-20)  # the adjustment is shown, never applied


class TestIdentity:
    def test_a_retry_and_a_repeat_record_nothing_twice(self, db_session: Session) -> None:
        account, symbol, position = _setup(db_session)
        rows = [_closed(today() - 600 * D, today() - 50 * D, "5", "100", cost="50")]
        at = now() - timedelta(minutes=3)
        _send(db_session, account, symbol, as_of=today() - 5 * D, closed=rows, captured_at=at)
        _send(db_session, account, symbol, as_of=today() - 5 * D, closed=rows, captured_at=at)
        later = _send(db_session, account, symbol, as_of=today() - 2 * D, closed=rows)
        assert _codes(later) == set()
        assert len(_rows(db_session, position)) == 1

    def test_a_restated_sale_is_a_conflict(self, db_session: Session) -> None:
        account, symbol, _position = _setup(db_session)
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[_closed(today() - 600 * D, today() - 50 * D, "5", "100", cost="50")],
        )
        restated = _send(
            db_session,
            account,
            symbol,
            as_of=today() - 2 * D,
            closed=[_closed(today() - 600 * D, today() - 50 * D, "5", "101", cost="50")],
        )
        assert _codes(restated) == {"closed_differs"}

    def test_more_than_the_lot_held_and_another_basis_are_conflicts(
        self, db_session: Session
    ) -> None:
        account, symbol, _position = _setup(db_session)
        over = _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[_closed(today() - 200 * D, today() - 12 * D, "50", external_ref="B")],
        )
        assert _codes(over) == {"closed_exceeds_lot"}
        other = _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[
                _closed(today() - 200 * D, today() - 12 * D, "10", cost="300", external_ref="B")
            ],
        )
        assert _codes(other) == {"basis_differs"}


class TestMatching:
    def test_a_row_with_two_lots_of_its_day_and_plan_is_ambiguous(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 40 * D, {symbol: "100"})
        day = today() - 300 * D
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 30 * D,
            open_rows=[
                captures.LotIn(acquired_on=day, quantity=Decimal(60), ordinal=1),
                captures.LotIn(acquired_on=day, quantity=Decimal(40), ordinal=2),
            ],
            complete=True,
        )
        planned = _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[_closed(day, today() - 10 * D, "10", "150")],
        )
        assert _codes(planned) == {"ambiguous_identity"}

    def test_a_drawn_lot_with_no_cost_takes_the_brokers_and_the_lots_term(
        self, db_session: Session
    ) -> None:
        account = _account(db_session)
        symbol = _symbol()
        _feed(db_session, account, today() - 40 * D, {symbol: "100"})
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 30 * D,
            open_rows=[
                captures.LotIn(
                    acquired_on=today() - 400 * D, quantity=Decimal(100), external_ref="NOCOST"
                )
            ],
            complete=True,
        )
        position = service.open_position(db_session, account.id, symbol)
        # The report dates the shares later than the lot: the lot's day sets the term.
        _send(
            db_session,
            account,
            symbol,
            as_of=today() - 5 * D,
            closed=[
                _closed(
                    today() - 100 * D,
                    today() - 10 * D,
                    "10",
                    "150",
                    cost="80",
                    external_ref="NOCOST",
                )
            ],
        )
        [row] = _rows(db_session, position)
        assert row.lot_id is not None and row.cost_basis == Decimal(80)
        assert row.realized_gain == Decimal(70) and row.term == "long"


class TestVoid:
    def test_a_void_gives_the_lot_its_shares_back_and_a_new_capture_restores_it(
        self, db_session: Session
    ) -> None:
        account, symbol, position = _setup(db_session)
        sale = _closed(today() - 400 * D, today() - 12 * D, "30", "450", external_ref="A")
        _send(db_session, account, symbol, as_of=today() - 5 * D, closed=[sale])
        [row] = _rows(db_session, position)
        lots.void_closed(db_session, disposition_id=row.id, note="wrong row", token=None)
        assert lots.summary(db_session, position).lots_quantity == Decimal(100)
        with pytest.raises(LedgerError, match="voided"):
            lots.void_closed(db_session, disposition_id=row.id, note=None, token=None)
        _send(db_session, account, symbol, as_of=today() - 4 * D, closed=[sale])
        live = [r for r in _rows(db_session, position) if r.voided_at is None]
        assert len(live) == 1 and live[0].id != row.id

    def test_a_voided_row_is_never_read_live_through_another_of_its_lot(
        self, db_session: Session
    ) -> None:
        account, symbol, position = _setup(db_session)
        march = _closed(today() - 400 * D, today() - 25 * D, "10", "150", external_ref="A")
        may = _closed(today() - 400 * D, today() - 12 * D, "10", "160", external_ref="A")
        _send(db_session, account, symbol, as_of=today() - 5 * D, closed=[march, may])
        rows = _rows(db_session, position)
        lots.void_closed(db_session, disposition_id=rows[1].id, note=None, token=None)
        detail = lots.lot_detail(db_session, rows[0].lot_id)  # type: ignore[arg-type]
        assert [live for _row, live in detail.dispositions] == [True, False]
        a = _lot_by_ref(db_session, position, "A")
        with pytest.raises(service.LotRuleError):
            lots.void_lot(db_session, lot_id=a.id, note=None, token=None)


class TestWhere:
    def test_an_account_entered_in_purser_takes_sales_as_events_only(
        self, db_session: Session
    ) -> None:
        account = _account(db_session, manual=True)
        symbol = _symbol()
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal(50),
            as_of=today() - 60 * D,
            token=None,
        )
        row = _closed(today() - 600 * D, today() - 50 * D, "5", "100", cost="50")
        with pytest.raises(LedgerError, match="event"):
            _send(db_session, account, symbol, as_of=today() - 5 * D, closed=[row])

    def test_a_feed_account_before_its_first_fetch_keeps_its_event_sales(
        self, db_session: Session
    ) -> None:
        """Switched to the feed with no fetch yet: its sales are still events."""
        from purser import ledger

        account = _account(db_session, manual=True)
        symbol = _symbol()
        position = service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal(50),
            as_of=today() - 60 * D,
            token=None,
        ).position
        service.record_event(
            db_session,
            position_id=position.id,
            kind="sell",
            occurred_on=today() - 20 * D,
            quantity=Decimal(5),
            price=Decimal(20),
            proceeds_to="none",
            token=None,
        )
        ledger.update_account(
            db_session, account_id=account.id, holdings_source="feed", actor_token_id=None
        )
        row = _closed(today() - 600 * D, today() - 20 * D, "5", "100", cost="50")
        with pytest.raises(LedgerError, match="event"):
            _send(db_session, account, symbol, as_of=today() - 5 * D, closed=[row])

    def test_a_past_period_of_counts_only_takes_closed_rows(self, db_session: Session) -> None:
        """A feed account whose past is an imported history (counts only):
        the closed-lot report is its record of a sale there."""
        from purser.holdings import projection
        from purser.models import Position, PositionEvent

        account = _account(db_session)
        symbol = _symbol()
        position = Position(account_id=account.id, symbol=symbol, opened_on=today() - 90 * D)
        db_session.add(position)
        db_session.flush()
        db_session.add(
            PositionEvent(
                position_id=position.id,
                occurred_on=today() - 90 * D,
                kind="set_quantity",
                quantity=Decimal(50),
                origin="import",
            )
        )
        db_session.flush()
        projection.project_account(db_session, account, before_feed=True, today=today())
        _feed(db_session, account, today() - 30 * D, {symbol: "45"})
        row = _closed(today() - 600 * D, today() - 50 * D, "5", "100", cost="50")
        planned = _send(db_session, account, symbol, as_of=today() - 5 * D, closed=[row])
        assert _codes(planned) == set()

    def test_closed_rows_are_never_stale_and_leave_freshness_alone(
        self, db_session: Session
    ) -> None:
        account, symbol, position = _setup(db_session)
        fresh = lots.freshness(db_session, account.id, symbol)
        older = _send(
            db_session,
            account,
            symbol,
            as_of=today() - 300 * D,  # older than the lot capture
            closed=[_closed(today() - 600 * D, today() - 350 * D, "5", "100", cost="50")],
        )
        assert _codes(older) == set()
        assert len(_rows(db_session, position)) == 1
        assert lots.freshness(db_session, account.id, symbol) == fresh
        newest = db_session.execute(
            select(HoldingsCapture)
            .where(HoldingsCapture.account_id == account.id)
            .order_by(HoldingsCapture.created_at.desc())
            .limit(1)
        ).scalar_one()
        assert newest.symbols == []


def test_performance_is_unchanged_by_closed_lots(db_session: Session) -> None:
    from purser.investments import series

    account, symbol, _position = _setup(db_session)
    _feed(db_session, account, today() - 10 * D, {symbol: "70"})
    start = today() - 45 * D

    def figures() -> str:
        db_session.flush()
        scope = series.scope_series(db_session, [account], start, today())
        return repr((scope.accounts, scope.series.days))

    before = figures()
    _send(
        db_session,
        account,
        symbol,
        as_of=today() - 5 * D,
        closed=[_closed(today() - 400 * D, today() - 12 * D, "30", "450", external_ref="A")],
    )
    assert figures() == before


_SETTINGS = settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@_SETTINGS
@given(
    st.lists(
        st.tuples(st.sampled_from(["A", "B", None]), st.integers(1, 25), st.integers(1, 29)),
        min_size=1,
        max_size=5,
    )
)
def test_closed_lots_conserve_basis_and_repeat_as_nothing(
    migrated_engine: Engine, sales: list[tuple[str | None, int, int]]
) -> None:
    """Each lot's dispositions plus its remaining basis are its basis, and
    the same report captured again records nothing more."""
    note(repr(sales))
    with db.get_sessionmaker()() as session:
        account, symbol, position = _setup(session)
        rows = [
            _closed(
                today() - (400 if ref == "A" else 200 if ref == "B" else 700) * D,
                today() - (30 - day) * D,
                str(quantity),
                "500",
                cost=None if ref else "100",
                external_ref=ref,
                occurrence=n + 1,
            )
            for n, (ref, quantity, day) in enumerate(sales)
        ]
        first = _send(session, account, symbol, as_of=today() - D, closed=rows)
        if first.conflicts:
            session.rollback()
            return
        count = len(_rows(session, position))
        again = _send(
            session,
            account,
            symbol,
            as_of=today() - D,
            closed=rows,
            captured_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        assert _codes(again) == set() and len(_rows(session, position)) == count
        _facts, book = service._facts_and_book(session, position)
        for fact in book.lots:
            drawn = sum(
                (d.cost_basis or Decimal(0) for d in book.disposals if d.lot_id == fact.id),
                Decimal(0),
            )
            assert drawn + (book.remaining_basis(fact) or Decimal(0)) == fact.cost_basis
        session.rollback()


def test_closed_lots_over_rest(admin_client) -> None:  # type: ignore[no-untyped-def]
    """A capture's `closed` rows, the lots page's closed lots, and the void."""
    with db.get_sessionmaker()() as session:
        account, symbol, position = _setup(session)
        session.commit()
        account_id, position_id = str(account.id), str(position.id)
    body = {
        "as_of": (today() - 5 * D).isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "partial",
        "positions": [
            {
                "symbol": symbol,
                "closed": [
                    {
                        "acquired_on": (today() - 700 * D).isoformat(),
                        "sold_on": (today() - 50 * D).isoformat(),
                        "quantity": "5",
                        "proceeds": "100",
                        "cost_basis": "50",
                        "wash_sale_adjustment": "1.25",
                    }
                ],
            }
        ],
    }
    preview = admin_client.post(f"/accounts/{account_id}/lot-captures", json=body)
    assert preview.status_code == 200, preview.text
    done = admin_client.post(
        f"/accounts/{account_id}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": preview.json()["plan_hash"]},
    )
    assert done.status_code == 200 and done.json()["applied"], done.text
    page = admin_client.get(f"/positions/{position_id}/lots", params={"show_closed": True}).json()
    [closed] = page["closed"]
    assert closed["origin"] == "capture" and closed["wash_sale_adjustment"] == "1.2500"
    assert closed["acquired_on"] == (today() - 700 * D).isoformat()
    voided = admin_client.post(f"/lot-dispositions/{closed['id']}/void", json={"note": "test"})
    assert voided.status_code == 200 and voided.json()["voided"], voided.text
    again = admin_client.post(f"/lot-dispositions/{closed['id']}/void")
    assert again.status_code == 422
