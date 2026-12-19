"""Investment performance arithmetic (issue #1344, decisions 322-324 and 344).

Pure: no I/O and no ledger. A caller builds a :class:`Series` (one entry per
day, from the day before the period through its last day) and this module
turns it into the figures the Performance views and the
``investment_performance`` tool show:

- **your gain**: end value less start value less every external flow;
- **your return** (money-weighted): Modified Dietz over the whole period while
  the period is at most a year, the yearly rate that discounts the flows
  (XIRR) after that;
- **investment return** (time-weighted): the daily chain of
  ``(V(d) - F(d)) / V(d-1)``;
- **the breakdown**: start, joined or left, money added, market gain,
  dividends and other income, fees, end; it sums to the cent;
- **a benchmark** given the same dated flows, valued from a total-return
  index;
- **a lot's total return** on its cost, in the acquisition day's shares.

Rounding is half to even everywhere, money and rates, as ``core.holdings.money``
and the net-worth and holdings read paths round.

Conventions. ``V(d)`` is a value at the end of day ``d``; a flow dated ``d``
happens before ``V(d)`` and earns nothing that day. A period ``[start, end]``
opens on ``V(start - 1)``. Money is ``Decimal`` throughout and never touches a
float (guardrail 1). Rates are fractions here (``0.0734``); the surfaces show
them as percentages. An undefined figure is ``None`` with a reason, never a
guess.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from itertools import pairwise
from typing import Literal

from purser.core.lots import anniversary

ZERO = Decimal(0)
ONE = Decimal(1)
CENT = Decimal("0.01")
MONEY = Decimal("0.0001")
DAYS_A_YEAR = Decimal(365)

# The yearly-rate solver's bracket (a fall of 99% a year to a rise of
# 1,000%), the width at which it stops, and a ceiling on its iterations:
# bisection alone narrows the 10.99-wide bracket below 1e-9 in 34 steps.
RATE_LOW = Decimal("-0.99")
RATE_HIGH = Decimal(10)
RATE_WIDTH = Decimal("1e-9")
RATE_ITERATIONS = 200
SOLVER_PRECISION = 20

# Why a figure is None. The surfaces pass these through as ``reason``.
NOTHING_INVESTED = "nothing_invested"
NO_RATE = "no_rate"
VALUE_WIPED_OUT = "value_wiped_out"
NO_VALUE = "no_value"
NO_TOTAL_RETURN = "no_total_return"
NO_BASIS = "no_basis"

Basis = Literal["whole_period", "yearly"]


@dataclass(frozen=True)
class Day:
    """One day of a scope: its end-of-day value and the flows dated that day.

    ``added`` is money or shares from outside (+ in, - out); ``joined`` is an
    account's value arriving (+) or leaving (-) tracking; both are external
    flows. ``income`` (dividends and other income) and ``fees`` (negative) are
    part of the return; they only split the market gain for the breakdown."""

    on: date
    value: Decimal
    added: Decimal = ZERO
    joined: Decimal = ZERO
    income: Decimal = ZERO
    fees: Decimal = ZERO

    @property
    def flow(self) -> Decimal:
        """The day's external flow, ``added + joined``."""
        return self.added + self.joined


class Series:
    """Consecutive days from the opening day (``start - 1``) through ``end``.

    The first day's flows are inside its value (the opening value) and are
    never counted again."""

    def __init__(self, days: Sequence[Day]) -> None:
        if not days:
            raise ValueError("a series needs at least its opening day")
        for before, after in pairwise(days):
            if after.on != before.on + timedelta(days=1):
                raise ValueError(f"series days must be consecutive ({before.on} -> {after.on})")
        self.days = tuple(days)

    @property
    def opening(self) -> date:
        return self.days[0].on

    @property
    def end(self) -> date:
        return self.days[-1].on

    @property
    def period(self) -> tuple[date, date]:
        """The period ``[start, end]`` this series covers."""
        return self.opening + timedelta(days=1), self.end

    def flows(self) -> list[tuple[date, Decimal]]:
        """The external flows after the opening day, one per day that has one."""
        return [(d.on, d.flow) for d in self.days[1:] if d.flow != 0]


@dataclass(frozen=True)
class Rate:
    """A rate as a fraction, or None with ``reason``. ``basis`` says whether it
    covers the whole period or is a yearly rate."""

    value: Decimal | None
    basis: Basis = "whole_period"
    reason: str | None = None
    on: date | None = None  # the day a chain broke (``value_wiped_out``)

    def percent(self) -> Decimal | None:
        """The rate as a percentage to two places, half to even."""
        if self.value is None:
            return None
        return (self.value * 100).quantize(CENT, rounding=ROUND_HALF_EVEN)


def none(reason: str, basis: Basis = "whole_period", on: date | None = None) -> Rate:
    return Rate(None, basis, reason, on)


def is_yearly(opening: date, end: date) -> bool:
    """A period is shown as a yearly rate once its end is after the first
    anniversary of its opening day (Feb 29 -> Feb 28, as a lot's term)."""
    return end > anniversary(opening)


def _days(a: date, b: date) -> Decimal:
    return Decimal((b - a).days)


# ---------------------------------------------------------------------------
# Money-weighted return
# ---------------------------------------------------------------------------


def modified_dietz(
    v0: Decimal, v1: Decimal, flows: Iterable[tuple[date, Decimal]], opening: date, end: date
) -> Rate:
    """The whole-period money-weighted return: gain over the average money
    invested, each flow weighted by the part of the period it was invested
    (end-of-day flows: ``(end - d) / n``)."""
    n = _days(opening, end)
    if n <= 0:
        return none(NO_VALUE)
    flows = list(flows)
    total = sum((f for _d, f in flows), ZERO)
    gain = v1 - v0 - total
    invested = v0 + sum((f * _days(d, end) / n for d, f in flows), ZERO)
    if invested <= 0:
        if v0 == 0 and v1 == 0 and not flows:
            return none(NO_VALUE)
        return none(NOTHING_INVESTED)
    return Rate(gain / invested)


def _npv(rate: Decimal, terms: Sequence[tuple[Decimal, Decimal]]) -> tuple[Decimal, Decimal]:
    """The future value at ``rate`` of ``terms`` (amount, years before the
    end), and its derivative. ``(1+r)^t`` is ``exp(t * ln(1+r))``: one ``ln``
    a call, one ``exp`` a term, all Decimal."""
    log = (ONE + rate).ln()
    value = ZERO
    slope = ZERO
    for amount, years in terms:
        grown = (years * log).exp()
        value += amount * grown
        slope += amount * years * grown / (ONE + rate)
    return value, slope


def yearly_rate(
    v0: Decimal, v1: Decimal, flows: Iterable[tuple[date, Decimal]], opening: date, end: date
) -> Rate:
    """The yearly rate ``r`` at which the opening value and every flow, grown
    to the end, equal the end value (XIRR):
    ``V0*(1+r)^(n/365) + sum F*(1+r)^((end-d)/365) - V1 = 0``.

    Bracketed on ``[RATE_LOW, RATE_HIGH]``; each step is Newton's from the
    analytic derivative, or a bisection when Newton leaves the bracket or does
    not halve it. It stops only when the bracket is narrower than
    ``RATE_WIDTH`` (after a converged Newton step it probes either side of the
    point to close the bracket) or after ``RATE_ITERATIONS``. No sign change
    at the bracket's ends is ``no_rate``. With flows of alternating sign the
    equation may have several roots; the one in the bracket is returned."""
    flows = list(flows)
    if v0 == 0 and v1 == 0 and not any(f for _d, f in flows):
        return none(NO_VALUE, "yearly")
    if v0 == 0 and all(d == end for d, f in flows if f):
        # Nothing was invested before the last day: every rate solves it
        # (the future value is identically zero), so there is no rate.
        return none(NOTHING_INVESTED, "yearly")
    with localcontext() as ctx:
        ctx.prec = SOLVER_PRECISION
        terms: list[tuple[Decimal, Decimal]] = []
        if v0 != 0:
            terms.append((v0, _days(opening, end) / DAYS_A_YEAR))
        by_day: dict[date, Decimal] = {}
        for day, amount in flows:
            by_day[day] = by_day.get(day, ZERO) + amount
        terms.extend(
            (amount, _days(day, end) / DAYS_A_YEAR) for day, amount in by_day.items() if amount
        )
        terms.append((-v1, ZERO))

        def f(r: Decimal) -> Decimal:
            return _npv(r, terms)[0]

        lo, hi = RATE_LOW, RATE_HIGH
        f_lo, f_hi = f(lo), f(hi)
        if f_lo == 0:
            return Rate(+lo, "yearly")
        if f_hi == 0:
            return Rate(+hi, "yearly")
        if (f_lo > 0) == (f_hi > 0):
            return none(NO_RATE, "yearly")
        r = (lo + hi) / 2
        for _ in range(RATE_ITERATIONS):
            if hi - lo < RATE_WIDTH:
                break
            value, slope = _npv(r, terms)
            if value == 0:
                return Rate(+r, "yearly")
            if (value > 0) == (f_lo > 0):
                lo, f_lo = r, value
            else:
                hi = r
            step = value / slope if slope != 0 else None
            candidate = r - step if step is not None else None
            if (
                candidate is not None
                and lo < candidate < hi
                and step is not None
                and abs(step) * 2 < hi - lo
            ):
                if abs(step) < RATE_WIDTH / 4:
                    # Newton has converged: close the bracket around it.
                    for probe in (candidate - RATE_WIDTH / 4, candidate + RATE_WIDTH / 4):
                        if lo < probe < hi:
                            p = f(probe)
                            if p == 0:
                                return Rate(+probe, "yearly")
                            if (p > 0) == (f_lo > 0):
                                lo, f_lo = probe, p
                            else:
                                hi = probe
                r = candidate
            else:
                r = (lo + hi) / 2
        return Rate(+((lo + hi) / 2), "yearly")


def money_weighted(
    v0: Decimal, v1: Decimal, flows: Iterable[tuple[date, Decimal]], opening: date, end: date
) -> Rate:
    """Your return: Modified Dietz for a period of at most a year, the yearly
    rate after."""
    if is_yearly(opening, end):
        return yearly_rate(v0, v1, flows, opening, end)
    return modified_dietz(v0, v1, flows, opening, end)


# ---------------------------------------------------------------------------
# Time-weighted return
# ---------------------------------------------------------------------------


def yearly(total: Decimal, days: int) -> Decimal | None:
    """A whole-period return ``total`` over ``days`` as a yearly rate, or None
    when nothing is left (``1 + total <= 0``)."""
    if ONE + total <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = SOLVER_PRECISION
        return +((ONE + total) ** (DAYS_A_YEAR / Decimal(days)) - ONE)


@dataclass(frozen=True)
class Chain:
    """The time-weighted chain: the period's return, its yearly rate once the
    period is over a year, and the running growth on every day after the
    opening (``None`` once the chain broke)."""

    total: Rate
    yearly: Rate | None
    growth: list[tuple[date, Decimal | None]]


def time_weighted(series: Series) -> Chain:
    """Chain ``k(d) = (V(d) - F(d)) / V(d-1)`` over every day with something
    invested the day before (``V(d-1) > 0``); other days are skipped. A
    factor at or below zero means the value was wiped out: the return is
    None with that day, and the running growth stops."""
    g = ONE
    linked = False
    growth: list[tuple[date, Decimal | None]] = []
    broken: date | None = None
    for before, day in pairwise(series.days):
        if broken is None and before.value > 0:
            k = (day.value - day.flow) / before.value
            if k <= 0:
                broken = day.on
            else:
                g *= k
                linked = True
        growth.append((day.on, None if broken is not None else g - ONE))
    opening, end = series.opening, series.end
    yearly_period = is_yearly(opening, end)
    if broken is not None:
        total = none(VALUE_WIPED_OUT, on=broken)
        return Chain(
            total, none(VALUE_WIPED_OUT, "yearly", broken) if yearly_period else None, growth
        )
    if not linked:
        return Chain(none(NO_VALUE), none(NO_VALUE, "yearly") if yearly_period else None, growth)
    total = Rate(g - ONE)
    if not yearly_period:
        return Chain(total, None, growth)
    rate = yearly(g - ONE, (end - opening).days)
    return Chain(
        total, Rate(rate, "yearly") if rate is not None else none(VALUE_WIPED_OUT, "yearly"), growth
    )


# ---------------------------------------------------------------------------
# The figures and the breakdown
# ---------------------------------------------------------------------------

StepKind = Literal["start", "joined", "added", "market", "income", "fees", "end"]


@dataclass(frozen=True)
class Step:
    kind: StepKind
    amount: Decimal


@dataclass(frozen=True)
class Figures:
    start_value: Decimal
    end_value: Decimal
    joined: Decimal
    added: Decimal
    income: Decimal
    fees: Decimal
    gain: Decimal
    market_gain: Decimal
    your_return: Rate
    investment_return: Chain

    @property
    def flows(self) -> Decimal:
        return self.added + self.joined


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY, rounding=ROUND_HALF_EVEN)


def figures(series: Series) -> Figures:
    """Every figure of a scope over its series' period."""
    first, last = series.days[0], series.days[-1]
    after = series.days[1:]
    joined = sum((d.joined for d in after), ZERO)
    added = sum((d.added for d in after), ZERO)
    income = sum((d.income for d in after), ZERO)
    fees = sum((d.fees for d in after), ZERO)
    gain = last.value - first.value - joined - added
    return Figures(
        start_value=_money(first.value),
        end_value=_money(last.value),
        joined=_money(joined),
        added=_money(added),
        income=_money(income),
        fees=_money(fees),
        gain=_money(gain),
        market_gain=_money(gain - income - fees),
        your_return=money_weighted(first.value, last.value, series.flows(), first.on, last.on),
        investment_return=time_weighted(series),
    )


def steps(fig: Figures) -> list[Step]:
    """Where the change came from, in cents, summing exactly: every component
    is rounded to the cent first and the market gain is what is left, so the
    rows shown always add up. ``joined`` appears only when it is not zero."""

    def cents(v: Decimal) -> Decimal:
        return v.quantize(CENT, rounding=ROUND_HALF_EVEN)

    start, end = cents(fig.start_value), cents(fig.end_value)
    joined, added = cents(fig.joined), cents(fig.added)
    income, fees = cents(fig.income), cents(fig.fees)
    market = end - start - joined - added - income - fees
    out = [Step("start", start)]
    if joined != 0:
        out.append(Step("joined", joined))
    out += [
        Step("added", added),
        Step("market", market),
        Step("income", income),
        Step("fees", fees),
        Step("end", end),
    ]
    return out


def put_in(series: Series) -> list[tuple[date, Decimal]]:
    """The dashed line, "Starting value plus money added" (decision 325): the
    opening value plus every external flow up to each day."""
    total = series.days[0].value
    out = [(series.days[0].on, total)]
    for day in series.days[1:]:
        total += day.flow
        out.append((day.on, total))
    return out


# ---------------------------------------------------------------------------
# Benchmark given the same flows (decision 324)
# ---------------------------------------------------------------------------

Index = Callable[[date], Decimal | None]


@dataclass(frozen=True)
class Benchmark:
    """The benchmark's figures given the scope's flows, or a reason."""

    end_value: Decimal | None
    gain: Decimal | None
    your_return: Rate
    difference_points: Decimal | None  # percentage points, yours less the benchmark's
    difference_value: Decimal | None  # your end value less the benchmark's
    values: list[tuple[date, Decimal]]  # the benchmark with the same deposits, each day
    growth: list[tuple[date, Decimal]]  # the benchmark's own total return from the opening


def _guarded(index: Index, first: date, last: date) -> Index:
    """``index`` for a figure over ``[first, last]``: a ``ReturnIndex`` read
    through its segment guard, so a figure spanning a gap in its data has no
    index (never two segments' levels compared)."""
    if isinstance(index, ReturnIndex):
        return index.within(first, last)
    return index


def benchmark(series: Series, index: Index, yours: Rate, *, daily: bool = True) -> Benchmark:
    """Put the opening value and every dated flow into the benchmark, valued
    from its total-return index ``index`` (a day with no index value is
    ``no_total_return``: never a price-only stand-in). ``daily=False``
    leaves out the daily values and growth (a table row needs only the
    figures): the index is then read on the flow days and the last day
    only, which is all the figures need."""
    index = _guarded(index, series.opening, series.end)
    first = series.days[0]
    base = index(first.on)
    if base is None or base <= 0:
        return _no_benchmark(NO_TOTAL_RETURN)
    units = first.value / base
    values: list[tuple[date, Decimal]] = [(first.on, _money(first.value))]
    growth: list[tuple[date, Decimal]] = []
    last = series.days[-1]
    for day in series.days[1:]:
        if not daily and not day.flow and day is not last:
            continue
        level = index(day.on)
        if level is None or level <= 0:
            return _no_benchmark(NO_TOTAL_RETURN)
        if day.flow:
            units += day.flow / level
        if daily or day is last:
            values.append((day.on, _money(units * level)))
            growth.append((day.on, level / base - ONE))
    end_value = values[-1][1]
    flows = series.flows()
    total = sum((f for _d, f in flows), ZERO)
    gain = end_value - first.value - total
    rate = money_weighted(first.value, end_value, flows, series.opening, series.end)
    points = (
        ((yours.value - rate.value) * 100).quantize(CENT, rounding=ROUND_HALF_EVEN)
        if yours.value is not None and rate.value is not None
        else None
    )
    return Benchmark(
        end_value=end_value,
        gain=_money(gain),
        your_return=rate,
        difference_points=points,
        difference_value=_money(series.days[-1].value - end_value),
        values=values if daily else [],
        growth=growth if daily else [],
    )


def benchmark_flows(
    v0: Decimal,
    v1: Decimal,
    flows: Sequence[tuple[date, Decimal]],
    opening: date,
    end: date,
    index: Index,
    yours: Rate,
) -> Benchmark:
    """The benchmark's figures (no daily lists) from a scope's opening value,
    its end value and its dated flows: what a table row needs, without a
    daily series. The index is read on the opening, each flow day and the
    end, through its segment guard."""
    index = _guarded(index, opening, end)
    base = index(opening)
    if base is None or base <= 0:
        return _no_benchmark(NO_TOTAL_RETURN)
    units = v0 / base
    total = ZERO
    for day, flow in sorted(flows):
        if not flow:
            continue
        level = index(day)
        if level is None or level <= 0:
            return _no_benchmark(NO_TOTAL_RETURN)
        units += flow / level
        total += flow
    last = index(end)
    if last is None or last <= 0:
        return _no_benchmark(NO_TOTAL_RETURN)
    end_value = _money(units * last)
    rate = money_weighted(v0, end_value, flows, opening, end)
    points = (
        ((yours.value - rate.value) * 100).quantize(CENT, rounding=ROUND_HALF_EVEN)
        if yours.value is not None and rate.value is not None
        else None
    )
    return Benchmark(
        end_value=end_value,
        gain=_money(end_value - v0 - total),
        your_return=rate,
        difference_points=points,
        difference_value=_money(v1 - end_value),
        values=[],
        growth=[],
    )


def _no_benchmark(reason: str) -> Benchmark:
    return Benchmark(None, None, none(reason), None, None, [], [])


# ---------------------------------------------------------------------------
# A holding and a lot
# ---------------------------------------------------------------------------


def holding_return(series: Series, paid_out: Decimal) -> Rate:
    """A holding's return for a row beside a benchmark: money-weighted on its
    own value and the money put in on the days its share count changed, with
    the cash it paid out (dividends) added to the end value, so dividends
    count on both sides of the comparison. One amount, no daily terms."""
    first, last = series.days[0], series.days[-1]
    return money_weighted(
        first.value, last.value + paid_out, series.flows(), series.opening, series.end
    )


def total_return(index: Index, start: date, end: date) -> Rate:
    """A security's own total return from ``start`` to ``end``, yearly once
    the span is over a year."""
    index = _guarded(index, start, end)
    a, b = index(start), index(end)
    if a is None or b is None or a <= 0:
        return none(NO_TOTAL_RETURN, "yearly" if is_yearly(start, end) else "whole_period")
    return _maybe_yearly(b / a - ONE, start, end)


def _maybe_yearly(whole: Decimal, start: date, end: date) -> Rate:
    if not is_yearly(start, end):
        return Rate(whole)
    rate = yearly(whole, (end - start).days)
    return Rate(rate, "yearly") if rate is not None else none(VALUE_WIPED_OUT, "yearly")


def lot_return(
    *,
    close_on_acquired: Decimal | None,
    basis: Decimal | None,
    quantity: Decimal,
    index: Index,
    acquired_on: date,
    end: date,
) -> Rate:
    """A lot's total return on its cost: what the lot cost per share, grown at
    the security's total return since the acquisition day.

    Computed in the acquisition day's shares: ``close_on_acquired`` is that
    day's raw close and ``basis / quantity`` the lot's original cost per
    share (its stored basis over its original quantity, never a split-adjusted
    figure). The index is split-neutral, so a split after the acquisition
    changes nothing. An unknown or zero basis is ``no_basis``."""
    if basis is None or basis <= 0 or quantity <= 0:
        return none(NO_BASIS)
    if close_on_acquired is None:
        return none(NO_TOTAL_RETURN)
    index = _guarded(index, acquired_on, end)
    a, b = index(acquired_on), index(end)
    if a is None or b is None or a <= 0:
        return none(NO_TOTAL_RETURN)
    whole = close_on_acquired / (basis / quantity) * (b / a) - ONE
    return _maybe_yearly(whole, acquired_on, end)


# ---------------------------------------------------------------------------
# A total-return index from stored factors (decision 345)
# ---------------------------------------------------------------------------


class ReturnIndex:
    """A security's total-return level on any day: the level at the newest
    chained date on or before it, within its segment. A step no source can
    take (a gap) starts a new segment at its date, at level 1: levels of two
    segments are not comparable, so a figure spanning a gap reads through
    ``within``, which gives None for it. None before the first date."""

    def __init__(
        self,
        segments: Sequence[Sequence[tuple[date, Decimal]]],
        steps: Mapping[date, Decimal | None] | None = None,
        closes: Mapping[date, Decimal] | None = None,
    ) -> None:
        self.segments = [list(points) for points in segments if points]
        # The raw close (as traded) of each stored date, where the reader
        # gave them: a split shows as a raw close ratio that differs from the
        # total return by the split's ratio.
        self.closes: dict[date, Decimal] = dict(closes or {})
        self._starts = [points[0][0] for points in self.segments]
        self._dates = [[d for d, _v in points] for points in self.segments]
        # Each stored date's step from the date before it in its segment; a
        # segment's first date has none (a gap or the very first).
        if steps is not None:
            self._steps = dict(steps)
        else:
            self._steps = {}
            for points in self.segments:
                self._steps[points[0][0]] = None
                for (_d0, a), (d1, b) in pairwise(points):
                    self._steps[d1] = b / a if a > 0 else None

    def segment(self, day: date) -> int | None:
        """The index of the segment ``day`` lies in, None before the first."""
        i = bisect_right(self._starts, day)
        return i - 1 if i else None

    def __call__(self, day: date) -> Decimal | None:
        k = self.segment(day)
        if k is None:
            return None
        points = self.segments[k]
        i = bisect_right(self._dates[k], day)
        return points[i - 1][1] if i else None

    def day_ratio(self, day: date) -> Decimal | None:
        """The security's total return from the day before ``day`` to
        ``day``: its step on a stored date, 1 on a day in between (a weekend
        carries the level), None before the first date or across a gap."""
        if not self._starts or day <= self._starts[0]:
            return None
        if day in self._steps:
            return self._steps[day]
        return ONE

    def walker(self) -> IndexWalker:
        """A cursor for reading levels on increasing days, in O(1) a step."""
        return IndexWalker(self)

    def within(self, first: date, last: date) -> Index:
        """The index for a figure over ``[first, last]``: itself when both
        days lie in one segment, else an index that has no level anywhere
        (the figure is ``no_total_return``)."""
        a, b = self.segment(first), self.segment(last)
        if a is None or a != b:
            return _nowhere
        return self

    @property
    def broken_at(self) -> list[date]:
        """The dates a new segment starts (the gaps)."""
        return self._starts[1:]


class IndexWalker:
    """Levels of a ``ReturnIndex`` read on days that never go back: each
    read advances a cursor instead of searching. ``at`` gives the segment
    and level in effect on a day (None before the first stored date)."""

    def __init__(self, index: ReturnIndex) -> None:
        closes = index.closes
        self._points = [
            (d, k, level, closes.get(d))
            for k, points in enumerate(index.segments)
            for d, level in points
        ]
        self._next = 0
        self._current: tuple[int, Decimal] | None = None
        self.close: Decimal | None = None  # the raw close in effect on the last read

    def at(self, day: date) -> tuple[int, Decimal] | None:
        points = self._points
        while self._next < len(points) and points[self._next][0] <= day:
            _d, k, level, close = points[self._next]
            self._current = (k, level)
            self.close = close
            self._next += 1
        return self._current

    @staticmethod
    def ratio(
        before: tuple[int, Decimal] | None, after: tuple[int, Decimal] | None
    ) -> Decimal | None:
        """The total return between two reads: None when either has no
        level or they lie in different segments."""
        if before is None or after is None or before[0] != after[0] or before[1] <= 0:
            return None
        return after[1] / before[1]


def _nowhere(_day: date) -> Decimal | None:
    return None


def chain_index(
    rows: Mapping[str, Mapping[date, Decimal | None]], preference: Sequence[str]
) -> ReturnIndex:
    """Chain stored factors into level segments starting at 1.

    ``rows[source][day]`` is that source's factor on ``day`` (None when the
    row has none: a manual close or the first row of an answer). The step
    from one stored date ``p`` to the next ``t`` takes the factor of the
    first source in ``preference`` that has a row on BOTH dates and a factor
    on ``t``, so a factor always spans exactly its step and two sources'
    ratios never overlap; the source is chosen step by step. A step no source
    can take starts a new segment at ``t``."""
    dates = sorted({d for source in preference for d in rows.get(source, {})})
    if not dates:
        return ReturnIndex([])
    segments: list[list[tuple[date, Decimal]]] = [[(dates[0], ONE)]]
    steps: dict[date, Decimal | None] = {dates[0]: None}
    sources = [rows.get(source, {}) for source in preference]
    for before, day in pairwise(dates):
        step: Decimal | None = None
        for mine in sources:
            if before in mine:
                found = mine.get(day)
                if found is not None:
                    step = found
                    break
        steps[day] = step
        if step is None:
            segments.append([(day, ONE)])
            continue
        segments[-1].append((day, segments[-1][-1][1] * step))
    return ReturnIndex(segments, steps)


# ---------------------------------------------------------------------------
# A blend of total-return indexes (decision 374)
# ---------------------------------------------------------------------------


def blend(
    legs: Sequence[tuple[Decimal, ReturnIndex]],
    opening: date,
    last: date,
    *,
    lookback: timedelta,
) -> ReturnIndex:
    """One index from several, each with a weight (fractions adding up to
    exactly 1), rebalanced to those weights on every stored date: "60% VTI,
    40% BND" as a benchmark.

    The base is the latest date any leg is stored on, from ``opening -
    lookback`` through ``opening``, on which every leg has a level (each
    leg's level carrying across the days it has no row); the blend is 1
    there, so it has a level on a weekend or holiday opening. No such date:
    no level at all (the figure is ``no_closes``, as for one symbol). Then
    on each date any leg is stored on, up to ``last``, the step from the
    previous such date ``p`` is ``sum(w * leg(d) / leg(p))`` (a leg with no
    row that day has a ratio of 1). When any leg's segment changes between
    ``p`` and ``d`` (a gap in its data), the blend starts a new segment at
    ``d``, so a figure spanning it has no index, as for one symbol."""
    if not legs:
        return ReturnIndex([])
    stored = sorted({d for _w, leg in legs for points in leg.segments for d, _v in points})
    floor = opening - lookback
    base = next(
        (
            d
            for d in reversed(stored)
            if floor <= d <= opening and all(leg(d) is not None for _w, leg in legs)
        ),
        None,
    )
    if base is None:
        return ReturnIndex([])
    segments: list[list[tuple[date, Decimal]]] = [[(base, ONE)]]
    previous = base
    for day in stored:
        if day <= base or day > last:
            continue
        step = ZERO
        for weight, leg in legs:
            before, after = leg(previous), leg(day)
            if (
                before is None
                or after is None
                or before <= 0
                or leg.segment(previous) != leg.segment(day)
            ):
                step = ZERO
                break
            step += weight * after / before
        if step > 0:
            segments[-1].append((day, segments[-1][-1][1] * step))
        else:
            segments.append([(day, ONE)])
        previous = day
    return ReturnIndex(segments)
