"""A buy that is the purchase of a lot a capture already holds (issue #639,
decision 167), against a real Postgres: the link, same-day lots (#911,
decision 191), the absorbed shares and the same-day order, captures meeting
buys halfway, the partial-capture guard, reversals and voids, and
``record_buy``'s dry run.
Synthetic fixtures only: made-up symbols, prices, references and dates.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import ledger
from purser.holdings import awards, captures, lots, service
from purser.holdings import cash as trade_cash
from purser.ledger import LedgerError
from purser.models import Account, AuditLog, Lot, PositionEvent, Posting, Transaction
from tests.conftest import now, today
from tests.test_lots_service import _apply, _broker, _capture, _lot, _position, _symbol

OPENING = Decimal("10")


def _days() -> tuple[date, date]:
    """(the purchase day, the capture's as-of day)."""
    return today() - timedelta(days=25), today() - timedelta(days=20)


def _holding(session: Session) -> tuple[Account, str]:
    """A hand-tracked account holding 10 shares of a fresh symbol since T-60."""
    account = _broker(session)
    symbol = _symbol()
    service.record_position(
        session,
        account_ref=str(account.id),
        symbol=symbol,
        quantity=OPENING,
        as_of=today() - timedelta(days=60),
        token=None,
    )
    return account, symbol


def _opening_row() -> captures.LotIn:
    return _lot("SYN-OPEN", "10", today() - timedelta(days=60), "5", plan="Opening")


def _captured(session: Session, purchase: captures.LotIn, **kw) -> tuple[Account, str]:
    """The account above, then a complete capture as of A listing the
    opening lot and ``purchase``: it adopts both and recounts the position
    up by the purchase."""
    account, symbol = _holding(session)
    _apply(session, _capture(account, symbol, [_opening_row(), purchase], **kw))
    return account, symbol


def _buy(session: Session, account: Account, symbol: str, **kw) -> PositionEvent:
    day, _as_of = _days()
    fields = {
        "kind": "buy",
        "occurred_on": day,
        "quantity": Decimal("4"),
        "price": Decimal("25"),
        "fees": Decimal("1"),
        "funded_from": trade_cash.CASH,
        "token": None,
        **kw,
    }
    return service.record_event(
        session,
        position_id=_position(session, account, symbol).id,
        **fields,  # type: ignore[arg-type]
    )


def _count(session: Session, account: Account, symbol: str, day: date) -> Decimal:
    return service.quantity_on(session, _position(session, account, symbol), day)


def _cash(session: Session, account: Account) -> Decimal:
    return ledger.account_balances(session, [account.id]).get(account.id, Decimal(0))


def _live_lots(session: Session, account: Account, symbol: str) -> list[Lot]:
    position = _position(session, account, symbol)
    return list(
        session.execute(
            select(Lot)
            .where(Lot.position_id == position.id, Lot.voided_at.is_(None))
            .order_by(Lot.acquired_on, Lot.ordinal)
        ).scalars()
    )


def _audit(session: Session, action: str, entity_id, **match: str) -> dict:
    """The ``after`` of the one audit row of ``action`` on ``entity_id``
    whose after-fields include ``match``."""
    found = [
        row.before_after["after"]
        for row in session.execute(
            select(AuditLog).where(AuditLog.action == action, AuditLog.entity_id == entity_id)
        ).scalars()
        if all(row.before_after["after"].get(k) == v for k, v in match.items())
    ]
    assert len(found) == 1, found
    return found[0]


def _view(session: Session, account: Account, symbol: str, lot_id) -> lots.LotView:
    page = lots.list_lots(session, _position(session, account, symbol).id, status="all")
    return next(v for v in page.lots if v.lot.id == lot_id)


class TestLink:
    def test_capture_then_linked_buy_counts_once_and_moves_cash_once(
        self, db_session: Session
    ) -> None:
        day, as_of = _days()
        account, symbol = _captured(
            db_session, _lot("SYN-B1", "4", day, None, plan="Plan A", acquisition="plan_purchase")
        )
        assert _count(db_session, account, symbol, as_of) == 14  # the capture's recount
        assert _count(db_session, account, symbol, day) == OPENING
        event = _buy(db_session, account, symbol, link_lot="SYN-B1")
        # One lot per purchase; the shares count from the buy's day and the
        # recount already held them.
        assert len(_live_lots(db_session, account, symbol)) == 2
        assert _count(db_session, account, symbol, day - timedelta(days=1)) == OPENING
        assert _count(db_session, account, symbol, day) == 14
        assert _count(db_session, account, symbol, as_of) == 14
        assert _count(db_session, account, symbol, today()) == 14
        # The cash moved once, as for any funded buy.
        assert _cash(db_session, account) == Decimal("-101.00")
        # The event names the lot; the lot names the buy and took its cost.
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        assert event.links_lot_id == lot.id
        assert lot.cost_basis == Decimal("101.0000") and lot.basis_per_share == Decimal("25.25")
        assert lot.basis_source == "event"
        view = _view(db_session, account, symbol, lot.id)
        assert view.linked_by is not None and view.linked_by.event_id == event.id
        assert view.linked_by.transaction_id == event.transaction_id
        assert service.live_buy_link(db_session, lot.id).id == event.id
        audit = _audit(db_session, "position.record", lot.position_id, event_id=str(event.id))
        assert audit["links_lot_id"] == str(lot.id)
        assert audit["basis_filled"] is True
        assert audit["absorbed_through"] == as_of.isoformat()
        assert (
            db_session.execute(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == "lot.basis", AuditLog.entity_id == lot.id
                )
            ).scalar_one()
            == 1
        )

    def test_a_known_basis_is_checked_never_overwritten(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, "25.25"))
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        assert lot.basis_source == "per_share"

        account, symbol = _captured(db_session, _lot("SYN-B2", "4", day, "30"))
        with pytest.raises(service.BuyLinkConflict) as refused:
            _buy(db_session, account, symbol, link_lot="SYN-B2")
        assert refused.value.code == "basis_differs"

    def test_a_lot_sold_down_before_its_capture_may_hold_fewer(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "3", day, None))
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        # The buy's cost per share, on the shares the lot holds.
        assert lot.basis_per_share == Decimal("25.25") and lot.cost_basis == Decimal("75.7500")

    def test_link_checks(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        with pytest.raises(LedgerError, match=r"not .*acquired_on"):
            _buy(db_session, account, symbol, link_lot="SYN-B1", occurred_on=day + timedelta(1))
        with pytest.raises(LedgerError, match="more than the 3"):
            _buy(db_session, account, symbol, link_lot="SYN-B1", quantity=Decimal("3"))
        with pytest.raises(LedgerError, match="only acquired_on applies"):
            _buy(
                db_session,
                account,
                symbol,
                link_lot="SYN-B1",
                lot=service.LotSpec(external_ref="OTHER"),
            )
        with pytest.raises(LedgerError, match="no live lot with that reference"):
            _buy(db_session, account, symbol, link_lot="SYN-NOPE")
        with pytest.raises(LedgerError, match="unallocated is for a buy that links none"):
            _buy(db_session, account, symbol, link_lot="SYN-B1", unallocated=True)

    def test_an_event_opened_lot_is_its_own_purchase(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        opened = _buy(db_session, account, symbol, lot=service.LotSpec())
        lot = _live_lots(db_session, account, symbol)[0]
        assert lot.opened_by_event_id == opened.id
        with pytest.raises(LedgerError, match="links only a lot adopted from a capture"):
            _buy(db_session, account, symbol, link_lot=str(lot.id), occurred_on=day)

    def test_a_lot_is_one_purchase(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        with pytest.raises(service.BuyLinkConflict) as refused:
            _buy(db_session, account, symbol, link_lot="SYN-B1", funded_from=trade_cash.NONE)
        assert refused.value.code == "lot_linked"

    def test_a_vest_cannot_take_a_bought_lot(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        award = awards.AwardCaptureIn(
            account=str(account.id),
            as_of=today(),
            captured_at=now(),
            completeness="complete",
            awards=(
                awards.AwardIn(
                    grant_ref="G-1",
                    symbol=symbol,
                    granted_on=day - timedelta(days=400),
                    granted_quantity=Decimal("100"),
                    vested_quantity=None,
                    schedule=(awards.VestIn(day, Decimal("4")),),
                ),
            ),
        )
        preview = awards.preview_awards(db_session, award)
        awards.commit_awards(db_session, award, expect_hash=preview.plan_hash, token=None)
        with pytest.raises(awards.VestConflict, match="purchase recorded by buy"):
            awards.record_vest(
                db_session,
                award="G-1",
                account=str(account.id),
                vest_date=day,
                gross_quantity=Decimal("4"),
                withheld_quantity=Decimal("0"),
                lot=str(lot.id),
                token=None,
            )


class TestSameDayLots:
    """Decision 191 (#911): a buy that does not link opens its own lot,
    whatever lots that day holds. A purchase a capture already lists is
    linked; recorded unlinked, it is refused only where the lots would exceed
    the position, and otherwise counts again until it is reversed."""

    def test_before_the_capture_day_the_coverage_rule_refuses_it(self, db_session: Session) -> None:
        day, as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        with pytest.raises(service.LotRuleError) as refused:
            _buy(db_session, account, symbol)
        assert refused.value.code == "coverage"
        assert _cash(db_session, account) == 0
        assert len(_live_lots(db_session, account, symbol)) == 2
        assert _count(db_session, account, symbol, as_of) == 14

    def test_on_the_capture_day_it_counts_again_until_reversed(self, db_session: Session) -> None:
        """The capture's recount already holds the lot's shares; the unlinked
        buy is ordered after it, so its shares and a second lot are added."""
        _day, as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", as_of, None))
        event = _buy(db_session, account, symbol, occurred_on=as_of)
        assert _count(db_session, account, symbol, as_of) == 18
        same_day = [x for x in _live_lots(db_session, account, symbol) if x.acquired_on == as_of]
        assert sorted(x.capture_id is not None for x in same_day) == [False, True]
        assert sum(x.quantity for x in _live_lots(db_session, account, symbol)) == 18
        assert _cash(db_session, account) == Decimal("-101.00")
        service.reverse_event(db_session, event_id=event.id, token=None)
        assert _count(db_session, account, symbol, as_of) == 14
        assert _count(db_session, account, symbol, today()) == 14
        assert [x.external_ref for x in _live_lots(db_session, account, symbol)] == [
            "SYN-OPEN",
            "SYN-B1",
        ]
        assert _cash(db_session, account) == 0
        # The link records it once.
        _buy(db_session, account, symbol, occurred_on=as_of, link_lot="SYN-B1")
        assert _count(db_session, account, symbol, today()) == 14

    def test_beside_a_partial_capture_it_opens_a_second_lot_until_reversed(
        self, db_session: Session
    ) -> None:
        """A partial capture adopts its lot out of shares already counted and
        recounts nothing: the unlinked buy adds its shares and a second lot."""
        day, as_of = _days()
        account, symbol = _holding(db_session)
        _apply(
            db_session, _capture(account, symbol, [_lot("SYN-B1", "4", day, None)], complete=False)
        )
        event = _buy(db_session, account, symbol)
        assert _count(db_session, account, symbol, today()) == 14
        same_day = [x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day]
        assert [x.quantity for x in same_day] == [Decimal("4.000000")] * 2
        service.reverse_event(db_session, event_id=event.id, token=None)
        assert _count(db_session, account, symbol, as_of) == OPENING
        assert [x.external_ref for x in _live_lots(db_session, account, symbol)] == ["SYN-B1"]
        assert _cash(db_session, account) == 0

    def test_a_later_buy_may_date_its_lot_on_a_captured_lots_day(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        later = today() - timedelta(days=10)
        _buy(db_session, account, symbol, occurred_on=later, lot=service.LotSpec(acquired_on=day))
        same_day = [x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day]
        assert len(same_day) == 2
        assert _count(db_session, account, symbol, today()) == 18

    def test_two_purchases_of_one_day_are_two_lots(self, db_session: Session) -> None:
        account, symbol = _holding(db_session)
        _buy(db_session, account, symbol, lot=service.LotSpec())
        _buy(db_session, account, symbol, price=Decimal("26"))
        assert len(_live_lots(db_session, account, symbol)) == 2
        assert _count(db_session, account, symbol, today()) == 18

    def test_a_purchase_recorded_twice_is_undone_by_reversing_one(
        self, db_session: Session
    ) -> None:
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        _buy(db_session, account, symbol, lot=service.LotSpec(), funded_from=trade_cash.NONE)
        again = _buy(db_session, account, symbol, funded_from=trade_cash.NONE)
        assert _count(db_session, account, symbol, today()) == 18
        assert len(_live_lots(db_session, account, symbol)) == 2
        service.reverse_event(db_session, event_id=again.id, token=None)
        assert _count(db_session, account, symbol, today()) == 14
        [lot] = _live_lots(db_session, account, symbol)
        assert lot.acquired_on == day and lot.quantity == Decimal("4.000000")
        assert lot.cost_basis == Decimal("101.0000")

    def test_an_unallocated_buy_opens_no_lot(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        _buy(db_session, account, symbol, occurred_on=today(), unallocated=True)
        assert len(_live_lots(db_session, account, symbol)) == 2


class TestAbsorption:
    def test_a_buy_on_the_capture_day_goes_before_its_recount(self, db_session: Session) -> None:
        """#401's case: the buy dated on the capture's as-of is ordered ahead
        of the capture's recount, so that day counts it once."""
        _day, as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", as_of, None))
        event = _buy(db_session, account, symbol, link_lot="SYN-B1", occurred_on=as_of)
        assert _count(db_session, account, symbol, as_of) == 14
        assert _count(db_session, account, symbol, today()) == 14
        position = _position(db_session, account, symbol)
        from purser.core import holdings as core
        from purser.holdings import projection

        rows = projection.position_events(db_session, [position.id])[position.id]
        order = [e.id for e in core.effective_events(projection.event_fact(r) for r in rows)]
        recount = next(r.id for r in rows if r.kind == "set_quantity" and r.occurred_on == as_of)
        assert order.index(event.id) < order.index(recount)

    def test_a_link_no_recount_absorbs_is_refused(self, db_session: Session) -> None:
        """A partial capture adopts the lot out of shares already counted;
        the linked buy's shares would then count twice."""
        day, as_of = _days()
        account, symbol = _holding(db_session)
        _apply(
            db_session, _capture(account, symbol, [_lot("SYN-B1", "4", day, None)], complete=False)
        )
        with pytest.raises(service.BuyLinkConflict) as refused:
            _buy(db_session, account, symbol, link_lot="SYN-B1")
        assert refused.value.code == "link_not_absorbed" and refused.value.day == as_of
        assert _cash(db_session, account) == 0
        # The remedy: the count the broker shows on the capture's day.
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("14"),
            as_of=as_of,
            token=None,
        )
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        assert _count(db_session, account, symbol, day) == 14
        assert _count(db_session, account, symbol, today()) == 14

    def test_reversing_the_recount_a_link_needs_is_refused(self, db_session: Session) -> None:
        day, as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        position = _position(db_session, account, symbol)
        recount = db_session.execute(
            select(PositionEvent).where(
                PositionEvent.position_id == position.id,
                PositionEvent.kind == "set_quantity",
                PositionEvent.occurred_on == as_of,
            )
        ).scalar_one()
        with pytest.raises(service.BuyLinkConflict, match="no count of the position"):
            service.reverse_event(db_session, event_id=recount.id, token=None)


class TestHalfway:
    def test_a_capture_gives_a_buys_bare_lot_its_reference_and_plan(
        self, db_session: Session
    ) -> None:
        day, as_of = _days()
        account, symbol = _holding(db_session)
        event = _buy(db_session, account, symbol, lot=service.LotSpec())
        capture = _capture(
            account,
            symbol,
            [_opening_row(), _lot("SYN-B1", "4", day, "25.25", plan="Plan A")],
        )
        preview = captures.preview(db_session, capture)
        [plan] = [s.plan for s in preview.symbols]
        assert not plan.conflicts
        kinds = sorted(c.kind for c in plan.changes)
        assert kinds == ["assign_plan", "assign_ref", "new_lot"]  # new_lot: the opening row
        captures.commit(db_session, capture, expect_hash=preview.plan_hash, token=None)
        bought = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        assert bought.opened_by_event_id == event.id
        assert bought.plan == "Plan A" and bought.external_ref == "SYN-B1"
        assert len(_live_lots(db_session, account, symbol)) == 2
        assert _count(db_session, account, symbol, as_of) == 14  # no recount needed
        assert (
            db_session.execute(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == "lot.plan", AuditLog.entity_id == bought.id
                )
            ).scalar_one()
            == 1
        )
        # The same capture again changes nothing: the lot now matches by reference.
        again = _capture(
            account,
            symbol,
            [_opening_row(), _lot("SYN-B1", "4", day, "25.25", plan="Plan A")],
            captured_at=now() + timedelta(minutes=1),
        )
        assert all(not s.plan.changes for s in captures.preview(db_session, again).symbols)

    def test_a_name_the_person_gave_a_bare_lot_survives_the_halfway_match(
        self, db_session: Session
    ) -> None:
        """Decision 337: the person named the buy's lot; the capture meeting it
        halfway still gives it the broker's plan as its identity, and the
        label stays the person's."""
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        _buy(db_session, account, symbol, lot=service.LotSpec())
        [bare] = [x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day]
        lots.name_lot(db_session, lot_id=bare.id, plan="My first buy", token=None)
        row = _lot("SYN-B1", "4", day, "25.25", plan="Plan A")
        capture = _capture(account, symbol, [_opening_row(), row])
        preview = captures.preview(db_session, capture)
        [plan] = [s.plan for s in preview.symbols]
        assert not plan.conflicts
        assert sorted(c.kind for c in plan.changes) == ["assign_plan", "assign_ref", "new_lot"]
        captures.commit(db_session, capture, expect_hash=preview.plan_hash, token=None)
        db_session.refresh(bare)
        assert bare.plan == "My first buy" and bare.plan_set_by_person
        assert bare.plan_bidx is not None and bare.external_ref == "SYN-B1"
        [by_capture] = [
            row.before_after["after"]
            for row in db_session.execute(
                select(AuditLog).where(AuditLog.action == "lot.plan", AuditLog.entity_id == bare.id)
            ).scalars()
            if "capture_id" in row.before_after["after"]
        ]
        assert (by_capture["plan"], by_capture["identity"]) == ("kept_persons_label", "set")
        again = _capture(
            account, symbol, [_opening_row(), row], captured_at=now() + timedelta(minutes=1)
        )
        assert all(not s.plan.changes for s in captures.preview(db_session, again).symbols)

    def test_quantity_guards_and_two_matches_are_ambiguous(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        _buy(db_session, account, symbol, lot=service.LotSpec())
        _buy(db_session, account, symbol, lot=service.LotSpec())
        row = _lot("SYN-B1", "4", day, None, plan="Plan A")
        [plan] = [
            s.plan
            for s in captures.preview(
                db_session, _capture(account, symbol, [row], complete=False)
            ).symbols
        ]
        assert [c.code for c in plan.conflicts] == ["ambiguous_identity"]
        # A row whose quantity only one of them holds is that one.
        _buy(
            db_session,
            account,
            symbol,
            quantity=Decimal("2"),
            lot=service.LotSpec(),
        )
        small = _lot("SYN-B2", "2", day, None, plan="Plan A")
        [plan] = [
            s.plan
            for s in captures.preview(
                db_session, _capture(account, symbol, [small], complete=False)
            ).symbols
        ]
        assert not plan.conflicts
        assert sorted(c.kind for c in plan.changes) == ["assign_plan", "assign_ref"]

    def test_a_plan_slot_another_lot_holds_is_a_collision(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        _apply(
            db_session,
            _capture(account, symbol, [_lot("SYN-A1", "4", day, None)], complete=False),
        )
        _buy(db_session, account, symbol, occurred_on=day, lot=service.LotSpec())
        [plan] = [
            s.plan
            for s in captures.preview(
                db_session,
                _capture(account, symbol, [_lot("SYN-B1", "4", day, None)], complete=False),
            ).symbols
        ]
        assert [c.code for c in plan.conflicts] == ["identity_collision"]

    def test_a_partial_capture_never_adopts_beside_a_buys_lot(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        event = _buy(db_session, account, symbol, lot=service.LotSpec())
        lot = _live_lots(db_session, account, symbol)[0]
        [plan] = [
            s.plan
            for s in captures.preview(
                db_session,
                _capture(account, symbol, [_lot("SYN-B1", "3", day, None)], complete=False),
            ).symbols
        ]
        assert [(c.code, c.lot_id) for c in plan.conflicts] == [("possible_duplicate", lot.id)]
        assert not plan.changes
        assert lot.opened_by_event_id == event.id

    def test_a_complete_capture_names_the_recipe(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        _buy(db_session, account, symbol, lot=service.LotSpec(external_ref="MINE"))
        [plan] = [
            s.plan
            for s in captures.preview(
                db_session,
                _capture(account, symbol, [_opening_row(), _lot("SYN-B1", "4", day, None)]),
            ).symbols
        ]
        missing = [c for c in plan.conflicts if c.code == "missing_from_capture"]
        assert missing and "reverse that buy" in missing[0].message


class TestCorrections:
    def test_reversing_a_linked_buy_releases_the_link(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        event = _buy(db_session, account, symbol, link_lot="SYN-B1")
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        with pytest.raises(service.LotRuleError) as refused:
            lots.void_lot(db_session, lot_id=lot.id, note=None, token=None)
        assert refused.value.code == "lot_linked_to_buy"
        service.reverse_event(db_session, event_id=event.id, token=None)
        assert _cash(db_session, account) == 0
        assert service.live_buy_link(db_session, lot.id) is None
        assert _view(db_session, account, symbol, lot.id).linked_by is None
        db_session.refresh(lot)
        assert lot.voided_at is None  # it was adopted: it stays
        assert _count(db_session, account, symbol, day) == OPENING
        assert _count(db_session, account, symbol, today()) == 14
        audit = _audit(db_session, "position.reverse", lot.position_id, reverses_id=str(event.id))
        assert audit["link_released"] == str(lot.id)
        # Recorded again, it links again.
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        assert service.live_buy_link(db_session, lot.id) is not None


class TestRecordBuy:
    def test_dry_run_answers_like_the_write_and_leaves_nothing(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        kw = dict(
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("4"),
            price=Decimal("25"),
            fees=Decimal("1"),
            trade_date=day,
            funded_from=trade_cash.CASH,
            link_lot="SYN-B1",
            token=None,
        )
        counts = (
            db_session.execute(select(func.count(PositionEvent.id))).scalar_one(),
            db_session.execute(select(func.count(Transaction.id))).scalar_one(),
            db_session.execute(select(func.count(Posting.id))).scalar_one(),
        )
        dry = service.record_buy(db_session, dry_run=True, **kw)
        assert counts == (
            db_session.execute(select(func.count(PositionEvent.id))).scalar_one(),
            db_session.execute(select(func.count(Transaction.id))).scalar_one(),
            db_session.execute(select(func.count(Posting.id))).scalar_one(),
        )
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        assert lot.basis_per_share is None  # the fill rolled back too
        real = service.record_buy(db_session, **kw)
        for field in (
            "quantity_before",
            "quantity_after",
            "cash_amount",
            "settle_on",
            "lot_id",
            "lot_linked",
            "lot_opened",
            "basis_filled",
            "opened_position",
        ):
            assert getattr(dry, field) == getattr(real, field), field
        assert dry.event_id is None and dry.cash_transaction_id is None
        assert real.event_id is not None and real.cash_amount == Decimal("-101.00")

    def test_a_first_buy_opens_the_position(self, db_session: Session) -> None:
        account = _broker(db_session)
        symbol = _symbol()
        out = service.record_buy(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("3"),
            price=Decimal("12.5"),
            trade_date=today() - timedelta(days=3),
            token=None,
        )
        assert out.opened_position and out.quantity_before == 0 and out.quantity_after == 3
        assert out.cash_amount is None and not out.lot_opened


def _tracked(session: Session) -> tuple[Account, str]:
    """A position that tracks lots before the purchase: 10 shares in one
    captured lot (basis 50 in all) since T-45."""
    account, symbol = _holding(session)
    _apply(
        session,
        _capture(
            account,
            symbol,
            [_lot("SYN-OLD", "10", today() - timedelta(days=60), "5", plan="Opening")],
            as_of=today() - timedelta(days=45),
            captured_at=now() - timedelta(minutes=40),
        ),
    )
    return account, symbol


def _purchase_capture(account: Account, symbol: str, purchase: captures.LotIn, **kw):
    return _capture(
        account,
        symbol,
        [_lot("SYN-OLD", "10", today() - timedelta(days=60), "5", plan="Opening"), purchase],
        captured_at=kw.pop("captured_at", now() - timedelta(minutes=20)),
        **kw,
    )


def _basis(session: Session, account: Account, symbol: str, day: date):
    from purser.core import lots as core_lots

    position = _position(session, account, symbol)
    _facts, book = service._facts_and_book(session, position)
    return core_lots.position_basis(book, day, service.quantity_on(session, position, day))


def _gains(session: Session, account: Account, symbol: str) -> list:
    from purser.models import LotDisposition

    position = _position(session, account, symbol)
    _facts, book = service._facts_and_book(session, position)
    live = {(d.event_id, d.lot_id) for d in book.disposals}
    rows = session.execute(
        select(LotDisposition).where(LotDisposition.position_id == position.id)
    ).scalars()
    return sorted(
        (r.disposed_on, r.quantity, r.cost_basis, r.realized_gain, r.term)
        for r in rows
        if (r.event_id, r.lot_id) in live
    )


class TestOrderIndependence:
    """#639 review, finding 1: a linked lot counts from its buy's date, so
    basis and disposability agree with the buy-first order on every day."""

    def test_basis_between_the_buy_and_the_capture(self, db_session: Session) -> None:
        day, as_of = _days()
        first, s1 = _tracked(db_session)
        _buy(db_session, first, s1, lot=service.LotSpec(external_ref="SYN-B1"))
        _apply(db_session, _purchase_capture(first, s1, _lot("SYN-B1", "4", day, None)))
        second, s2 = _tracked(db_session)
        _apply(db_session, _purchase_capture(second, s2, _lot("SYN-B1", "4", day, None)))
        _buy(db_session, second, s2, link_lot="SYN-B1")
        for offset in range(0, 26):
            d = day + timedelta(days=offset)
            a, b = _basis(db_session, first, s1, d), _basis(db_session, second, s2, d)
            assert (a.known, a.unknown_quantity, a.unallocated) == (
                b.known,
                b.unknown_quantity,
                b.unallocated,
            ), d
        assert _basis(db_session, second, s2, day + timedelta(days=1)).basis == Decimal("151.0000")
        assert as_of > day

    def test_a_sale_before_the_capture_draws_on_the_linked_lot(self, db_session: Session) -> None:
        day, as_of = _days()
        sale_day = day + timedelta(days=2)

        def sell(account: Account, symbol: str) -> None:
            lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
            service.record_event(
                db_session,
                position_id=_position(db_session, account, symbol).id,
                kind="sell",
                occurred_on=sale_day,
                quantity=Decimal("1"),
                price=Decimal("30"),
                proceeds_to=trade_cash.NONE,
                token=None,
                allocation=service.AllocationRequest(lots=((lot.id, Decimal("1")),)),
            )

        first, s1 = _tracked(db_session)
        _buy(db_session, first, s1, lot=service.LotSpec(external_ref="SYN-B1"))
        sell(first, s1)
        _apply(db_session, _purchase_capture(first, s1, _lot("SYN-B1", "3", day, None)))
        second, s2 = _tracked(db_session)
        _apply(db_session, _purchase_capture(second, s2, _lot("SYN-B1", "3", day, None)))
        _buy(db_session, second, s2, link_lot="SYN-B1")
        sell(second, s2)
        assert _gains(db_session, first, s1) == _gains(db_session, second, s2)
        [(on, quantity, basis, gain, term)] = _gains(db_session, second, s2)
        assert (on, quantity, basis, gain, term) == (
            sale_day,
            Decimal("1.000000"),
            Decimal("25.2500"),
            Decimal("4.7500"),
            "short",
        )
        for offset in range(0, 26):
            d = day + timedelta(days=offset)
            assert _basis(db_session, first, s1, d) == _basis(db_session, second, s2, d), d
        # The re-capture of the same list changes nothing in either order.
        for account, symbol in ((first, s1), (second, s2)):
            again = _purchase_capture(
                account, symbol, _lot("SYN-B1", "3", day, None), captured_at=now()
            )
            plan = captures.preview(db_session, again).symbols[0].plan
            assert not plan.conflicts and not plan.changes, plan
        # Reversing the buy would strand the sale before the capture day.
        event = service.live_buy_link(
            db_session,
            next(x for x in _live_lots(db_session, second, s2) if x.acquired_on == day).id,
        )
        with pytest.raises(service.LotRuleError):
            service.reverse_event(db_session, event_id=event.id, token=None)
        assert as_of > sale_day

    def test_a_sale_recorded_before_the_link_is_named(self, db_session: Session) -> None:
        """A sale between the buy and the capture day recorded before the
        link drew on no lot. It is never re-allocated by itself: on a
        position that tracked no lots then, it would have to name lots once
        the lot counts from the buy, so the link is refused naming it; on a
        position that already tracked lots (an explicit "unallocated" sale),
        the link is recorded and its answer names the sale."""
        day, _as_of = _days()
        sale_day = day + timedelta(days=2)

        def sell(account: Account, symbol: str, allocation=None) -> PositionEvent:
            return service.record_event(
                db_session,
                position_id=_position(db_session, account, symbol).id,
                kind="sell",
                occurred_on=sale_day,
                quantity=Decimal("1"),
                price=Decimal("30"),
                proceeds_to=trade_cash.NONE,
                token=None,
                allocation=allocation,
            )

        buy = dict(
            kind="buy",
            occurred_on=day,
            quantity=Decimal("4"),
            price=Decimal("25"),
            fees=Decimal("1"),
            token=None,
            link_lot="SYN-B1",
        )
        # Untracked until the capture: the sale named no lot.
        account, symbol = _holding(db_session)
        _apply(
            db_session,
            _capture(account, symbol, [_opening_row(), _lot("SYN-B1", "3", day, None)]),
        )
        sale = sell(account, symbol)
        position = _position(db_session, account, symbol)
        with pytest.raises(service.LotRuleError, match=str(sale.id)) as refused:
            service.record_event(db_session, position_id=position.id, **buy)
        assert refused.value.code == "unallocated_disposal"
        # The remedy: reverse the sale, link, record the sale again on the lot.
        service.reverse_event(db_session, event_id=sale.id, token=None)
        service.record_event(db_session, position_id=position.id, **buy)
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        sell(account, symbol, service.AllocationRequest(lots=((lot.id, Decimal("1")),)))
        assert _view(db_session, account, symbol, lot.id).remaining == Decimal("3")

        # Tracked before (an earlier capture): the sale was explicitly
        # unallocated; the link goes through and names it, dry run included.
        account, symbol = _tracked(db_session)
        for quantity, on in (("15", day - timedelta(days=1)), ("18", _as_of)):
            service.record_position(
                db_session,
                account_ref=str(account.id),
                symbol=symbol,
                quantity=Decimal(quantity),
                as_of=on,
                token=None,
            )  # 5 shares outside every lot; the broker's count on the capture day
        _apply(
            db_session,
            _capture(account, symbol, [_lot("SYN-B1", "3", day, None)], complete=False),
        )
        sale = sell(account, symbol, service.AllocationRequest(lots=((None, Decimal("1")),)))
        dry = service.record_buy(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("4"),
            price=Decimal("25"),
            fees=Decimal("1"),
            trade_date=day,
            link_lot="SYN-B1",
            token=None,
            dry_run=True,
        )
        assert dry.unallocated_before_capture == ((sale.id, sale_day, Decimal("1.000000")),)
        written = service._record_event(
            db_session, position_id=_position(db_session, account, symbol).id, **buy
        )
        assert [e for e, _on, _q in written.unallocated_before_capture] == [sale.id]


class TestReviewFixes:
    def test_reversing_a_linked_buy_releases_the_basis_it_filled(self, db_session: Session) -> None:
        """Finding 2: a typo'd price is corrected by reversing and recording
        the buy again at another price."""
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        wrong = _buy(db_session, account, symbol, link_lot="SYN-B1")
        service.reverse_event(db_session, event_id=wrong.id, token=None)
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        db_session.refresh(lot)
        assert lot.basis_per_share is None and lot.basis_source is None
        assert _audit(db_session, "position.reverse", lot.position_id, reverses_id=str(wrong.id))[
            "basis_released"
        ] == str(lot.id)
        _buy(db_session, account, symbol, link_lot="SYN-B1", price=Decimal("30"))
        db_session.refresh(lot)
        assert lot.basis_per_share == Decimal("30.25")

    def test_a_filled_basis_a_sale_used_keeps_the_buy(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _captured(db_session, _lot("SYN-B1", "4", day, None))
        event = _buy(db_session, account, symbol, link_lot="SYN-B1")
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        service.record_event(
            db_session,
            position_id=lot.position_id,
            kind="sell",
            occurred_on=today() - timedelta(days=5),
            quantity=Decimal("1"),
            price=Decimal("30"),
            proceeds_to=trade_cash.NONE,
            token=None,
            allocation=service.AllocationRequest(lots=((lot.id, Decimal("1")),)),
        )
        with pytest.raises(service.LotRuleError) as refused:
            service.reverse_event(db_session, event_id=event.id, token=None)
        assert refused.value.code == "basis_locked"

    def test_a_buy_on_the_capture_day_after_a_same_day_count(self, db_session: Session) -> None:
        """Finding 3: the count recorded on A before a partial capture."""
        _day, as_of = _days()
        account, symbol = _holding(db_session)
        service.record_position(
            db_session,
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("14"),
            as_of=as_of,
            token=None,
        )
        _apply(
            db_session,
            _capture(account, symbol, [_lot("SYN-B1", "4", as_of, None)], complete=False),
        )
        _buy(db_session, account, symbol, occurred_on=as_of, link_lot="SYN-B1")
        assert _count(db_session, account, symbol, as_of) == 14
        assert _count(db_session, account, symbol, today()) == 14

    def test_a_reference_only_buy_takes_the_captured_plan(self, db_session: Session) -> None:
        """Finding 4."""
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        _buy(db_session, account, symbol, lot=service.LotSpec(external_ref="SYN-B1"))
        capture = _capture(
            account, symbol, [_opening_row(), _lot("SYN-B1", "4", day, None, plan="Plan A")]
        )
        plan = captures.preview(db_session, capture).symbols[0].plan
        assert not plan.conflicts
        assert sorted(c.kind for c in plan.changes) == ["assign_plan", "new_lot"]
        _apply(db_session, capture)
        lot = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
        assert lot.plan == "Plan A" and lot.external_ref == "SYN-B1"

    def test_ordinals_never_make_two_halfway_rows_ambiguous(self, db_session: Session) -> None:
        """Finding 5: two buys of one day, rows listed by plan ordinal."""
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        _buy(db_session, account, symbol, lot=service.LotSpec())
        _buy(
            db_session,
            account,
            symbol,
            quantity=Decimal("2"),
            lot=service.LotSpec(),
        )
        rows = [
            _lot(None, "2", day, None, plan="Plan A", ordinal=1),
            _lot(None, "4", day, None, plan="Plan A", ordinal=2),
        ]
        capture = _capture(account, symbol, rows, complete=False)
        plan = captures.preview(db_session, capture).symbols[0].plan
        assert not plan.conflicts, plan.conflicts
        _apply(db_session, capture)
        by_quantity = {
            x.quantity: x.plan
            for x in _live_lots(db_session, account, symbol)
            if x.acquired_on == day
        }
        assert by_quantity == {Decimal("4.000000"): "Plan A", Decimal("2.000000"): "Plan A"}

    def test_lot_arguments_never_start_lot_tracking_by_surprise(self, db_session: Session) -> None:
        """Finding 6."""
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        kw = dict(
            account_ref=str(account.id),
            symbol=symbol,
            quantity=Decimal("4"),
            price=Decimal("25"),
            trade_date=day,
            lot=service.LotSpec(acquired_on=day - timedelta(days=1)),
            token=None,
        )
        with pytest.raises(LedgerError, match="start_lot_tracking"):
            service.record_buy(db_session, **kw)
        out = service.record_buy(db_session, start_lot_tracking=True, **kw)
        assert out.lot_opened and out.started_lot_tracking
        # On a position that tracks lots the same arguments just describe the lot.
        again = service.record_buy(
            db_session, **{**kw, "trade_date": day + timedelta(days=1), "lot": service.LotSpec()}
        )
        assert again.lot_opened and not again.started_lot_tracking

    def test_purchases_on_one_day_link_one_lot_each(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol = _holding(db_session)
        rows = [
            _opening_row(),
            _lot("SYN-B1", "4", day, None),
            _lot("SYN-B2", "2", day, None),
        ]
        _apply(db_session, _capture(account, symbol, rows))
        _buy(db_session, account, symbol, link_lot="SYN-B1")
        _buy(db_session, account, symbol, link_lot="SYN-B2", quantity=Decimal("2"))
        assert _count(db_session, account, symbol, day) == 16
        assert _count(db_session, account, symbol, today()) == 16
        assert _cash(db_session, account) == Decimal("-152.00")


def _projection_current(session: Session, account: Account) -> None:
    """The stored holdings history equals a full re-projection from scratch,
    on every day (#639 re-check)."""
    from purser.holdings import projection

    savepoint = session.begin_nested()
    try:
        result = projection.project_account(session, account)
        assert result.changed_from is None, result
    finally:
        savepoint.rollback()


def _stored_basis(session: Session, account: Account, day: date) -> Decimal | None:
    from purser.models import HoldingsSnapshot

    newest = session.execute(
        select(func.max(HoldingsSnapshot.as_of)).where(
            HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.as_of <= day
        )
    ).scalar_one()
    return session.execute(
        select(HoldingsSnapshot.cost_basis).where(
            HoldingsSnapshot.account_id == account.id, HoldingsSnapshot.as_of == newest
        )
    ).scalar_one()


class TestStoredHistory:
    """#639 re-check: a change to a linked lot re-projects from the day the
    lot starts counting (its buy's date), not from its capture day."""

    def _linked(self, session: Session, captured: str = "4") -> tuple[Account, str, Lot]:
        from purser.models import SecurityPrice

        day, _as_of = _days()
        account, symbol = _tracked(session)
        session.add(
            SecurityPrice(
                symbol=symbol,
                price_date=today() - timedelta(days=61),
                close=Decimal("20"),
                source="manual",
            )
        )
        session.flush()
        from purser.holdings import projection

        projection.project_account(session, account)  # the close stored directly
        _apply(session, _purchase_capture(account, symbol, _lot("SYN-B1", captured, day, None)))
        _buy(session, account, symbol, link_lot="SYN-B1")
        lot = next(x for x in _live_lots(session, account, symbol) if x.acquired_on == day)
        if captured == "4":
            assert _stored_basis(session, account, day + timedelta(days=1)) == Decimal("151.0000")
        _projection_current(session, account)
        return account, symbol, lot

    def test_correcting_a_linked_lots_basis(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, _symbol, lot = self._linked(db_session)
        lots.correct_basis(
            db_session,
            lot_id=lot.id,
            basis_per_share=Decimal("30"),
            cost_basis=None,
            note=None,
            token=None,
        )
        assert _stored_basis(db_session, account, day + timedelta(days=1)) == Decimal("170.0000")
        _projection_current(db_session, account)

    def test_a_recapture_replacing_a_linked_lots_basis(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol, _lot_row = self._linked(db_session)
        _apply(
            db_session,
            _purchase_capture(
                account,
                symbol,
                _lot("SYN-B1", "4", day, "28"),
                captured_at=now(),
                basis_policy="replace",
            ),
        )
        assert _stored_basis(db_session, account, day + timedelta(days=1)) == Decimal("162.0000")
        _projection_current(db_session, account)

    def test_sales_and_reversals_before_the_capture(self, db_session: Session) -> None:
        day, _as_of = _days()
        account, symbol, lot = self._linked(db_session, captured="3")  # 1 sold before
        position = _position(db_session, account, symbol)
        sale = service.record_event(
            db_session,
            position_id=position.id,
            kind="sell",
            occurred_on=day + timedelta(days=2),
            quantity=Decimal("1"),
            price=Decimal("30"),
            proceeds_to=trade_cash.NONE,
            token=None,
            allocation=service.AllocationRequest(lots=((lot.id, Decimal("1")),)),
        )
        _projection_current(db_session, account)
        service.reverse_event(db_session, event_id=sale.id, token=None)
        _projection_current(db_session, account)
        event = service.live_buy_link(db_session, lot.id)
        service.reverse_event(db_session, event_id=event.id, token=None)
        _projection_current(db_session, account)


def test_a_split_between_the_buy_and_the_capture_is_named(db_session: Session) -> None:
    """A lot captured after a split holds post-split shares: the link is
    refused naming the split, and the remedy works."""
    day, as_of = _days()
    account, symbol = _holding(db_session)
    position = _position(db_session, account, symbol)
    service.record_split(
        db_session,
        position_id=position.id,
        occurred_on=day + timedelta(days=2),
        numerator=2,
        denominator=1,
        token=None,
    )
    rows = [
        _lot("SYN-OPEN", "20", today() - timedelta(days=60), None, plan="Opening"),
        _lot("SYN-B1", "8", day, None, plan="Plan A"),
    ]
    _apply(db_session, _capture(account, symbol, rows))
    with pytest.raises(LedgerError, match="2:1 split effective") as refused:
        _buy(db_session, account, symbol, link_lot="SYN-B1")
    assert "void_lot" in str(refused.value)
    captured = next(x for x in _live_lots(db_session, account, symbol) if x.acquired_on == day)
    lots.void_lot(db_session, lot_id=captured.id, note=None, token=None)
    _buy(db_session, account, symbol, lot=service.LotSpec())
    again = _capture(account, symbol, rows, captured_at=now())
    plan = captures.preview(db_session, again).symbols[0].plan
    assert not plan.conflicts, plan.conflicts
    assert "new_lot" not in {c.kind for c in plan.changes if c.row == 1}
    assert as_of > day
