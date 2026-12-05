"""Lots of one day (#911, decision 191), against a real Postgres: a vest or a
buy that does not link opens its own lot, whatever lots that day already
holds. An award vest and the plan purchase of the same day, and three awards
vesting on one day, record without any flag. A vest a statement snapshot
already lists is linked; recorded unlinked it counts again where no count
absorbs it, and reversing its event undoes that. (The buy's cases are in
``test_lots_buy_link``.) Synthetic fixtures only: made-up symbols, plans,
references, prices and dates.
"""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser.holdings import awards, service
from purser.models import Account, AwardVest, Lot
from tests.conftest import now, today
from tests.test_lots_service import _apply, _broker, _capture, _lot, _state, _symbol


def _grant(session: Session, account: Account, symbol: str, vests_on: date, *refs: str) -> None:
    """One award per reference, each vesting 10 units on ``vests_on``."""
    capture = awards.AwardCaptureIn(
        account=str(account.id),
        as_of=today(),
        captured_at=now(),
        completeness="complete",
        awards=tuple(
            awards.AwardIn(
                grant_ref=ref,
                symbol=symbol,
                granted_on=vests_on - timedelta(days=400),
                granted_quantity=Decimal("40"),
                plan="Matching award",
                schedule=(
                    awards.VestIn(vests_on, Decimal("10")),
                    awards.VestIn(today() + timedelta(days=90), Decimal("30")),
                ),
            )
            for ref in refs
        ),
    )
    preview = awards.preview_awards(session, capture)
    awards.commit_awards(session, capture, expect_hash=preview.plan_hash, token=None)


def _vest(
    session: Session, account: Account, ref: str, day: date, **kw: object
) -> awards.VestOutcome:
    return awards.record_vest(
        session,
        award=ref,
        account=str(account.id),
        vest_date=day,
        gross_quantity=Decimal("10"),
        withheld_quantity=Decimal("4"),
        fmv=Decimal("40"),
        token=None,
        **kw,  # type: ignore[arg-type]
    )


def _lots_on(session: Session, account: Account, symbol: str, day: date) -> list[Lot]:
    position = service.open_position(session, account.id, symbol)
    assert position is not None
    return list(
        session.execute(
            select(Lot)
            .where(
                Lot.position_id == position.id,
                Lot.acquired_on == day,
                Lot.voided_at.is_(None),
            )
            .order_by(Lot.ordinal, Lot.id)
        ).scalars()
    )


def test_an_award_vest_and_the_plan_purchase_of_one_day(db_session: Session) -> None:
    account = _broker(db_session)
    symbol = _symbol()
    day = today() - timedelta(days=30)
    _grant(db_session, account, symbol, day, "SYN-AWARD-1")
    vested = _vest(db_session, account, "SYN-AWARD-1", day)
    bought = service.record_buy(
        db_session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=Decimal("5"),
        price=Decimal("34"),
        trade_date=day,
        lot=service.LotSpec(acquisition="plan_purchase", plan="Monthly purchase"),
        token=None,
    )
    assert bought.lot_opened and bought.quantity_after == Decimal("11")
    lots = _lots_on(db_session, account, symbol, day)
    assert sorted((x.acquisition, x.quantity, x.cost_basis) for x in lots) == [
        ("plan_purchase", Decimal("5.000000"), Decimal("170.0000")),
        ("rsu_vest", Decimal("6.000000"), Decimal("240.0000")),
    ]
    assert vested.lot_id in {x.id for x in lots}
    state = _state(db_session, account, symbol)
    assert state.quantity == Decimal("11") and state.cost_basis == Decimal("410.0000")


def test_three_awards_vesting_on_one_day(db_session: Session) -> None:
    account = _broker(db_session)
    symbol = _symbol()
    day = today() - timedelta(days=30)
    refs = ("SYN-AWARD-1", "SYN-AWARD-2", "SYN-AWARD-3")
    _grant(db_session, account, symbol, day, *refs)
    outcomes = [_vest(db_session, account, ref, day) for ref in refs]
    lots = _lots_on(db_session, account, symbol, day)
    assert sorted(x.id for x in lots) == sorted(o.lot_id for o in outcomes)  # type: ignore[type-var]
    assert all(x.quantity == 6 and x.cost_basis == Decimal("240.0000") for x in lots)
    state = _state(db_session, account, symbol)
    assert state.quantity == Decimal("18") and state.cost_basis == Decimal("720.0000")
    # Each vest is still its own: the same one again is a no-op.
    again = _vest(db_session, account, "SYN-AWARD-2", day)
    assert again.already_recorded and again.lot_id == outcomes[1].lot_id
    assert _state(db_session, account, symbol).quantity == Decimal("18")


def _vest_row(session: Session, outcome: awards.VestOutcome) -> AwardVest:
    assert outcome.vest is not None
    return session.execute(select(AwardVest).where(AwardVest.id == outcome.vest.id)).scalar_one()


def test_a_vest_a_capture_counted_on_its_day_counts_again_until_reversed(
    db_session: Session,
) -> None:
    """A complete capture lists the vest's lot acquired on its own as-of
    day: its recount holds the shares, and the unlinked vest is ordered after
    it, so its shares and a second lot are added."""
    account = _broker(db_session)
    symbol = _symbol()
    as_of = today() - timedelta(days=20)
    _apply(
        db_session,
        _capture(
            account,
            symbol,
            [
                _lot("SYN-OPEN", "10", today() - timedelta(days=60), "5"),
                _lot("SYN-V1", "6", as_of, "40", acquisition="rsu_vest"),
            ],
            as_of=as_of,
        ),
    )
    _grant(db_session, account, symbol, as_of, "SYN-AWARD-1")
    assert _state(db_session, account, symbol).quantity == Decimal("16")
    out = _vest(db_session, account, "SYN-AWARD-1", as_of)
    assert out.event_id is not None and not out.linked
    assert _state(db_session, account, symbol).quantity == Decimal("22")
    assert len(_lots_on(db_session, account, symbol, as_of)) == 2
    service.reverse_event(db_session, event_id=out.event_id, token=None)
    assert _state(db_session, account, symbol).quantity == Decimal("16")
    assert [x.external_ref for x in _lots_on(db_session, account, symbol, as_of)] == ["SYN-V1"]
    assert _vest_row(db_session, out).status == "scheduled"
    # Linked, it is recorded once.
    linked = _vest(db_session, account, "SYN-AWARD-1", as_of, lot="SYN-V1")
    assert linked.linked and _state(db_session, account, symbol).quantity == Decimal("16")


def test_a_vest_beside_a_partial_captures_lot_opens_a_second_until_reversed(
    db_session: Session,
) -> None:
    """A partial capture adopts its lot out of shares already counted and
    recounts nothing: the unlinked vest adds its shares and a second lot."""
    account = _broker(db_session)
    symbol = _symbol()
    day = today() - timedelta(days=25)
    service.record_position(
        db_session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=Decimal("10"),
        as_of=today() - timedelta(days=60),
        token=None,
    )
    _apply(
        db_session,
        _capture(
            account,
            symbol,
            [_lot("SYN-V1", "6", day, "40", acquisition="rsu_vest")],
            complete=False,
        ),
    )
    _grant(db_session, account, symbol, day, "SYN-AWARD-1")
    out = _vest(db_session, account, "SYN-AWARD-1", day)
    assert out.event_id is not None
    assert _state(db_session, account, symbol).quantity == Decimal("16")
    assert [x.quantity for x in _lots_on(db_session, account, symbol, day)] == [
        Decimal("6.000000")
    ] * 2
    service.reverse_event(db_session, event_id=out.event_id, token=None)
    assert _state(db_session, account, symbol).quantity == Decimal("10")
    assert [x.external_ref for x in _lots_on(db_session, account, symbol, day)] == ["SYN-V1"]
    assert _vest_row(db_session, out).status == "scheduled"
