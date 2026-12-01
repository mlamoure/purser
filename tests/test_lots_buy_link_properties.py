"""Order independence of purchases and lot captures (issue #639, decision
167; CLAUDE.md guardrail 3), as a Hypothesis property against a real
Postgres.

One true history: an opening count, possibly already tracked in lots by an
earlier capture; one to three purchases (each a buy of a plan's shares, with
or without cash leaving the account, its broker lot carrying a reference and
plan, a plan only, or neither), some sold down before the capture day by a
sale naming the purchase's lot; the broker's lot list as of a day (complete,
or partial with the count the broker showed before it); sales afterwards
drawing on the lots first in, first out; a re-capture of the same list. It is
recorded twice, on two accounts holding the same symbol: once in a random
order (buys before or after the capture they belong to, the broker's count
anywhere, a buy reversed and recorded again), once with every buy first. A
buy recorded after the capture that adopted its lot links that lot (as the
docs tell an agent to); one recorded before it opens a lot the capture meets
halfway; a sale before the capture day is recorded right after its buy, as a
person enters a statement. Whatever the order:

- every write is accepted (no refusal, no capture conflict);
- on EVERY day of the window: the share count, the account's cash, its
  reported balance (cash plus the holdings' value, the account's part of net
  worth), the lots' basis (within the cents a per-share figure rounds to),
  the shares of unknown basis and the unallocated shares;
- the live lots are the same (acquisition date, remaining shares, reference
  and plan), each purchase is one lot, and the lot invariants hold;
- every disposition is the same: date, shares, term, and its basis and
  realized gain (within that rounding);
- the purchases' cash posted once each: the live trade-cash rows are the
  funded buys', and postings per transaction sum to zero;
- the safety nets hold on the random order: an agent's retry of any purchase
  is refused as ``possible_duplicate``, and reversing any count between the
  first purchase and the capture day is refused or changes no share count
  (with the absorption check removed, it would double count a linked buy).

What stays order-dependent by design is not generated: a sale between a
purchase and the capture day recorded BEFORE the purchase was linked is
never re-allocated by itself (the link names it, or is refused naming it).

Decimal quantities and money only; synthetic symbols, prices, references.
"""

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from hypothesis import HealthCheck, event, given, note, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from purser import balances, db, ledger, networth
from purser.core import lots as core_lots
from purser.holdings import captures, lots, service
from purser.holdings import cash as trade_cash
from purser.ledger import LedgerError
from purser.models import Lot, LotDisposition, PositionEvent, Posting, SecurityPrice, Transaction
from tests.conftest import now, today

_SETTINGS = settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class Purchase:
    day: date
    quantity: Decimal
    price: Decimal
    fees: Decimal | None
    funded: bool
    settle_days: int  # 0: the cash posts on the trade date
    ref: str | None
    plan: str | None
    buy_knows: bool  # the buy was recorded with the broker's reference and plan
    row_basis: bool  # the broker's row shows the per-share basis
    sold: Decimal  # shares sold from this lot before the capture day
    sold_on: date | None

    @property
    def cost(self) -> Decimal:
        return Decimal(self.quantity * self.price + (self.fees or 0)).quantize(Decimal("0.0001"))

    @property
    def per_share(self) -> Decimal:
        return (self.cost / self.quantity).quantize(Decimal("0.000001"))

    @property
    def captured(self) -> Decimal:
        return self.quantity - self.sold


@dataclass(frozen=True)
class Scenario:
    opening: Decimal
    tracked: bool  # an earlier capture already holds the opening shares in lots
    purchases: tuple[Purchase, ...]
    as_of: date
    complete: bool
    recount: date | None
    sales: tuple[tuple[date, Decimal], ...]  # after the capture day, first in first out
    order: tuple[tuple[str, int], ...]  # the random recording order

    def held_on(self, day: date) -> Decimal:
        """The true share count at the end of ``day`` (before the capture)."""
        out = self.opening
        for p in self.purchases:
            if p.day <= day:
                out += p.quantity
            if p.sold_on is not None and p.sold_on <= day:
                out -= p.sold
        return out


_quantity = st.decimals(min_value=Decimal("2"), max_value=Decimal("40"), places=3)
_OPENING_DAYS = (60, 55)  # the opening lots' acquisition, days ago


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    as_of = today() - timedelta(days=20)
    n = draw(st.integers(min_value=1, max_value=3))
    # A broker count before the capture day sits strictly between the last
    # purchase and as_of; a partial capture needs one.
    counted = draw(st.booleans())
    complete = not counted or draw(st.booleans())
    offsets = draw(
        st.lists(
            st.integers(min_value=2 if counted else 0, max_value=12),
            min_size=n,
            max_size=n,
            unique=True,
        )
    )
    days = [as_of - timedelta(days=offset) for offset in sorted(offsets, reverse=True)]
    recount: date | None = None
    if counted:
        room = (as_of - days[-1]).days
        recount = days[-1] + timedelta(days=draw(st.integers(min_value=1, max_value=room - 1)))
    # A sale before the capture day falls before the broker's count, if there
    # is one: the count is that day's end, so a sale recorded after it on the
    # same day would come off twice (#401), and one after it of a purchase
    # recorded only after a complete capture is an unexplained decrease there.
    last_sale = (recount if recount is not None else as_of) - timedelta(days=1)
    purchases = []
    for i, day in enumerate(days):
        labelled = draw(st.sampled_from(["both", "plan", "neither"]))
        funded = draw(st.booleans())
        quantity = draw(_quantity)
        sold = Decimal(0)
        sold_on = None
        if day <= last_sale and draw(st.booleans()):
            sold = (quantity * Decimal(draw(st.integers(1, 4))) / 10).quantize(Decimal("0.001"))
            sold_on = day + timedelta(days=draw(st.integers(0, (last_sale - day).days)))
        purchases.append(
            Purchase(
                day=day,
                quantity=quantity,
                price=draw(st.decimals(min_value=Decimal("1"), max_value=Decimal("90"), places=2)),
                fees=draw(st.none() | st.decimals(min_value=0, max_value=Decimal("3"), places=2)),
                funded=funded,
                settle_days=draw(st.sampled_from([0, 0, 2])) if funded else 0,
                ref=f"SYN-{i}" if labelled == "both" else None,
                plan=None if labelled == "neither" else "Plan A",
                buy_knows=labelled == "both" and draw(st.booleans()),
                row_basis=draw(st.booleans()),
                sold=sold,
                sold_on=sold_on,
            )
        )
    opening = draw(st.decimals(min_value=Decimal("4"), max_value=Decimal("30"), places=1))
    in_lots = sum((p.captured for p in purchases), Decimal(0))
    sales = tuple(
        sorted(
            (
                as_of + timedelta(days=draw(st.integers(min_value=1, max_value=15))),
                (in_lots * Decimal(share) / 10).quantize(Decimal("0.001")),
            )
            for share in draw(st.lists(st.integers(min_value=1, max_value=4), max_size=2))
        )
    )
    items = [("capture", 0)] + [("buy", k) for k in range(n)]
    if recount is not None:
        items.append(("recount", 0))
    order = list(draw(st.permutations(items)))
    if not complete:
        # A partial capture never recounts: the broker's count comes first.
        order.remove(("recount", 0))
        order.insert(order.index(("capture", 0)), ("recount", 0))
    if recount is not None:
        # A buy recorded after the broker's count but before the capture opens
        # a lot of every share bought, while that count already left out the
        # sold ones: the lots would exceed the count (an existing invariant).
        # Such a buy comes before the count, or links after the capture.
        for k, p in enumerate(purchases):
            at = order.index(("buy", k))
            if p.sold and order.index(("recount", 0)) < at < order.index(("capture", 0)):
                order.remove(("buy", k))
                order.insert(order.index(("recount", 0)), ("buy", k))
    unsold = [k for k, p in enumerate(purchases) if p.sold == 0]
    if unsold and draw(st.integers(0, 2)) != 0:
        # A reversal never strands a sale: only a purchase not sold down.
        k = draw(st.sampled_from(unsold))
        after = order.index(("buy", k))
        order.insert(draw(st.integers(min_value=after + 1, max_value=len(order))), ("reverse", k))
    return Scenario(
        opening,
        draw(st.booleans()),
        tuple(purchases),
        as_of,
        complete,
        recount,
        sales,
        tuple(order),
    )


def _canonical(s: Scenario) -> tuple[tuple[str, int], ...]:
    """Every buy first, then the broker's count, then the capture."""
    buys = tuple(("buy", k) for k in range(len(s.purchases)))
    return buys + ((("recount", 0),) if s.recount is not None else ()) + (("capture", 0),)


def _opening_rows(s: Scenario) -> list[captures.LotIn]:
    """The opening shares as two broker lots."""
    first = (s.opening / 2).quantize(Decimal("0.1"))
    return [
        captures.LotIn(
            acquired_on=today() - timedelta(days=_OPENING_DAYS[0]),
            quantity=first,
            external_ref="SYN-OPEN-0",
            basis_per_share=Decimal("5"),
            acquisition="buy",
        ),
        captures.LotIn(
            acquired_on=today() - timedelta(days=_OPENING_DAYS[1]),
            quantity=s.opening - first,
            external_ref="SYN-OPEN-1",
            basis_per_share=Decimal("6"),
            acquisition="buy",
        ),
    ]


class Recorder:
    """Records the scenario's facts on one account in a given order."""

    def __init__(self, session: Session, s: Scenario, symbol: str) -> None:
        self.session = session
        self.s = s
        self.symbol = symbol
        self.account = ledger.create_account(
            session,
            name="Plan",
            type_="brokerage",
            path=f"assets.prop_{uuid.uuid4().hex[:10]}",
            actor_token_id=None,
        )
        ledger.update_account(
            session, account_id=self.account.id, holdings_source="manual", actor_token_id=None
        )
        service.record_position(
            session,
            account_ref=str(self.account.id),
            symbol=symbol,
            quantity=s.opening,
            as_of=today() - timedelta(days=60),
            token=None,
        )
        self.position = service.open_position(session, self.account.id, symbol)
        assert self.position is not None
        if s.tracked:
            self._capture(
                now() - timedelta(minutes=50), _opening_rows(s), today() - timedelta(days=45)
            )
        self.captured = False
        self.corrected = False  # purchase 0's basis corrected by hand
        self.adopted: set[int] = set()  # purchases whose lot the capture adopted
        self.live: dict[int, uuid.UUID] = {}  # purchase -> its standing buy event

    def run(self, order: tuple[tuple[str, int], ...]) -> None:
        for kind, k in order:
            self.projection_current()
            note(f"{self.account.path}: {kind} {k}")
            if kind == "recount":
                assert self.s.recount is not None
                service.record_position(
                    self.session,
                    account_ref=str(self.account.id),
                    symbol=self.symbol,
                    quantity=self.s.held_on(self.s.recount),
                    as_of=self.s.recount,
                    token=None,
                )
            elif kind == "capture":
                self._capture(now() - timedelta(minutes=30), self._rows(), self.s.as_of)
                self.adopted = {i for i in range(len(self.s.purchases)) if i not in self.live}
                self.captured = True
            elif kind == "buy":
                self._buy(k)
            else:
                reversed_id = self.live.pop(k)
                service.reverse_event(self.session, event_id=reversed_id, token=None)
                event("reversed and recorded again")
                # The correction takes the reversed buy's place in its day
                # (decision 93), as the docs say to record one.
                self._buy(k, replaces=reversed_id)
        self.projection_current()
        first = self.s.purchases[0]
        if first.sold == 0:
            # A basis corrected by hand re-projects from where the lot counts.
            lots.correct_basis(
                self.session,
                lot_id=self.lot_of(0),
                basis_per_share=first.per_share + Decimal("1"),
                cost_basis=None,
                note=None,
                token=None,
            )
            self.corrected = True
            self.projection_current()
        for day, quantity in self.s.sales:
            service.record_event(
                self.session,
                position_id=self.position.id,
                kind="sell",
                occurred_on=day,
                quantity=quantity,
                price=Decimal("12.34"),
                token=None,
                allocation=service.AllocationRequest(method="fifo"),
            )
        self.projection_current()
        self._capture(now() - timedelta(minutes=5), self._rows(), self.s.as_of)  # read again
        self.projection_current()

    def projection_current(self) -> None:
        """The stored holdings history equals a full re-projection from
        scratch on every day (#639 re-check)."""
        from purser.holdings import projection

        savepoint = self.session.begin_nested()
        try:
            result = projection.project_account(self.session, self.account)
            assert result.changed_from is None, ("stored history is stale", result)
        finally:
            savepoint.rollback()

    def _rows(self) -> list[captures.LotIn]:
        rows = [
            captures.LotIn(
                acquired_on=p.day,
                quantity=p.captured,
                external_ref=p.ref,
                plan=p.plan,
                basis_per_share=(
                    p.per_share + (Decimal("1") if k == 0 and self.corrected else 0)
                    if p.row_basis
                    else None
                ),
                acquisition="plan_purchase",
            )
            for k, p in enumerate(self.s.purchases)
        ]
        if self.s.complete:
            rows.extend(
                _opening_rows(self.s)
                if self.s.tracked
                else [
                    captures.LotIn(
                        acquired_on=today() - timedelta(days=60),
                        quantity=self.s.opening,
                        external_ref="SYN-OPEN",
                        basis_per_share=Decimal("5"),
                        acquisition="buy",
                    )
                ]
            )
        return rows

    def _capture(self, captured_at, rows: list[captures.LotIn], as_of: date) -> None:  # type: ignore[no-untyped-def]
        capture = captures.LotCaptureIn(
            account=str(self.account.id),
            as_of=as_of,
            captured_at=captured_at,
            completeness="complete" if self.s.complete or as_of != self.s.as_of else "partial",
            positions=(captures.SymbolIn(symbol=self.symbol, lots=tuple(rows)),),
        )
        preview = captures.preview(self.session, capture)
        conflicts = [c for p in preview.symbols for c in p.plan.conflicts]
        assert not conflicts, conflicts
        captures.commit(self.session, capture, expect_hash=preview.plan_hash, token=None)

    def lot_of(self, k: int) -> uuid.UUID:
        p = self.s.purchases[k]
        return self.session.execute(
            select(Lot.id).where(
                Lot.position_id == self.position.id,
                Lot.acquired_on == p.day,
                Lot.voided_at.is_(None),
            )
        ).scalar_one()

    def _buy(self, k: int, replaces: uuid.UUID | None = None) -> None:
        p = self.s.purchases[k]
        link = self.captured and k in self.adopted
        recorded = service.record_event(
            self.session,
            position_id=self.position.id,
            kind="buy",
            occurred_on=p.day,
            quantity=p.quantity,
            price=p.price,
            fees=p.fees,
            funded_from=trade_cash.CASH if p.funded else trade_cash.NONE,
            settle_on=p.day + timedelta(days=p.settle_days) if p.funded else None,
            token=None,
            replaces=replaces,
            link_lot=str(self.lot_of(k)) if link else None,
            lot=None
            if link
            else service.LotSpec(
                acquisition="plan_purchase",
                external_ref=p.ref if p.buy_knows else None,
                plan=p.plan if p.buy_knows else None,
            ),
        )
        self.live[k] = recorded.id
        event("linked buy" if link else "buy opening a lot")
        if p.day == self.s.as_of:
            event(f"buy on the capture day ({'linked' if link else 'opening'})")
        if p.sold:
            # Sold down before the capture day, entered with its buy.
            service.record_event(
                self.session,
                position_id=self.position.id,
                kind="sell",
                occurred_on=p.sold_on,  # type: ignore[arg-type]
                quantity=p.sold,
                price=Decimal("31.5"),
                token=None,
                allocation=service.AllocationRequest(lots=((self.lot_of(k), p.sold),)),
            )
            event(f"sale before the capture day ({'linked' if link else 'opened'} lot)")

    # -- the safety nets ---------------------------------------------------

    def retries_are_refused(self) -> None:
        for k, p in enumerate(self.s.purchases):
            with self.session.begin_nested() as savepoint:
                try:
                    service.record_event(
                        self.session,
                        position_id=self.position.id,
                        kind="buy",
                        occurred_on=p.day,
                        quantity=p.quantity,
                        price=p.price,
                        fees=p.fees,
                        token=None,
                        lot=service.LotSpec(acquisition="plan_purchase"),
                    )
                except service.BuyLinkConflict as exc:
                    assert exc.code == "possible_duplicate", exc
                else:
                    raise AssertionError(f"a retry of purchase {k} was recorded")
                finally:
                    savepoint.rollback()

    def count_reversals_change_nothing(self) -> None:
        first = min(p.day for p in self.s.purchases)
        counts = [
            e.id
            for e in self.session.execute(
                select(PositionEvent).where(
                    PositionEvent.position_id == self.position.id,
                    PositionEvent.kind == "set_quantity",
                    PositionEvent.reverses_id.is_(None),
                    PositionEvent.occurred_on >= first,
                    PositionEvent.occurred_on <= self.s.as_of,
                )
            ).scalars()
        ]
        before = self.shares()
        for event_id in counts:
            savepoint = self.session.begin_nested()
            try:
                service.reverse_event(self.session, event_id=event_id, token=None)
            except LedgerError:
                event("count reversal refused")
            else:
                assert self.shares() == before, "reversing a count changed the shares"
            finally:
                savepoint.rollback()

    # -- what the property compares --------------------------------------

    def days(self) -> list[date]:
        start = today() - timedelta(days=61)
        return [start + timedelta(days=i) for i in range(62)]

    def shares(self) -> list[Decimal]:
        return [service.quantity_on(self.session, self.position, d) for d in self.days()]

    def cash(self) -> list[Decimal]:
        return [balances.balance_asof(self.session, self.account.id, d) for d in self.days()]

    def reported(self) -> list[Decimal]:
        return [networth.account_balance_at(self.session, self.account, d)[0] for d in self.days()]

    def live_lots(self) -> list[tuple]:
        page = lots.list_lots(self.session, self.position.id, status="all", limit=200)
        return sorted(
            (v.lot.acquired_on, v.remaining, v.lot.external_ref, v.lot.plan)
            for v in page.lots
            if v.status in ("open", "closed")
        )

    def basis(self) -> list[core_lots.Basis]:
        facts, book = service._facts_and_book(self.session, self.position)
        core_lots.check(facts, book)  # the lot invariants hold
        return [
            core_lots.position_basis(book, d, service.quantity_on(self.session, self.position, d))
            for d in self.days()
        ]

    def dispositions(self) -> list[tuple]:
        _facts, book = service._facts_and_book(self.session, self.position)
        live = {(d.event_id, d.lot_id) for d in book.disposals}
        rows = self.session.execute(
            select(LotDisposition).where(LotDisposition.position_id == self.position.id)
        ).scalars()
        return sorted(
            (r.disposed_on, r.quantity, r.term, r.proceeds, r.cost_basis, r.realized_gain)
            for r in rows
            if (r.event_id, r.lot_id) in live
        )

    def trade_cash(self) -> Counter[tuple[date, Decimal]]:
        """The live trade-cash rows on the account: (date, amount)."""
        events = list(
            self.session.execute(
                select(PositionEvent).where(PositionEvent.position_id == self.position.id)
            ).scalars()
        )
        reversed_ = {e.reverses_id for e in events if e.reverses_id is not None}
        out: Counter[tuple[date, Decimal]] = Counter()
        for e in events:
            if e.reverses_id is None and e.id not in reversed_ and e.transaction_id is not None:
                row = ledger.get_transaction(self.session, e.transaction_id)
                tx = trade_cash.live_cash(self.session, row)
                leg = next(p for p in tx.postings if p.account_id == self.account.id)
                out[(tx.date, Decimal(leg.amount))] += 1
        return out

    def postings_balance(self) -> None:
        touching = select(Posting.transaction_id).where(Posting.account_id == self.account.id)
        for tx in self.session.execute(
            select(Transaction).where(Transaction.id.in_(touching))
        ).scalars():
            if tx.status in ("pending", "posted"):
                assert sum((Decimal(p.amount) for p in tx.postings), Decimal(0)) == 0, tx.id


@_SETTINGS
@given(scenarios())
def test_purchases_and_captures_agree_in_any_order(migrated_engine: Engine, s: Scenario) -> None:
    note(repr(s))
    event("complete" if s.complete else "partial")
    event("tracked in lots before" if s.tracked else "simple before")
    if s.recount is not None:
        event("broker count before the capture day")
    if s.sales:
        event("sales after the capture")
    with db.get_sessionmaker()() as session:
        symbol = f"Q{uuid.uuid4().hex[:8].upper()}"
        session.add(
            SecurityPrice(
                symbol=symbol,
                price_date=today() - timedelta(days=61),
                close=Decimal("20"),
                source="manual",
            )
        )
        session.flush()
        shuffled = Recorder(session, s, symbol)
        shuffled.run(s.order)
        first = Recorder(session, s, symbol)
        first.run(_canonical(s))
        balances.recompute_running(session)

        assert shuffled.shares() == first.shares()
        assert shuffled.cash() == first.cash()
        assert shuffled.reported() == first.reported()
        assert shuffled.live_lots() == first.live_lots()
        purchases_on = Counter(p.day for p in s.purchases)
        lots_on = Counter(day for day, *_ in shuffled.live_lots())
        assert all(lots_on[d] == n for d, n in purchases_on.items())  # one lot each
        tolerance = sum((core_lots.basis_tolerance(p.quantity) for p in s.purchases), Decimal(0))
        for day, a, b in zip(shuffled.days(), shuffled.basis(), first.basis(), strict=True):
            assert abs(a.known - b.known) <= tolerance, (day, a, b)
            assert (a.unknown_quantity, a.unallocated, a.lots_quantity) == (
                b.unknown_quantity,
                b.unallocated,
                b.lots_quantity,
            ), (day, a, b)
        mine, theirs = shuffled.dispositions(), first.dispositions()
        assert [d[:4] for d in mine] == [d[:4] for d in theirs]
        for a, b in zip(mine, theirs, strict=True):
            for x, y in ((a[4], b[4]), (a[5], b[5])):
                assert (x is None) == (y is None), (a, b)
                if x is not None and y is not None:
                    assert abs(Decimal(x) - Decimal(y)) <= _CENT, (a, b)
        funded = Counter(
            (
                p.day + timedelta(days=p.settle_days),
                -trade_cash.cash_amount("buy", p.quantity, p.price, p.fees),
            )
            for p in s.purchases
            if p.funded
        )
        for recorder in (shuffled, first):
            bought = Counter({k: v for k, v in recorder.trade_cash().items() if k[1] < 0})
            assert bought == funded
            recorder.postings_balance()
        shuffled.retries_are_refused()
        shuffled.count_reversals_change_nothing()
        session.rollback()
