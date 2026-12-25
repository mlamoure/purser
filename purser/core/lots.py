"""Pure lot accounting for positions, hand-tracked or held by a feed account
(DESIGN section 8, issue #393, decisions 107 and 327). No I/O: part of the
mypy --strict core. The service (``purser.holdings.lots``) loads the facts and
persists what these functions decide.

A position's share count is the history of its events
(``core.holdings.quantity_timeline``), or the feed's holdings on an account
the feed counts (``purser.holdings.held``). Lots are a sub-ledger beside it:

- A lot is opened by one event (a buy with a lot, a vest) and counts from that
  event's day, or it is ADOPTED from a capture and counts from the end of the
  capture's as-of day (shares disposed of that day are already out of the
  broker's figure, so only a later day may draw on it).
- A lot's remaining quantity is its quantity less its live dispositions. A
  disposition is live while its event is effective, or, for a closed lot a
  broker's capture reported, while it is not voided; a lot is live while its
  opening event is (voided lots are never loaded).
- The coverage invariant (``check``): on every day the events are the count,
  the position holds at least what its counted lots have left; the difference
  is the UNALLOCATED remainder, derived and never stored. On a day the feed is
  the count the lots may hold more, which reads show (``over_count``). Every
  lot stays at or above zero.
- Once a lot can be drawn on, every sell or transfer_out is fully allocated
  (to lots, and to the unallocated remainder only by name).
- A position that tracks lots on a day takes its basis from them: the sum of
  the counted lots' remaining basis, unknown (None) when any of them has no
  basis or shares sit outside every lot. The running average-cost basis is
  never shown as a lot's cost.
- A split (issue #624) takes effect at the start of its day: the remaining
  shares of every lot counted the day before become numerator/denominator
  shares, each lot keeping its remaining basis (so its basis per share is
  divided by the ratio), its acquisition date and its term. The new counts
  are apportioned by largest remainder from the rounded total, so the lots
  of a fully allocated position still hold exactly what it holds. A lot's
  ``quantity`` and ``basis_per_share`` stay as acquired; every count drawn
  from it (remaining, available, a disposal) is in the shares of its day.

Arithmetic runs in the 60-digit context of ``core.holdings``.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Any
from uuid import UUID

from purser.core import holdings as core

FIFO = "fifo"
LIFO = "lifo"
HIFO = "hifo"
SPECIFIC = "specific"
METHODS = (FIFO, LIFO, HIFO, SPECIFIC)
SELECTION_METHODS = (FIFO, LIFO, HIFO)

ACQUISITIONS = (
    "buy",
    "rsu_vest",
    "plan_purchase",
    "espp_purchase",
    "transfer_in",
    "drip",
    "gift",
    "unknown",
)

UNALLOCATED = "unallocated"
_PRECISION = 60
CENT = Decimal("0.01")
# Units of a split's rounding (``core.SPLIT_QUANT``, six places, decision
# 239): a split's lots are apportioned in millionths, as they always were.
SPLIT_UNITS = 10**6  # 1 / core.SPLIT_QUANT


class LotError(ValueError):
    """A lot history that breaks an invariant. ``code`` names the rule,
    ``on`` the first day it breaks (when it is a day's)."""

    def __init__(self, code: str, message: str, on: date | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.on = on


@dataclass(frozen=True)
class LotFact:
    """One lot as the invariants read it."""

    id: UUID
    acquired_on: date
    effective_on: date
    quantity: Decimal
    cost_basis: Decimal | None
    basis_per_share: Decimal | None
    ordinal: int
    adopted: bool  # from a capture: counts from the END of effective_on
    opened_by: UUID | None = None  # the opening event; None when adopted
    # A captured lot a standing buy is the purchase of (decision 167).
    purchase: "Purchased | None" = None

    def counted_on(self, day: date) -> bool:
        """Whether the lot is part of the position at the end of ``day``."""
        return day >= self.effective_on

    def disposable_on(self, day: date) -> bool:
        """Whether an event dated ``day`` may draw on the lot."""
        return day > self.effective_on if self.adopted else day >= self.effective_on


@dataclass(frozen=True)
class Purchased:
    """What a captured lot a standing buy links carries (``as_purchase``,
    decision 167): the capture's day and figures, and the buy's shares and
    cost (``bought_cost`` only when it is the lot's basis per share)."""

    captured_on: date
    captured_quantity: Decimal
    captured_cost_basis: Decimal | None
    bought: Decimal
    bought_cost: Decimal | None

    def drawn_before(self, lot_id: UUID, disposals: Iterable["Disposal"]) -> Decimal:
        """The shares disposals dated on or before the capture day drew on the
        lot: the capture's figure already left them out."""
        return sum(
            (d.quantity for d in disposals if d.lot_id == lot_id and d.on <= self.captured_on),
            Decimal(0),
        )


@dataclass(frozen=True)
class Disposal:
    """Shares of one lot (``lot_id``) or of the unallocated remainder
    (``lot_id`` None) leaving with one event."""

    event_id: UUID | None  # None: a closed lot a capture recorded (decision 366)
    lot_id: UUID | None
    on: date
    quantity: Decimal
    cost_basis: Decimal | None = None
    id: UUID | None = None  # the stored row's; liveness is keyed on it
    voided: bool = False  # a closed lot voided (a capture's row only)


@dataclass(frozen=True)
class SplitFact:
    """A split of the position (``core.holdings.SPLIT``): at the start of
    ``on`` every share becomes numerator/denominator shares."""

    on: date
    numerator: int
    denominator: int

    @property
    def ratio(self) -> Fraction:
        return Fraction(self.numerator, self.denominator)


@dataclass(frozen=True)
class Book:
    """A position's LIVE lots and dispositions (``live`` filters them), and
    its effective splits. It implements ``core.holdings.LotBasis`` for the
    projection."""

    lots: tuple[LotFact, ...]
    disposals: tuple[Disposal, ...] = ()
    splits: tuple[SplitFact, ...] = ()
    _by_lot: Mapping[UUID, tuple[Disposal, ...]] = field(
        default_factory=dict, compare=False, repr=False
    )
    # With splits: each lot's remaining shares after each day that changed
    # them, (day, remaining) in date order (``_walk``).
    _steps: Mapping[UUID, tuple[tuple[date, Decimal], ...]] = field(
        default_factory=dict, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        if any(lot.purchase is not None for lot in self.lots):
            object.__setattr__(
                self,
                "lots",
                tuple(
                    _counted_purchase(lot, lot.purchase.drawn_before(lot.id, self.disposals))
                    if lot.purchase is not None
                    else lot
                    for lot in self.lots
                ),
            )
        grouped: dict[UUID, list[Disposal]] = defaultdict(list)
        for d in self.disposals:
            if d.lot_id is not None:
                grouped[d.lot_id].append(d)
        object.__setattr__(self, "_by_lot", {k: tuple(v) for k, v in grouped.items()})
        object.__setattr__(
            self, "splits", tuple(sorted(self.splits, key=lambda sp: (sp.on, sp.ratio)))
        )
        if self.splits:
            object.__setattr__(self, "_steps", self._walk())

    def _walk(self) -> dict[UUID, tuple[tuple[date, Decimal], ...]]:
        """Every lot's remaining shares day by day, splits included. On a
        split's day, first (it takes effect at the start of the day) the
        lots counted the day before are split together — their exact new
        counts floored to six places, and the millionths left to reach the
        rounded total (``core.holdings.split_quantity`` of their sum) go one
        each to the largest remainders, so their sum is that total — then
        the day's dispositions leave."""
        remaining = {lot.id: lot.quantity for lot in self.lots}
        steps: dict[UUID, list[tuple[date, Decimal]]] = {lot.id: [] for lot in self.lots}
        by_day: dict[date, list[Disposal]] = defaultdict(list)
        for d in self.disposals:
            if d.lot_id is not None and d.lot_id in remaining:
                by_day[d.on].append(d)
        split_days = {sp.on: sp for sp in self.splits}
        with localcontext() as ctx:
            ctx.prec = _PRECISION
            for day in sorted(set(by_day) | set(split_days)):
                split = split_days.get(day)
                if split is not None:
                    before = [
                        lot
                        for lot in self.lots
                        if lot.effective_on < day and remaining[lot.id] != 0
                    ]
                    for lot_id, after in _split_apportioned(
                        [(lot.id, remaining[lot.id]) for lot in before], split
                    ).items():
                        remaining[lot_id] = after
                        steps[lot_id].append((day, after))
                for d in by_day.get(day, []):
                    assert d.lot_id is not None
                    remaining[d.lot_id] -= d.quantity
                    steps[d.lot_id].append((day, remaining[d.lot_id]))
        return {k: tuple(v) for k, v in steps.items()}

    @property
    def tracked(self) -> bool:
        return bool(self.lots)

    def lot(self, lot_id: UUID) -> LotFact | None:
        return next((lot for lot in self.lots if lot.id == lot_id), None)

    def of(self, lot_id: UUID) -> tuple[Disposal, ...]:
        return self._by_lot.get(lot_id, ())

    def remaining(self, lot: LotFact, day: date | None = None) -> Decimal:
        """What the lot has left at the end of ``day`` (after every live
        disposition and split when ``day`` is None), in that day's shares."""
        steps = self._steps.get(lot.id)
        if steps is None:
            out = lot.quantity
            for d in self.of(lot.id):
                if day is None or d.on <= day:
                    out -= d.quantity
            return out
        out = lot.quantity
        for on, left in steps:
            if day is not None and on > day:
                break
            out = left
        return out

    def factor(self, lot: LotFact, day: date | None = None) -> Fraction:
        """How many of ``day``'s shares one share of the lot as acquired has
        become: the product of the ratios of the splits after it took effect
        and by ``day`` (every split when ``day`` is None)."""
        out = Fraction(1)
        for sp in self.splits:
            if sp.on > lot.effective_on and (day is None or sp.on <= day):
                out *= sp.ratio
        return out

    def acquired_factor(self, lot: LotFact) -> Fraction:
        """How many of the lot's own shares one share as traded on its
        acquisition day became: the splits after ``acquired_on`` that took
        effect by ``effective_on`` (a lot opened or captured after a split
        holds post-split shares at a post-split cost, #1344)."""
        out = Fraction(1)
        for sp in self.splits:
            if lot.acquired_on < sp.on <= lot.effective_on:
                out *= sp.ratio
        return out

    def per_share(self, lot: LotFact, day: date | None = None) -> Decimal | None:
        """The lot's basis per share in ``day``'s shares: as acquired,
        divided by the ratio of every split since (six places, half to
        even, ``core.SPLIT_QUANT``). None when the basis is unknown."""
        if lot.basis_per_share is None:
            return None
        factor = self.factor(lot, day)
        if factor == 1:
            return lot.basis_per_share
        return core.round_fraction(Fraction(lot.basis_per_share) / factor, core.SPLIT_QUANT)

    def remaining_basis(self, lot: LotFact, day: date | None = None) -> Decimal | None:
        """The lot's cost basis less its dispositions' basis: conserved by
        construction (the disposition that empties a lot takes the remainder).
        None when the lot's basis is unknown. A split moves no basis."""
        if lot.cost_basis is None:
            return None
        out = lot.cost_basis
        for d in self.of(lot.id):
            if day is None or d.on <= day:
                if d.cost_basis is None:
                    return None
                out -= d.cost_basis
        return out

    def first_disposable(self) -> date | None:
        """The first day an event may draw on a lot."""
        days = [
            lot.effective_on if not lot.adopted else _next_day(lot.effective_on)
            for lot in self.lots
        ]
        return min(days) if days else None

    def first_counted(self) -> date | None:
        days = [lot.effective_on for lot in self.lots]
        return min(days) if days else None

    def counted(self, day: date) -> list[LotFact]:
        return [lot for lot in self.lots if lot.counted_on(day)]

    def covered(self, day: date) -> Decimal:
        """Shares the counted lots hold at the end of ``day``."""
        return sum((self.remaining(lot, day) for lot in self.counted(day)), Decimal(0))

    # core.holdings.LotBasis
    def change_dates(self) -> Iterable[date]:
        return sorted(
            {lot.effective_on for lot in self.lots}
            | {d.on for d in self.disposals}
            | {sp.on for sp in self.splits}
        )

    def basis_on(self, day: date, quantity: Decimal, average: Decimal | None) -> Decimal | None:
        counted = self.counted(day)
        if not counted:
            return average
        return position_basis(self, day, quantity).basis


def _split_apportioned(
    remaining: Sequence[tuple[UUID, Decimal]], split: SplitFact
) -> dict[UUID, Decimal]:
    """The lots' counts after ``split`` (``Book._walk``). Lots holding
    shares share the rounded total by largest remainder (ties to the earlier
    lot); a lot below zero (an overdrawn history ``check`` will refuse) is
    split on its own."""
    out: dict[UUID, Decimal] = {}
    held = [(lot_id, left) for lot_id, left in remaining if left > 0]
    for lot_id, left in remaining:
        if left < 0:
            out[lot_id] = core.split_quantity(left, split.numerator, split.denominator)
    if not held:
        return out
    scale = SPLIT_UNITS
    exact = [Fraction(left) * split.ratio * scale for _id, left in held]
    total = int(
        core.split_quantity(
            sum((left for _id, left in held), Decimal(0)), split.numerator, split.denominator
        )
        * scale
    )
    floors = [int(x) for x in exact]  # toward zero: every part is positive
    left_over = total - sum(floors)
    order = sorted(range(len(exact)), key=lambda i: (-(exact[i] - floors[i]), i))
    for i in order[: max(left_over, 0)]:
        floors[i] += 1
    for (lot_id, _left), units in zip(held, floors, strict=True):
        out[lot_id] = (Decimal(units) / scale).quantize(core.QUANTITY_QUANT)
    return out


@dataclass(frozen=True)
class Basis:
    """A lot-tracked position's basis on a day: ``known`` sums the counted
    lots' remaining basis where known; ``unknown_quantity`` is held in lots
    with no basis; ``unallocated`` outside every lot. ``basis`` is the total,
    or None unless every share has a known basis."""

    known: Decimal
    unknown_quantity: Decimal
    unallocated: Decimal
    lots_quantity: Decimal
    # Lots holding more than the count (#1324, decision 365): a feed whose
    # count fell before the broker's closed lots are captured.
    over_count: Decimal = Decimal(0)

    @property
    def basis(self) -> Decimal | None:
        if self.unknown_quantity != 0 or self.unallocated != 0 or self.over_count != 0:
            return None
        return self.known


def position_basis(book: Book, day: date, quantity: Decimal) -> Basis:
    known = Decimal(0)
    unknown = Decimal(0)
    in_lots = Decimal(0)
    for lot in book.counted(day):
        left = book.remaining(lot, day)
        if left == 0:
            continue
        in_lots += left
        basis = book.remaining_basis(lot, day)
        if basis is None:
            unknown += left
        else:
            known += basis
    return Basis(
        known=core.money(known),
        unknown_quantity=unknown,
        unallocated=max(quantity - in_lots, Decimal(0)),
        lots_quantity=in_lots,
        over_count=max(in_lots - quantity, Decimal(0)),
    )


_BASIS_MATCH = Decimal("0.0000005")  # as_purchase: half a millionth per share


def _next_day(day: date) -> date:
    return date.fromordinal(day.toordinal() + 1)


def as_purchase(lot: LotFact, buy: core.Event) -> LotFact:
    """An adopted lot as the timeline counts it while a standing buy is its
    purchase (decision 167): from the buy's date, as a lot that event opened
    would (drawable that day), at the lot's basis per share. It holds what
    the capture counted plus what disposals dated on or before the capture
    day drew on it (the capture's figure already left those out), at most
    the shares bought (``check``); ``Book`` works that count out from its
    disposals (``_counted_purchase``). Derived at read time: the stored lot
    keeps its capture day, quantity and single origin."""
    bought_cost: Decimal | None = None
    if buy.price is not None and lot.basis_per_share is not None and buy.quantity > 0:
        with localcontext() as ctx:
            ctx.prec = _PRECISION
            cost = core.money(buy.quantity * buy.price + (buy.fees or Decimal(0)))
            # Scale-independent (#1211): the cost per share within half a
            # millionth of the lot's basis per share, the coarsest scale a
            # basis was ever stored at (six places), at any quantity.
            if abs(cost / buy.quantity - lot.basis_per_share) <= _BASIS_MATCH:
                bought_cost = cost
    return replace(
        lot,
        effective_on=buy.occurred_on,
        adopted=False,
        purchase=Purchased(
            captured_on=lot.effective_on,
            captured_quantity=lot.quantity,
            captured_cost_basis=lot.cost_basis,
            bought=buy.quantity,
            bought_cost=bought_cost,
        ),
    )


def _counted_purchase(lot: LotFact, drawn_before: Decimal) -> LotFact:
    """A linked lot's count from its buy's date: the capture's figure plus
    the shares drawn on it on or before the capture day; its total basis is
    the buy's cost when that count is every share bought (and the cost is the
    lot's per-share basis), else the capture's total scaled to the count."""
    purchase = lot.purchase
    assert purchase is not None
    quantity = purchase.captured_quantity + drawn_before
    cost_basis = purchase.captured_cost_basis
    if purchase.bought_cost is not None and quantity == purchase.bought:
        cost_basis = purchase.bought_cost
    elif cost_basis is not None and quantity != purchase.captured_quantity:
        with localcontext() as ctx:
            ctx.prec = _PRECISION
            cost_basis = core.money(cost_basis * quantity / purchase.captured_quantity)
    return replace(lot, quantity=quantity, cost_basis=cost_basis)


def live(
    lots: Iterable[LotFact],
    disposals: Iterable[Disposal],
    effective_ids: Iterable[UUID],
    splits: Iterable[SplitFact] = (),
    purchases: Mapping[UUID, core.Event] | None = None,
) -> Book:
    """The lots whose opening event is effective (or that were adopted) and
    the dispositions whose event is effective; ``splits`` are the effective
    splits (``core.holdings.split_points``). ``purchases`` maps an adopted
    lot to the standing buy that links it: that lot counts as its purchase
    (``as_purchase``)."""
    ids = set(effective_ids)
    bought = purchases or {}
    return Book(
        splits=tuple(splits),
        lots=tuple(
            sorted(
                (
                    as_purchase(lot, bought[lot.id]) if lot.id in bought else lot
                    for lot in lots
                    if lot.opened_by is None or lot.opened_by in ids
                ),
                key=lambda lot: (lot.acquired_on, lot.ordinal, lot.effective_on, lot.id),
            )
        ),
        # An event's disposition counts while its event is effective; a
        # closed lot's while it is not voided (decision 366).
        disposals=tuple(
            d for d in disposals if (d.event_id in ids if d.event_id is not None else not d.voided)
        ),
    )


# --------------------------------------------------------------------------
# The invariants
# --------------------------------------------------------------------------


def check(
    events: Sequence[core.Event],
    book: Book,
    own_count: Callable[[date], bool] | None = None,
    also_days: Iterable[date] = (),
) -> core.Timeline:
    """The position's timeline, after checking its lots against it. Raises
    ``core.NegativeQuantity`` / ``core.OutOfRange`` like the timeline, and
    ``LotError`` for:

    - ``dead_lot``: a live disposition of a lot that is not live (its
      opening event reversed, or the lot voided);
    - ``before_lot``: a disposition dated before its lot can be drawn on;
    - ``overdrawn``: a lot left below zero;
    - ``unallocated_disposal``: a sell or transfer_out on a day lots can be
      drawn on whose dispositions do not add up to its quantity (or one with
      dispositions that do not);
    - ``coverage``: a day on which the counted lots hold more than the
      position.

    ``own_count`` (#1324, decision 365): the days whose count is the
    position's events. ``coverage`` is checked on those days only (every day
    when None): on a day the feed is the count, the feed is never refused,
    and a capture is reconciled with it on its as-of day instead.
    ``also_days`` are checked too (each such range's first day, where a
    switch to hand-tracked holdings starts from what the events say).
    """
    effective = core.effective_events(events)
    timeline = core.Timeline(core.quantity_timeline(effective))
    lots = {lot.id: lot for lot in book.lots}
    per_event: dict[UUID, Decimal] = defaultdict(Decimal)
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        for d in book.disposals:
            if d.event_id is not None:
                per_event[d.event_id] += d.quantity
            if d.lot_id is None:
                continue
            lot = lots.get(d.lot_id)
            if lot is None:
                raise LotError(
                    "dead_lot",
                    f"a disposition on {d.on.isoformat()} draws on lot {d.lot_id}, which is "
                    "voided or whose opening event is reversed; reverse that disposal first",
                    d.on,
                )
            if not lot.disposable_on(d.on):
                raise LotError(
                    "before_lot",
                    f"lot {lot.id} counts from {lot.effective_on.isoformat()}"
                    f"{' (end of day)' if lot.adopted else ''}; a disposal on "
                    f"{d.on.isoformat()} cannot draw on it",
                    d.on,
                )
        for lot in book.lots:
            if lot.purchase is not None and lot.quantity > lot.purchase.bought:
                raise LotError(
                    "overdrawn",
                    f"lot {lot.id} is the purchase of {lot.purchase.bought} shares; with the "
                    f"{lot.purchase.captured_quantity:f} its capture counted, disposals before "
                    f"{lot.purchase.captured_on.isoformat()} would take "
                    f"{lot.quantity - lot.purchase.captured_quantity:f}, more than were bought",
                    lot.effective_on,
                )
            left = book.remaining(lot)
            if left < 0:
                first = _first_negative(book, lot)
                raise LotError(
                    "overdrawn",
                    f"lot {lot.id} would hold {left} shares; a lot never goes below zero",
                    first,
                )
        start = book.first_disposable()
        for event in effective:
            if event.kind not in core.REMOVES:
                if event.id in per_event:
                    raise LotError(
                        "unallocated_disposal",
                        f"only a sell or transfer_out disposes of lots ({event.kind} on "
                        f"{event.occurred_on.isoformat()})",
                        event.occurred_on,
                    )
                continue
            allocated = per_event.get(event.id, Decimal(0))
            needs = start is not None and event.occurred_on >= start
            if (needs or event.id in per_event) and allocated != event.quantity:
                raise LotError(
                    "unallocated_disposal",
                    f"the {event.kind} of {event.quantity} on {event.occurred_on.isoformat()} "
                    f"allocates {allocated} to lots; this position tracks lots, so every "
                    "disposal names its lots (or 'unallocated' for shares outside them)",
                    event.occurred_on,
                )
        days = (
            {p.on for p in timeline.points}
            | {lot.effective_on for lot in book.lots}
            | {d.on for d in book.disposals}
            | {sp.on for sp in book.splits}
            | set(also_days)
        )
        for day in sorted(days):
            if own_count is not None and not own_count(day):
                continue
            covered = book.covered(day)
            held = timeline.quantity_on(day)
            if covered > held:
                raise LotError(
                    "coverage",
                    f"on {day.isoformat()} the position's lots would hold {covered} shares "
                    f"but the position holds {held:f}; lots never hold more than the position",
                    day,
                )
    return timeline


def _first_negative(book: Book, lot: LotFact) -> date | None:
    for day in sorted({d.on for d in book.of(lot.id)} | {sp.on for sp in book.splits}):
        if book.remaining(lot, day) < 0:
            return day
    return None


# --------------------------------------------------------------------------
# Selection and allocation
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Allocation:
    """Shares of one lot (or of the unallocated remainder: ``lot`` None)
    that one disposal takes, with the basis, proceeds and term they carry."""

    lot: LotFact | None
    quantity: Decimal
    cost_basis: Decimal | None
    proceeds: Decimal | None
    realized_gain: Decimal | None
    term: str | None


def available(book: Book, lot: LotFact, day: date | None = None) -> Decimal:
    """What a NEW disposal dated ``day`` may take from ``lot``: its remaining
    quantity after every live disposition, whatever their dates (a backdated
    sale only draws on shares no later disposal consumed), in ``day``'s
    shares: undone by every split after ``day`` (floored to six places, so
    never more than is there). Without later splits, simply what is left."""
    purchase = lot.purchase
    if purchase is not None and day is not None and day <= purchase.captured_on:
        # Before the capture counted it, a linked lot gives what was bought
        # and not yet drawn on before the capture (decision 167).
        return max(purchase.bought - lot.quantity, Decimal(0))
    left = book.remaining(lot)
    later = Fraction(1)
    for sp in book.splits:
        if day is not None and sp.on > day and sp.on > lot.effective_on:
            later *= sp.ratio
    if later == 1:
        return left
    units = int(Fraction(left) / later * SPLIT_UNITS)  # toward zero
    return (Decimal(units) / SPLIT_UNITS).quantize(core.QUANTITY_QUANT)


def candidates(book: Book, day: date) -> list[LotFact]:
    return [lot for lot in book.lots if lot.disposable_on(day) and available(book, lot, day) > 0]


def _ordered(method: str, lots: list[LotFact], book: Book, day: date) -> list[LotFact]:
    fifo = sorted(lots, key=lambda lot: (lot.acquired_on, lot.ordinal, lot.effective_on, lot.id))
    if method == FIFO:
        return fifo
    if method == LIFO:
        return list(reversed(fifo))
    if method == HIFO:
        unknown = [lot for lot in lots if lot.basis_per_share is None]
        if unknown:
            raise LotError(
                "hifo_unknown_basis",
                f"hifo ranks lots by basis per share, and {len(unknown)} lot(s) that could "
                "be drawn on have no basis; name the lots (specific) instead",
            )
        # Per share in the disposal day's shares: a split since one lot
        # was acquired divides its figure, not another's (#624).
        return sorted(
            fifo,
            key=lambda lot: -(book.per_share(lot, day) or Decimal(0)),
        )
    raise LotError("method", f"lot_method must be one of: {', '.join(SELECTION_METHODS)}")


def select(method: str, book: Book, day: date, quantity: Decimal) -> list[tuple[LotFact, Decimal]]:
    """The lots a disposal of ``quantity`` on ``day`` takes under a method:
    FIFO by (acquired_on, ordinal), LIFO the reverse, HIFO by basis per
    share, highest first (ties FIFO; refused when a candidate has no basis).
    A method never reaches into the unallocated remainder: when the lots
    cannot cover ``quantity``, it is refused (``insufficient_lots``)."""
    picked: list[tuple[LotFact, Decimal]] = []
    left = quantity
    for lot in _ordered(method, candidates(book, day), book, day):
        if left <= 0:
            break
        take = min(available(book, lot, day), left)
        picked.append((lot, take))
        left -= take
    if left > 0:
        raise LotError(
            "insufficient_lots",
            f"the lots that can be drawn on {day.isoformat()} hold "
            f"{quantity - left:f} of the {quantity:f} shares; name the rest as "
            f"'{UNALLOCATED}' (shares outside every lot) or record the missing lots",
            day,
        )
    return picked


def specific(
    book: Book, day: date, quantity: Decimal, pairs: Sequence[tuple[UUID | None, Decimal]]
) -> list[tuple[LotFact | None, Decimal]]:
    """Validate a specific identification: every lot live, drawable on
    ``day``, named once, taking more than zero and at most what it has left;
    the quantities add up to ``quantity``. ``None`` names the unallocated
    remainder (the coverage check proves there is enough of it)."""
    seen: set[UUID | None] = set()
    out: list[tuple[LotFact | None, Decimal]] = []
    total = Decimal(0)
    for lot_id, q in pairs:
        if q <= 0:
            raise LotError("allocation", "each allocation takes more than zero shares")
        if lot_id in seen:
            raise LotError("allocation", f"lot {lot_id or UNALLOCATED} is named twice")
        seen.add(lot_id)
        total += q
        if lot_id is None:
            out.append((None, q))
            continue
        lot = book.lot(lot_id)
        if lot is None:
            raise LotError("allocation", f"lot {lot_id} is not a live lot of this position", day)
        if not lot.disposable_on(day):
            raise LotError(
                "before_lot",
                f"lot {lot_id} counts from {lot.effective_on.isoformat()}"
                f"{' (end of day)' if lot.adopted else ''}; a disposal on {day.isoformat()} "
                "cannot draw on it",
                day,
            )
        left = available(book, lot, day)
        if q > left:
            raise LotError(
                "overdrawn",
                f"lot {lot_id} has {left:f} shares left; the allocation takes {q:f}",
                day,
            )
        out.append((lot, q))
    if total != quantity:
        raise LotError(
            "allocation",
            f"the allocations add up to {total:f}; the disposal is {quantity:f} shares",
        )
    return out


def anniversary(acquired: date) -> date:
    """One year after ``acquired`` (Feb 29 -> Feb 28)."""
    try:
        return acquired.replace(year=acquired.year + 1)
    except ValueError:
        return acquired.replace(year=acquired.year + 1, day=28)


def term(acquired: date, disposed: date) -> str:
    """``long`` only when disposed of AFTER the one-year anniversary: the
    anniversary itself is short-term. Informational; Purser computes no tax."""
    return "long" if disposed > anniversary(acquired) else "short"


def disposal_basis(
    book: Book, lot: LotFact, quantity: Decimal, day: date | None = None
) -> Decimal | None:
    """The basis ``quantity`` shares of ``lot`` carry, disposed of on
    ``day``: pro rata to the lot's total, rounded to 4 places, never more
    than the lot has left; the disposal that empties the lot takes the whole
    remainder, so the lot's dispositions and its remaining basis always sum
    to its basis exactly. After a split the lot's shares as acquired count
    as the ``day`` shares they became (#624)."""
    left_basis = book.remaining_basis(lot)
    if left_basis is None or lot.cost_basis is None:
        return None
    before_capture = (
        lot.purchase is not None and day is not None and day <= lot.purchase.captured_on
    )
    if quantity == available(book, lot, day) and not before_capture:
        return left_basis
    factor = book.factor(lot, day)
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        if factor == 1:
            share = core.money(lot.cost_basis * quantity / lot.quantity)
        else:
            share = core.round_fraction(
                Fraction(lot.cost_basis) * Fraction(quantity) / (Fraction(lot.quantity) * factor),
                core.MONEY_QUANT,
            )
    return max(min(share, left_basis), Decimal(0))


def split_amount(total: Decimal | None, quantities: Sequence[Decimal]) -> list[Decimal | None]:
    """``total`` spread over ``quantities`` pro rata in units of 0.0001, the
    parts summing to ``total`` exactly and each of its sign (never a part
    of the other sign, however small the total or many the parts): every
    part takes its share rounded toward zero, and the units left over go one
    each to the largest fractional remainders (ties to the earlier part)."""
    if total is None:
        return [None] * len(quantities)
    if not quantities:
        return []
    whole = sum(quantities, Decimal(0))
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        units = int((abs(core.money(total)) / core.MONEY_QUANT).to_integral_value())
        sign = -1 if total < 0 else 1
        if whole <= 0:
            shares = [Decimal(units) / len(quantities)] * len(quantities)
        else:
            shares = [Decimal(units) * q / whole for q in quantities]
        floors = [int(x) for x in shares]  # toward zero: shares are >= 0
        left = units - sum(floors)
        order = sorted(range(len(shares)), key=lambda i: (-(shares[i] - floors[i]), i))
        for i in order[:left]:
            floors[i] += 1
        return [sign * Decimal(f) * core.MONEY_QUANT for f in floors]


def allocate(
    book: Book,
    day: date,
    pieces: Sequence[tuple[LotFact | None, Decimal]],
    proceeds: Decimal | None,
) -> list[Allocation]:
    """Basis, proceeds, gain and term for each piece of one disposal.
    ``proceeds`` is the disposal's net proceeds (None when it has no price:
    a transfer out, an unpriced sale)."""
    parts = split_amount(proceeds, [q for _lot, q in pieces])
    out: list[Allocation] = []
    for (lot, q), part in zip(pieces, parts, strict=True):
        if lot is None:
            out.append(Allocation(None, q, None, part, None, None))
            continue
        basis = disposal_basis(book, lot, q, day)
        gain = core.money(part - basis) if part is not None and basis is not None else None
        out.append(Allocation(lot, q, basis, part, gain, term(lot.acquired_on, day)))
    return out


def with_disposals(
    book: Book, event_id: UUID, day: date, allocations: Sequence[Allocation]
) -> Book:
    """``book`` with one more event's dispositions."""
    return Book(
        splits=book.splits,
        lots=book.lots,
        disposals=book.disposals
        + tuple(
            Disposal(
                event_id=event_id,
                lot_id=a.lot.id if a.lot is not None else None,
                on=day,
                quantity=a.quantity,
                cost_basis=a.cost_basis,
            )
            for a in allocations
        ),
    )


def with_lots(book: Book, lots: Iterable[LotFact]) -> Book:
    return Book(lots=book.lots + tuple(lots), disposals=book.disposals, splits=book.splits)


# --------------------------------------------------------------------------
# Basis as given
# --------------------------------------------------------------------------


def check_basis_per_share(value: Decimal) -> Decimal:
    """A per-share basis NUMERIC(24,10) holds exactly; zero is a basis (a
    gift can carry one), unknown is None."""
    if value == 0:
        return _checked(core.check_quantity, value, "basis_per_share")
    return _checked(core.check_price, value, "basis_per_share")


@dataclass(frozen=True)
class LotBasisInput:
    basis_per_share: Decimal | None
    cost_basis: Decimal | None
    source: str | None  # per_share | total | both | event; None when unknown


def basis_tolerance(quantity: Decimal) -> Decimal:
    """How far a per-share basis times a quantity may sit from a total
    stated in cents and still be the same basis: a millionth a share (a
    broker shows a per-share figure to six places at most) plus a cent."""
    return quantity * Decimal("0.000001") + CENT


def normalize_basis(
    quantity: Decimal, basis_per_share: Decimal | None, cost_basis: Decimal | None
) -> LotBasisInput:
    """A lot's basis from what the broker shows: per share (10 places), a
    total (4 places), both (checked to agree), or neither (unknown — never
    0, never an average). A given total is authoritative and kept as given;
    a derived per-share figure or total must fit its column
    (NUMERIC(24,10) / NUMERIC(20,4)), or the basis is refused."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        if basis_per_share is None and cost_basis is None:
            return LotBasisInput(None, None, None)
        if quantity <= 0:
            # A row with no shares left carries no basis to keep (a fully
            # sold lot the broker still lists, often with a total of 0).
            return LotBasisInput(None, None, None)
        if basis_per_share is not None and basis_per_share < 0:
            raise LotError("basis", "basis_per_share cannot be negative")
        if cost_basis is not None and cost_basis < 0:
            raise LotError("basis", "cost_basis cannot be negative")
        if cost_basis is None:
            assert basis_per_share is not None
            per_share = check_basis_per_share(basis_per_share)
            return LotBasisInput(per_share, _fit_total(per_share * quantity), "per_share")
        total = _checked(core.check_money, cost_basis, "cost_basis")
        if basis_per_share is None:
            derived = (total / quantity).quantize(core.PRICE_QUANT)
            return LotBasisInput(_fit_per_share(derived), total, "total")
        per_share = check_basis_per_share(basis_per_share)
        if abs(per_share * quantity - total) > basis_tolerance(quantity):
            raise LotError(
                "basis",
                f"basis_per_share {per_share:f} x {quantity:f} shares is "
                f"{core.money(per_share * quantity)}, not the cost_basis {total}; give one "
                "of them, or both that agree",
            )
        return LotBasisInput(per_share, total, "both")


def _checked(fn: Any, value: Decimal, field: str) -> Decimal:
    try:
        out: Decimal = fn(value, field)
    except ValueError as exc:
        raise LotError("basis", str(exc)) from exc
    return out


def _fit_total(value: Decimal) -> Decimal:
    total = core.money(value)
    if abs(total) >= core.MAX_MONEY:
        raise LotError("basis", f"a total basis of {total} is out of range for an amount")
    return total


def _fit_per_share(value: Decimal) -> Decimal:
    if value >= core.MAX_PRICE:
        raise LotError("basis", f"a basis per share of {value} is out of range for a price")
    return value


def same_basis(lot: LotFact, quantity: Decimal, given: LotBasisInput) -> bool:
    """Whether a reported basis (for ``quantity`` remaining shares) is the
    lot's basis: compared per share, within the cents a total is stated in."""
    if lot.basis_per_share is None or given.basis_per_share is None:
        return lot.basis_per_share is None and given.basis_per_share is None
    diff = abs(lot.basis_per_share - given.basis_per_share) * max(quantity, Decimal(1))
    return diff <= basis_tolerance(quantity)


# --------------------------------------------------------------------------
# Captures: comparing a broker's lot list with the book
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CaptureRow:
    """One validated lot row of a capture. ``ref``/``plan`` are blind
    indexes: the planner compares identities, never plaintext."""

    index: int
    ref: str | None
    acquired_on: date
    plan: str | None
    ordinal: int | None
    quantity: Decimal  # remaining on the capture's as-of day
    basis: LotBasisInput
    acquisition: str


@dataclass(frozen=True)
class KnownLot:
    fact: LotFact
    ref: str | None
    plan: str | None
    disposed: bool  # has live dispositions (its basis is then fixed)


@dataclass(frozen=True)
class Change:
    kind: str  # new_lot | fill_basis | replace_basis | assign_ref | assign_plan | recount
    # | open_position
    row: int | None = None
    lot_id: UUID | None = None
    quantity: Decimal | None = None
    ordinal: int | None = None
    detail: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Conflict:
    code: str
    message: str
    row: int | None = None
    lot_id: UUID | None = None


@dataclass(frozen=True)
class SymbolPlan:
    changes: tuple[Change, ...]
    conflicts: tuple[Conflict, ...]
    unchanged: int  # rows that matched a lot exactly
    skipped_zero: int  # zero rows Purser never saw
    not_in_capture: int  # partial: live lots the capture did not list
    target_quantity: Decimal | None  # complete: the broker's share total


@dataclass(frozen=True)
class ClosedRow:
    """One closed lot of a capture (decision 366): shares acquired on
    ``acquired_on`` and sold (or gone with no sale: ``proceeds`` None) on
    ``sold_on``. ``ref``/``plan`` are blind indexes naming the lot drawn on;
    ``occurrence`` tells identical sales apart; ``term`` is the broker's
    when given; ``wash`` its disallowed loss, shown and never applied."""

    index: int
    acquired_on: date
    sold_on: date
    quantity: Decimal
    proceeds: Decimal | None
    basis: LotBasisInput
    ref: str | None = None
    plan: str | None = None
    ordinal: int | None = None
    occurrence: int = 1
    term: str | None = None
    wash: Decimal | None = None

    @property
    def key(self) -> tuple[date, date, Decimal, int]:
        return (self.acquired_on, self.sold_on, self.quantity, self.occurrence)


@dataclass(frozen=True)
class Recorded:
    """A live disposition, as a closed row's identity reads it: its key and
    (for a capture's own) its figures."""

    key: tuple[date, date, Decimal, int]
    from_capture: bool
    proceeds: Decimal | None
    cost_basis: Decimal | None
    term: str | None
    wash: Decimal | None


def plan_closed(
    rows: Sequence[ClosedRow],
    known: Sequence[KnownLot],
    book: Book,
    recorded: Sequence[Recorded],
) -> tuple[list[Change], list[Conflict], Book, int]:
    """Closed rows against the book (decision 366), oldest sale first:
    ``closed_lot`` draws on the lot Purser held at the sale (matched by
    reference, else by acquisition day, plan and ordinal, and drawable that
    day), ``closed_record`` stands with no lot (sold before Purser held its
    lot). A row whose key a live disposition already has is recorded
    (counted, unchanged), or ``closed_differs`` when its figures differ.
    ``closed_exceeds_lot``: the lot had fewer shares at the sale;
    ``basis_differs``: the row's basis is not the lot's pro rata. Returns
    the changes, the conflicts, the book with the planned dispositions, and
    how many rows were already recorded."""
    changes: list[Change] = []
    conflicts: list[Conflict] = []
    by_key = {r.key: r for r in recorded}
    already = 0
    planned: list[Disposal] = []
    for row in sorted(rows, key=lambda r: (r.sold_on, r.index)):
        lot, many = _closed_lot(row, known, book)
        if many:
            conflicts.append(
                Conflict(
                    "ambiguous_identity",
                    f"closed row {row.index}: {many} lots of its acquisition day and plan could "
                    "have been sold that day; give the row the lot's ordinal or external_ref",
                    row.index,
                )
            )
            continue
        acquired = lot.fact.acquired_on if lot is not None else row.acquired_on
        found = by_key.get((acquired, row.sold_on, row.quantity, row.occurrence))
        # The term runs from the lot's own acquisition when the row draws on one.
        given_term = row.term or term(acquired, row.sold_on)
        if found is not None:
            differs = found.from_capture and (
                found.proceeds != row.proceeds
                or found.term != given_term
                or found.wash != row.wash
                or (
                    row.basis.cost_basis is not None
                    and found.cost_basis is not None
                    and abs(found.cost_basis - row.basis.cost_basis) > basis_tolerance(row.quantity)
                )
            )
            if differs:
                conflicts.append(
                    Conflict(
                        "closed_differs",
                        f"closed row {row.index}: a sale of these shares on "
                        f"{row.sold_on.isoformat()} is recorded with other figures; void it "
                        "(void_closed_lot) and capture again",
                        row.index,
                    )
                )
            else:
                already += 1
            continue
        detail: dict[str, str] = {"term": given_term, "occurrence": str(row.occurrence)}
        if lot is not None:
            fact = lot.fact
            if available(book, fact, row.sold_on) < row.quantity:
                conflicts.append(
                    Conflict(
                        "closed_exceeds_lot",
                        f"closed row {row.index}: lot {fact.id} held "
                        f"{available(book, fact, row.sold_on):f} shares to draw on when "
                        f"{row.quantity:f} were sold on {row.sold_on.isoformat()}",
                        row.index,
                        fact.id,
                    )
                )
                continue
            basis = disposal_basis(book, fact, row.quantity, row.sold_on)
            if (
                row.basis.cost_basis is not None
                and basis is not None
                and abs(basis - row.basis.cost_basis) > basis_tolerance(row.quantity)
            ):
                conflicts.append(
                    Conflict(
                        "basis_differs",
                        f"closed row {row.index}: its cost {row.basis.cost_basis} is not lot "
                        f"{fact.id}'s {basis} for those shares; correct the lot "
                        "(correct_lot_basis) and capture again",
                        row.index,
                        fact.id,
                    )
                )
                continue
            if basis is None and row.basis.cost_basis is not None:
                # A lot with no basis: the broker's cost for these shares.
                basis = row.basis.cost_basis
                detail["cost_from"] = "broker"
            if basis is not None:
                detail["cost_basis"] = str(basis)
            changes.append(Change("closed_lot", row.index, fact.id, row.quantity, detail=detail))
            placeholder = _placeholder(10_000 + row.index)
            planned.append(Disposal(None, fact.id, row.sold_on, row.quantity, basis, placeholder))
            book = Book(
                lots=book.lots,
                disposals=(*book.disposals, planned[-1]),
                splits=book.splits,
            )
        else:
            if row.basis.cost_basis is not None:
                detail["cost_basis"] = str(row.basis.cost_basis)
            changes.append(Change("closed_record", row.index, None, row.quantity, detail=detail))
        by_key[(acquired, row.sold_on, row.quantity, row.occurrence)] = Recorded(
            (acquired, row.sold_on, row.quantity, row.occurrence),
            True,
            row.proceeds,
            row.basis.cost_basis,
            given_term,
            row.wash,
        )
    return changes, conflicts, book, already


def _closed_lot(
    row: ClosedRow, known: Sequence[KnownLot], book: Book
) -> tuple[KnownLot | None, int]:
    """The live lot a closed row draws on, and how many lots it could be
    when that is more than one (``ambiguous_identity``): by reference, else
    by its day, plan and ordinal, among the lots that could be drawn on the
    sale day. None with 0: no such lot, a closed lot of its own."""
    live = {lot.id for lot in book.lots}

    def drawable(k: KnownLot) -> bool:
        fact = book.lot(k.fact.id) or k.fact
        return k.fact.id in live and fact.disposable_on(row.sold_on)

    if row.ref is not None:
        found = [k for k in known if k.ref == row.ref and drawable(k)]
    else:
        found = [
            k
            for k in known
            if k.fact.acquired_on == row.acquired_on
            and k.plan == row.plan
            and (row.ordinal is None or k.fact.ordinal == row.ordinal)
            and drawable(k)
        ]
    if len(found) > 1:
        return None, len(found)
    return (found[0] if found else None), 0


def validate_rows(rows: Sequence[CaptureRow], as_of: date) -> list[CaptureRow]:
    """Refuse a payload whose rows cannot be told apart: a reference named
    twice, or reference-less rows of one (acquired_on, plan) without
    distinct ordinals. A row's ordinal defaults to 1 when it alone has its
    (acquired_on, plan). Also refused: a row acquired after the as-of day,
    or holding fewer than zero shares."""
    refs: set[str] = set()
    keyed: dict[tuple[date, str | None], list[CaptureRow]] = defaultdict(list)
    for row in rows:
        if row.quantity < 0:
            raise LotError("row", f"row {row.index}: quantity cannot be negative")
        if row.acquired_on > as_of:
            raise LotError("row", f"row {row.index}: acquired_on is after the capture's as_of")
        if row.acquisition not in ACQUISITIONS:
            raise LotError(
                "row", f"row {row.index}: acquisition must be one of: {', '.join(ACQUISITIONS)}"
            )
        if row.ref is not None:
            if row.ref in refs:
                raise LotError("ambiguous_identity", f"row {row.index}: its reference repeats")
            refs.add(row.ref)
        else:
            keyed[(row.acquired_on, row.plan)].append(row)
    out: dict[int, CaptureRow] = {r.index: r for r in rows}
    for (acquired, _plan), group in keyed.items():
        if len(group) == 1 and group[0].ordinal is None:
            r = group[0]
            out[r.index] = CaptureRow(
                r.index, r.ref, r.acquired_on, r.plan, 1, r.quantity, r.basis, r.acquisition
            )
            continue
        ordinals = [r.ordinal for r in group]
        if any(o is None for o in ordinals) or len(set(ordinals)) != len(ordinals):
            raise LotError(
                "ambiguous_identity",
                f"rows {', '.join(str(r.index) for r in group)} share an acquisition date "
                f"({acquired.isoformat()}) and plan with no reference; give each its broker "
                "reference (external_ref) or a distinct ordinal",
            )
    return [out[r.index] for r in rows]


def plan_capture(
    rows: Sequence[CaptureRow],
    known: Sequence[KnownLot],
    events: Sequence[core.Event],
    book: Book,
    *,
    as_of: date,
    complete: bool,
    stale: bool,
    replace_basis: bool,
    feed_held: Decimal | None = None,
    own_count: Callable[[date], bool] | None = None,
    also_days: Iterable[date] = (),
    closed: Sequence["ClosedRow"] = (),
    recorded: Sequence["Recorded"] = (),
) -> SymbolPlan:
    """Compare one symbol's captured lots with the position (pure). Nothing
    the broker leaves out is ever taken away, and nothing it reports that
    the book cannot explain is applied: those become conflicts.

    - A row matches a lot by reference, else by (acquired_on, plan, ordinal).
      A referenced row meeting exactly one reference-less lot of its date and
      plan assigns the reference; meeting several is ambiguous.
    - Captures meet buys halfway (decision 167): a row that matches nothing
      that way takes the ONE lot opened by an event with no reference and no
      plan, acquired on its date, whose remaining quantity on ``as_of`` is
      the row's (quantity is a guard on a unique date match, never identity
      alone); it assigns the row's reference and plan (``assign_ref``,
      ``assign_plan``; a plan whose (date, plan, ordinal) slot another lot
      holds is ``identity_collision``). Several such lots is ambiguous.
    - A matched row equal to the lot's remaining on ``as_of`` changes
      nothing; a lower figure is ``quantity_decrease`` (record the sale or
      transfer out first), a higher one ``quantity_increase``.
    - Basis: a known lot basis that differs is ``basis_differs`` unless
      ``replace_basis``; an unknown one is filled. Either is
      ``basis_locked`` while the lot has live dispositions.
    - An unmatched row with shares is a new lot adopted at the end of
      ``as_of``; a zero row Purser never saw is skipped.
    - ``complete``: a live lot with shares left on ``as_of`` and no row is
      ``missing_from_capture``, and the position is recounted UP to the rows'
      total when that is more (the new lots); a total below Purser's count is
      ``unexplained_decrease`` (record the disposal first). A partial capture
      never changes the count: a new lot must fit in the position's unallocated shares on every day
      from ``as_of`` (``insufficient_unallocated``), and it never adopts a
      new lot while an unmatched event-opened lot of the row's date could be
      that row's lot (``possible_duplicate``).
    - ``stale`` (older than the newest capture applied): differences are
      conflicts, nothing is applied.
    - ``feed_held`` (#1324, decision 365): the position's holdings come from
      the feed, which holds this many shares on ``as_of``. The capture never
      recounts; its lots must fit in that count on ``as_of``
      (``insufficient_unallocated``), and shares beyond them are simply not
      in a lot. ``own_count`` and ``also_days`` are ``check``'s, on any
      account.
    """
    conflicts: list[Conflict] = []
    changes: list[Change] = []
    unchanged = 0
    skipped_zero = 0
    if closed:
        # The broker's closed lots first (decision 366): the open rows are
        # compared with the lots as the sales left them.
        closed_changes, closed_conflicts, book, unchanged = plan_closed(
            closed, known, book, recorded
        )
        changes.extend(closed_changes)
        conflicts.extend(closed_conflicts)
    by_ref = {k.ref: k for k in known if k.ref is not None}
    by_key: dict[tuple[date, str | None, int], KnownLot] = {
        (k.fact.acquired_on, k.plan, k.fact.ordinal): k for k in known
    }
    matched: dict[UUID, int] = {}
    assigned: dict[tuple[date, str | None, int], KnownLot] = {}  # plans this capture sets
    new_rows: list[CaptureRow] = []

    def claim(lot: KnownLot, row: CaptureRow) -> bool:
        prior = matched.get(lot.fact.id)
        if prior is not None:
            conflicts.append(
                Conflict(
                    "ambiguous_identity",
                    f"rows {prior} and {row.index} both match lot {lot.fact.id}",
                    row.index,
                    lot.fact.id,
                )
            )
            return False
        matched[lot.fact.id] = row.index
        return True

    def halfway(row: CaptureRow) -> list[KnownLot]:
        """The lots a row matching nothing else may be: opened by an event,
        with no reference and no plan, acquired on its date, holding exactly
        its quantity on ``as_of`` (decision 167)."""
        if row.quantity == 0:
            return []
        return [
            k
            for k in known
            if not k.fact.adopted
            and k.ref is None
            and k.plan is None
            and k.fact.id not in matched
            and k.fact.acquired_on == row.acquired_on
            and k.fact.counted_on(as_of)
            and book.remaining(k.fact, as_of) == row.quantity
        ]

    for row in rows:
        lot: KnownLot | None = None
        assign = False
        met_halfway = False
        if row.ref is not None:
            lot = by_ref.get(row.ref)
            if lot is None:
                bare = [
                    k
                    for k in known
                    if k.ref is None
                    and k.fact.acquired_on == row.acquired_on
                    and k.plan == row.plan
                    and (row.ordinal is None or k.fact.ordinal == row.ordinal)
                ]
                if len(bare) > 1:
                    conflicts.append(
                        Conflict(
                            "ambiguous_identity",
                            f"row {row.index}: its reference is new, and {len(bare)} lots "
                            "without a reference share its date and plan; give the row an "
                            "ordinal, or void the lot it duplicates",
                            row.index,
                        )
                    )
                    continue
                if bare:
                    lot, assign = bare[0], True
        else:
            assert row.ordinal is not None  # validate_rows
            lot = by_key.get((row.acquired_on, row.plan, row.ordinal))
        if lot is None:
            met = halfway(row)
            if len(met) > 1:
                conflicts.append(
                    Conflict(
                        "ambiguous_identity",
                        f"row {row.index}: {len(met)} lots opened by events on "
                        f"{row.acquired_on.isoformat()} hold its {row.quantity} shares with no "
                        "reference and no plan; reverse the buy that duplicates another, or "
                        "record each buy with its reference",
                        row.index,
                    )
                )
                continue
            if met:
                lot, met_halfway = met[0], True
                assign = row.ref is not None
        if lot is None:
            if row.quantity == 0:
                skipped_zero += 1
            else:
                new_rows.append(row)
            continue
        if not claim(lot, row):
            continue
        fact = lot.fact
        # The broker's plan on a lot recorded without one (decision 167): met
        # halfway, or named by its reference (a buy that knew the reference
        # but not the plan label).
        assign_plan = (
            row.plan is not None
            and lot.plan is None
            and fact.acquired_on == row.acquired_on
            and (met_halfway or (row.ref is not None and lot.ref == row.ref))
        )
        if assign_plan:
            slot = (fact.acquired_on, row.plan, fact.ordinal)
            holder = by_key.get(slot) or assigned.get(slot)
            if holder is not None and holder.fact.id != fact.id:
                conflicts.append(
                    Conflict(
                        "identity_collision",
                        f"row {row.index}: it is lot {fact.id}, but giving that lot the row's "
                        f"plan would take lot {holder.fact.id}'s identity (acquired "
                        f"{fact.acquired_on.isoformat()}, ordinal {fact.ordinal}); give the "
                        "row its broker reference, or void the lot it duplicates",
                        row.index,
                        fact.id,
                    )
                )
                continue
        elif fact.acquired_on != row.acquired_on or lot.plan != row.plan:
            conflicts.append(
                Conflict(
                    "identity_mismatch",
                    f"row {row.index}: its reference names lot {fact.id}, acquired "
                    f"{fact.acquired_on.isoformat()}, with another date or plan",
                    row.index,
                    fact.id,
                )
            )
            continue
        if not fact.counted_on(as_of):
            conflicts.append(
                Conflict(
                    "lot_after_capture",
                    f"row {row.index}: lot {fact.id} counts from "
                    f"{fact.effective_on.isoformat()}, after this capture's as_of",
                    row.index,
                    fact.id,
                )
            )
            continue
        left = book.remaining(fact, as_of)
        row_changes: list[Change] = []
        if row.quantity < left:
            conflicts.append(
                Conflict(
                    "quantity_decrease",
                    f"row {row.index}: the broker shows {row.quantity:f} shares left in lot "
                    f"{fact.id}, Purser {left}; record the sale or transfer out that drew "
                    "on it (naming this lot) and capture again, or void the lot if it was "
                    "recorded wrong",
                    row.index,
                    fact.id,
                )
            )
            continue
        if row.quantity > left:
            conflicts.append(
                Conflict(
                    "quantity_increase",
                    f"row {row.index}: the broker shows {row.quantity:f} shares left in lot "
                    f"{fact.id}, Purser {left}; shares do not come back to a lot. Reverse "
                    "the disposal that was wrong, or void the lot and capture it again",
                    row.index,
                    fact.id,
                )
            )
            continue
        # Compared in as_of's shares: a split since the lot was acquired
        # divides its basis per share (#624).
        current = replace(fact, basis_per_share=book.per_share(fact, as_of))
        if row.basis.basis_per_share is not None and not same_basis(
            current, row.quantity, row.basis
        ):
            if lot.disposed:
                conflicts.append(
                    Conflict(
                        "basis_locked",
                        f"row {row.index}: lot {fact.id} has dispositions, so its basis is "
                        "fixed; reverse them, correct the lot, and record them again",
                        row.index,
                        fact.id,
                    )
                )
                continue
            if fact.basis_per_share is None:
                row_changes.append(Change("fill_basis", row.index, fact.id))
            elif replace_basis:
                row_changes.append(Change("replace_basis", row.index, fact.id))
            else:
                conflicts.append(
                    Conflict(
                        "basis_differs",
                        f"row {row.index}: the broker's basis for lot {fact.id} differs "
                        "from Purser's; capture again with basis_policy 'replace' to take "
                        "the broker's",
                        row.index,
                        fact.id,
                    )
                )
                continue
        if assign:
            row_changes.append(Change("assign_ref", row.index, fact.id))
        if assign_plan:
            row_changes.append(Change("assign_plan", row.index, fact.id, ordinal=fact.ordinal))
            assert row.plan is not None
            # Kept apart from by_key: a later row's key match must find the
            # lots as they stand, not one this capture renames (#639 review).
            assigned[(fact.acquired_on, row.plan, fact.ordinal)] = lot
        if row_changes:
            changes.extend(row_changes)
        else:
            unchanged += 1

    not_in_capture = 0
    for k in known:
        if k.fact.id in matched or not k.fact.counted_on(as_of):
            continue
        if book.remaining(k.fact, as_of) <= 0:
            continue
        if complete:
            conflicts.append(
                Conflict(
                    "missing_from_capture",
                    f"lot {k.fact.id} holds {book.remaining(k.fact, as_of)} shares on "
                    f"{as_of.isoformat()} and the complete capture does not list it; record "
                    "what took it (a sale or transfer out naming it), or "
                    + (
                        "void it if it was recorded wrong"
                        if k.fact.adopted
                        else "if it is one of the listed lots recorded by a buy with other "
                        "details, reverse that buy, capture again, and record the buy "
                        "again linking the captured lot (lot / link_lot)"
                    )
                    + " — a missing row is never taken as a sale",
                    None,
                    k.fact.id,
                )
            )
        else:
            not_in_capture += 1

    used = {(k.fact.acquired_on, k.plan, k.fact.ordinal) for k in known} | set(assigned)
    new_facts: list[LotFact] = []
    if not complete:
        # A partial capture never adopts a lot out of unallocated shares
        # while a lot a buy opened that day could be the row's own
        # (decision 167): a reference or a plan that differs tells them apart.
        kept: list[CaptureRow] = []
        for row in new_rows:
            maybe = [
                k
                for k in known
                if not k.fact.adopted
                and k.fact.id not in matched
                and k.fact.acquired_on == row.acquired_on
                and k.fact.counted_on(as_of)
                and book.remaining(k.fact, as_of) > 0
                and not (k.ref is not None and row.ref is not None)
                and not (k.plan is not None and row.plan is not None and k.plan != row.plan)
            ]
            if maybe:
                conflicts.append(
                    Conflict(
                        "possible_duplicate",
                        f"row {row.index}: lot {maybe[0].fact.id}, opened by an event on "
                        f"{row.acquired_on.isoformat()}, may be this row's lot, so the partial "
                        "capture does not adopt another out of unallocated shares; give the "
                        "row the lot's quantity (or its reference), or reverse that buy and "
                        "record it again linking the captured lot",
                        row.index,
                        maybe[0].fact.id,
                    )
                )
            else:
                kept.append(row)
        new_rows = kept
    for row in new_rows:
        # A reference-less row keeps its ordinal (its identity; it matched
        # nothing, so it is free). A referenced one takes the next free.
        ordinal = row.ordinal
        if ordinal is None or (row.acquired_on, row.plan, ordinal) in used:
            ordinal = 1
            while (row.acquired_on, row.plan, ordinal) in used:
                ordinal += 1
        used.add((row.acquired_on, row.plan, ordinal))
        changes.append(Change("new_lot", row.index, None, row.quantity, ordinal))
        new_facts.append(
            LotFact(
                id=_placeholder(row.index),
                acquired_on=row.acquired_on,
                effective_on=as_of,
                quantity=row.quantity,
                cost_basis=row.basis.cost_basis,
                basis_per_share=row.basis.basis_per_share,
                ordinal=ordinal,
                adopted=True,
            )
        )

    target = sum((r.quantity for r in rows), Decimal(0)) if complete else None
    if feed_held is not None:
        # The remedy differs where the feed is the count: no sale or transfer
        # out is recorded as an event there (decision 328).
        conflicts = [
            replace(c, message=c.message + _FEED_REMEDY)
            if c.code in ("quantity_decrease", "missing_from_capture")
            else c
            for c in conflicts
        ]
    if stale:
        stale_conflicts = [
            Conflict(
                "stale_capture",
                f"this capture (as_of {as_of.isoformat()}) is older than one already "
                "applied; it is compared, never applied"
                + (f": {c.message}" if c.code != "stale_capture" else ""),
                c.row,
                c.lot_id,
            )
            for c in conflicts
        ]
        stale_conflicts.extend(
            Conflict(
                "stale_capture",
                f"this capture (as_of {as_of.isoformat()}) is older than one already "
                f"applied; its change ({c.kind}) is not applied",
                c.row,
                c.lot_id,
            )
            for c in changes
        )
        return SymbolPlan((), tuple(stale_conflicts), unchanged, skipped_zero, 0, target)

    if not conflicts and feed_held is not None:
        trial = with_lots(book, new_facts)
        covered = trial.covered(as_of)
        if covered > feed_held:
            conflicts.append(
                Conflict(
                    "insufficient_unallocated",
                    f"on {as_of.isoformat()} the lots would hold {covered:f} shares and the "
                    f"feed reports {feed_held:f}; the feed is the share count, so lots never "
                    "hold more than it does. Capture as of a day the feed's set includes these "
                    "shares, or leave out the lots it does not hold",
                )
            )
        else:
            try:
                check(events, trial, own_count, also_days)
            except LotError as exc:
                conflicts.append(Conflict(exc.code, str(exc)))
            except core.NegativeQuantity as exc:
                conflicts.append(Conflict("coverage", str(exc)))
    elif not conflicts:
        trial_events = list(events)
        timeline = core.Timeline(core.quantity_timeline(trial_events))
        held = timeline.quantity_on(as_of)
        if complete and target is not None and target < held:
            # Fewer shares than Purser holds, with every lot accounted for:
            # shares left outside any lot. Never taken as a sale.
            conflicts.append(
                Conflict(
                    "unexplained_decrease",
                    f"the broker shows {target} shares on {as_of.isoformat()}, Purser "
                    f"{held:f}; record the sale or transfer out that took the difference, "
                    "then capture again",
                )
            )
            return SymbolPlan((), tuple(conflicts), unchanged, skipped_zero, not_in_capture, target)
        if complete and target is not None and target != held:
            changes.append(Change("recount", None, None, target))
            trial_events.append(
                core.Event(
                    id=_placeholder(-1),
                    occurred_on=as_of,
                    created_at=_LAST,
                    kind=core.SET_QUANTITY,
                    quantity=target,
                )
            )
        try:
            check(trial_events, with_lots(book, new_facts), own_count, also_days)
        except LotError as exc:
            code = "insufficient_unallocated" if not complete else exc.code
            conflicts.append(
                Conflict(
                    code,
                    (
                        "a partial capture never changes the position's share count, and "
                        "its new lots need that many unallocated shares: "
                        if not complete
                        else ""
                    )
                    + str(exc),
                )
            )
        except core.NegativeQuantity as exc:
            conflicts.append(Conflict("coverage", str(exc)))
    if conflicts:
        return SymbolPlan((), tuple(conflicts), unchanged, skipped_zero, not_in_capture, target)
    return SymbolPlan(tuple(changes), (), unchanged, skipped_zero, not_in_capture, target)


_FEED_REMEDY = (
    ". On an account whose holdings come from the feed, the feed is the share count: Purser "
    "never takes a sale from a count, and the broker's closed lots record it; void the lot if "
    "it was recorded wrong"
)
_LAST = datetime.max.replace(tzinfo=UTC)  # a planned event goes after every recorded one


def _placeholder(index: int) -> UUID:
    """A stable stand-in id for a lot or event a plan would create."""
    return UUID(int=(index + 2) % (1 << 128))
