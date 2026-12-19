"""Investment performance for a scope and a period (issue #1344, decisions
322-325 and 342-346): the one service the REST route, the MCP tool and the
series resource read, so none of them does arithmetic of its own.

A scope is all investment accounts or one account (a group and a tax type
once the accounts carry them), optionally narrowed to one security (a
holding) or to one lot. A period is named (``1m 3m 6m ytd 1y 3y 5y all``) or
given by its dates; it opens on the value at the end of the day before its
first day, and is clamped forward to the first day the scope has a value
(``clamped_from``).
"""

import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased

from purser import clock
from purser.core import holdings as core
from purser.core import performance as perf
from purser.core import sampling
from purser.decimals import plain
from purser.holdings import lots as lot_service
from purser.holdings import overlay, prices
from purser.investments import allocation
from purser.investments import series as inv
from purser.ledger import LedgerError, NotFoundError
from purser.ledger.accounts import INVESTMENT_GROUPS, TAX_TREATMENTS
from purser.models import Account, LotDisposition, Position, PositionEvent, SecurityPrice
from purser.networth import CHART_INTERVALS_DAYS, CHART_MAX_POINTS

ZERO = Decimal(0)
MONEY = Decimal("0.0001")

# The periods the Performance views offer (the prototype's chips). Kept here,
# not in the net-worth chart ranges, so those charts' choices do not change.
PERIODS = ("1m", "3m", "6m", "ytd", "1y", "3y", "5y", "all")
_DAYS = {"1m": 30, "3m": 91, "6m": 182}
_YEARS = {"1y": 1, "3y": 3, "5y": 5}
BREAKDOWNS = ("account", "holding", "tax_treatment", "asset_class")
MAX_BENCHMARKS = 2


class NotHeld(LedgerError):
    """A holding the scope did not hold at any time in the period (REST 422
    with the code ``not_held``: the holding page's empty state)."""


# Why a benchmark has no figures (decision 345).
NO_PROVIDER = "no_provider"
PENDING = "pending"
NO_CLOSES = "no_closes"
# The blended benchmark (decision 374): the scope has no target, a class its
# target weights has no class ETF, or the figure is below the scope (a
# breakdown row, a holding, a lot), which the target does not measure.
NO_TARGET = "no_target"
NO_CLASS_BENCHMARK = "no_class_benchmark"
SCOPE_ONLY = "scope_only"

# The benchmark value that names "Your target mix" (decision 374). A ``:``
# cannot occur in a ticker, so no symbol is ever read as it.
TARGET_MIX = "mix:target"
TARGET_MIX_NAME = "Your target mix"
# Every surface built on the blend says this, as the mix chart says
# ``allocation.TODAYS_MIXES``: no target history is kept.
TODAYS_TARGET = "today's target applied to the whole period"
# The scopes a target belongs to (a tax type has none, decision 373).
_TARGET_SCOPES = ("all", "group", "tax_treatment", "account")


# ---------------------------------------------------------------------------
# Period and scope
# ---------------------------------------------------------------------------


def years_back(day: date, years: int) -> date:
    """The same date ``years`` earlier (Feb 29 -> Feb 28)."""
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def opening_of(period: str, end: date, first_value: date | None) -> date:
    """The opening day (the day before the first) of the named ``period``
    ending on ``end``. ``all`` opens on the scope's first value day."""
    if period in _DAYS:
        return end - timedelta(days=_DAYS[period])
    if period in _YEARS:
        return years_back(end, _YEARS[period])
    if period == "ytd":
        return end.replace(month=1, day=1) - timedelta(days=1)
    if period == "all":
        return first_value if first_value is not None else end
    raise LedgerError(f"period must be one of {', '.join(PERIODS)}")


@dataclass(frozen=True)
class Scope:
    kind: str  # all | group | tax_treatment | account | holding | lot
    accounts: list[Account]
    account_id: uuid.UUID | None = None
    symbol: str | None = None
    lot_id: uuid.UUID | None = None
    group: str | None = None
    tax_treatment: str | None = None


def scope_of(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    symbol: str | None = None,
    lot_id: uuid.UUID | None = None,
    group: str | None = None,
    tax_treatment: str | None = None,
) -> Scope:
    """The investment accounts a request covers, and how it narrows them: an
    account group (Brokerage, Retirement, Other: ``investment_group``) or a
    tax type (``tax_treatment``, decision 321), one account, a holding in
    them, or a lot."""
    if group is not None and group not in INVESTMENT_GROUPS:
        raise LedgerError(f"group must be one of {', '.join(INVESTMENT_GROUPS)}")
    if tax_treatment is not None and tax_treatment not in TAX_TREATMENTS:
        raise LedgerError(f"tax_treatment must be one of {', '.join(TAX_TREATMENTS)}")
    if account_id is not None and (group is not None or tax_treatment is not None):
        raise LedgerError("an account is its own scope: leave out group and tax_treatment")
    if lot_id is not None:
        lot = lot_service.get_lot(session, lot_id)
        position = session.get(Position, lot.position_id)
        assert position is not None
        accounts = inv.investment_accounts(session, [position.account_id])
        return Scope("lot", accounts, position.account_id, position.symbol, lot_id)
    if account_id is not None:
        if session.get(Account, account_id) is None:
            raise NotFoundError("account not found")
        accounts = inv.investment_accounts(session, [account_id])
        if not accounts:
            raise LedgerError("not an investment account")
    else:
        accounts = [
            a
            for a in inv.investment_accounts(session)
            if (group is None or a.investment_group == group)
            and (tax_treatment is None or a.tax_treatment == tax_treatment)
        ]
    if symbol is not None:
        return Scope(
            "holding",
            accounts,
            account_id,
            core.normalize_symbol(symbol),
            group=group,
            tax_treatment=tax_treatment,
        )
    if account_id is not None:
        kind = "account"
    elif group is not None:
        kind = "group"
    elif tax_treatment is not None:
        kind = "tax_treatment"
    else:
        kind = "all"
    return Scope(kind, accounts, account_id, group=group, tax_treatment=tax_treatment)


# ---------------------------------------------------------------------------
# Total-return indexes
# ---------------------------------------------------------------------------


def benchmark_symbol(raw: str) -> str:
    """A benchmark as the scope reads take it: ``mix:target`` (any case) for
    the target mix, otherwise a ticker (``core.normalize_symbol``, a
    ValueError when it is none)."""
    if raw.strip().lower() == TARGET_MIX:
        return TARGET_MIX
    return core.normalize_symbol(raw)


@dataclass(frozen=True)
class Leg:
    """One class of the blend: its target percent and its class ETF (None:
    the class has none, ``no_class_benchmark``)."""

    asset_class: str
    weight: Decimal
    symbol: str | None


@dataclass(frozen=True)
class IndexInfo:
    index: perf.ReturnIndex | None
    reason: str | None
    price_only: bool
    as_of: date | None  # the newest provider close stored
    # The blend's (decision 374): its name, its legs and TODAYS_TARGET.
    name: str | None = None
    legs: tuple[Leg, ...] = ()
    note: str | None = None


def benchmark_label(symbol: str, name: str | None, legs: Sequence[Leg]) -> str:
    """How an answer's sentence names a benchmark: the symbol, or the
    blend's name with its legs and ``TODAYS_TARGET`` ("Your target mix (60%
    VTI, 40% BND; today's target applied to the whole period)")."""
    if name is None:
        return symbol
    named = [f"{plain(leg.weight)}% {leg.symbol or leg.asset_class}" for leg in legs]
    return f"{name} ({'; '.join([', '.join(named), TODAYS_TARGET] if named else [TODAYS_TARGET])})"


def _newest(session: Session, symbol: str) -> tuple[bool, list[str], date | None]:
    """A symbol's price-only flag, its index sources and its newest close
    from them."""
    settings = prices.symbol_settings(session).get(symbol)
    price_only = prices.price_only(symbol, settings.aliases if settings is not None else None)
    sources = prices.index_sources(prices.symbol_kind(session, symbol))
    if not sources:
        return price_only, sources, None
    newest = session.execute(
        select(SecurityPrice.price_date)
        .where(SecurityPrice.symbol == symbol, SecurityPrice.source.in_(sources))
        .order_by(SecurityPrice.price_date.desc())
        .limit(1)
    ).scalar_one_or_none()
    return price_only, sources, newest


def index_info(
    session: Session, symbol: str, opening: date, end: date, *, scope: Scope | None = None
) -> IndexInfo:
    """A symbol's total-return index over the period, or why there is none.
    ``mix:target`` is the blend of ``scope``'s target (decision 374); with
    no scope, or one below a target's (a holding, a lot), it compares
    nothing: ``scope_only``."""
    if symbol == TARGET_MIX:
        return _target_info(session, opening, end, scope)
    price_only, sources, newest = _newest(session, symbol)
    if not sources:
        return IndexInfo(None, NO_PROVIDER, price_only, None)
    if newest is None:
        return IndexInfo(None, PENDING, price_only, None)
    index = prices.total_return_index(session, symbol, opening, end)
    if index(opening) is None:
        return IndexInfo(index, NO_CLOSES, price_only, newest)
    return IndexInfo(index, None, price_only, newest)


def _target_info(session: Session, opening: date, end: date, scope: Scope | None) -> IndexInfo:
    """The blended benchmark (decision 374): one ETF per class the scope's
    target weights, at that weight, rebalanced on every price date, from the
    latest day within ``INDEX_LOOKBACK`` of the opening on which every leg
    has a level. Known up to its slowest leg; price only when a leg is."""
    from purser import appsettings

    blank = IndexInfo(None, None, False, None, TARGET_MIX_NAME, (), TODAYS_TARGET)
    if scope is None or scope.kind not in _TARGET_SCOPES:
        return replace(blank, reason=SCOPE_ONLY)
    target = (
        allocation.target_of(
            session,
            account_id=scope.account_id if scope.kind == "account" else None,
            group=scope.group if scope.kind == "group" else None,
        )
        if scope.kind != "tax_treatment"
        else None
    )
    if target is None:
        return replace(blank, reason=NO_TARGET)
    etfs = appsettings.effective().price_class_benchmarks
    legs = tuple(
        Leg(cls, weight.normalize(), etfs.get(cls))
        for cls, weight in target.weights.items()
        if weight
    )
    if any(leg.symbol is None for leg in legs):
        return replace(blank, reason=NO_CLASS_BENCHMARK, legs=legs)
    symbols = sorted({leg.symbol for leg in legs if leg.symbol is not None})
    found = {symbol: _newest(session, symbol) for symbol in symbols}
    price_only = any(f[0] for f in found.values())
    if any(not f[1] for f in found.values()):
        return replace(blank, reason=NO_PROVIDER, legs=legs, price_only=price_only)
    newest = [f[2] for f in found.values()]
    if any(n is None for n in newest):
        return replace(blank, reason=PENDING, legs=legs, price_only=price_only)
    as_of = min(n for n in newest if n is not None)
    indexes = prices.total_return_indexes(session, symbols, opening, end)
    index = perf.blend(
        [(leg.weight / 100, indexes[leg.symbol]) for leg in legs if leg.symbol is not None],
        opening,
        end,
        lookback=prices.INDEX_LOOKBACK,
    )
    return replace(
        blank,
        index=index,
        reason=NO_CLOSES if index(opening) is None else None,
        legs=legs,
        price_only=price_only,
        as_of=as_of,
    )


# ---------------------------------------------------------------------------
# The result
# ---------------------------------------------------------------------------


@dataclass
class BenchmarkResult:
    symbol: str
    price_only: bool
    as_of: date | None
    figures: perf.Benchmark | None
    reason: str | None
    rate: perf.Rate | None = None  # a lot's benchmark: its total return over the lot's days
    # The blend's (decision 374): "Your target mix", its legs, TODAYS_TARGET.
    name: str | None = None
    legs: tuple[Leg, ...] = ()
    note: str | None = None

    @property
    def label(self) -> str:
        return benchmark_label(self.symbol, self.name, self.legs)


def _result(
    symbol: str,
    info: IndexInfo,
    figures: perf.Benchmark | None,
    reason: str | None,
    rate: perf.Rate | None = None,
) -> BenchmarkResult:
    return BenchmarkResult(
        symbol,
        info.price_only,
        info.as_of,
        figures,
        reason,
        rate,
        name=info.name,
        legs=info.legs,
        note=info.note,
    )


@dataclass
class Row:
    kind: str  # account | holding | tax_treatment | asset_class | other
    key: str  # account id, symbol, tax type, asset class, or "other"
    name: str
    since: date | None
    start_value: Decimal
    money_added: Decimal
    gain: Decimal
    end_value: Decimal
    your_return: perf.Rate | None
    vs_benchmark_points: Decimal | None
    reason: str | None = None
    joined: Decimal = ZERO  # an account joining (+) or leaving (-) tracking
    # A holding row: what its shares paid out to cash, inside its gain (None
    # without total-return data), and its one account when one holds it.
    paid_out: Decimal | None = None
    account_id: uuid.UUID | None = None


@dataclass
class HoldingResult:
    gain_on_it: Decimal
    money_added: Decimal
    paid_out: Decimal | None
    security_return: perf.Rate
    row_return: perf.Rate
    price_only: bool
    reason: str | None
    # The days its share count changed (or its account joined or left), with
    # what was put in (+) or taken out (-): the chart's buy and sell marks.
    changes: list[tuple[date, Decimal]] = field(default_factory=list)
    # The first benchmark's own total return over the same span, and the
    # security's return less it in points: the security against the market.
    benchmark_return: perf.Rate | None = None
    security_vs_benchmark_points: Decimal | None = None


@dataclass
class LotResult:
    acquired_on: date
    remaining: Decimal
    remaining_basis: Decimal | None
    unrealized_gain: Decimal | None
    total_return: perf.Rate
    benchmark_return: perf.Rate | None


@dataclass
class Point:
    on: date
    value: Decimal
    put_in: Decimal
    gain: Decimal  # value less put_in: the day card's gain
    growth: Decimal | None
    benchmarks: list[tuple[Decimal | None, Decimal | None]]  # (value, growth)
    # A holding's chart (#1344 D2): the close in effect that day, raw, and
    # the security's own total return from the opening (its Growth % line).
    price: Decimal | None = None
    security_growth: Decimal | None = None


@dataclass
class Result:
    scope: Scope
    start: date
    end: date
    opening: date
    clamped_from: date | None
    figures: perf.Figures | None
    steps: list[perf.Step]
    benchmarks: list[BenchmarkResult]
    rows: list[Row] = field(default_factory=list)
    holding: HoldingResult | None = None
    lot: LotResult | None = None
    points: list[Point] = field(default_factory=list)
    uncategorized_in: Decimal = ZERO
    uncategorized_out: Decimal = ZERO
    uncategorized_rows: int = 0
    daily: perf.Series | None = None  # the full daily series (the resource)


def _money(value: Decimal) -> Decimal:
    return value.quantize(MONEY)


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


def compute(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    symbol: str | None = None,
    lot_id: uuid.UUID | None = None,
    group: str | None = None,
    tax_treatment: str | None = None,
    period: str | None = "1y",
    start: date | None = None,
    end: date | None = None,
    benchmarks: Sequence[str] | None = None,
    breakdown: str | None = None,
    chart: bool = False,
) -> Result:
    """Every figure of a scope over a period (decision 346)."""
    today = clock.ledger_today()
    end = end or today
    if end > today:
        raise LedgerError("end cannot be after today")
    if breakdown is not None and breakdown not in BREAKDOWNS:
        raise LedgerError(f"breakdown must be one of {', '.join(BREAKDOWNS)}")
    if breakdown is not None and (symbol is not None or lot_id is not None):
        raise LedgerError("breakdown applies to accounts, not to a holding or a lot")
    scope = scope_of(
        session,
        account_id=account_id,
        symbol=symbol,
        lot_id=lot_id,
        group=group,
        tax_treatment=tax_treatment,
    )
    wanted = [benchmark_symbol(s) for s in (benchmarks or [])]
    if benchmarks is None:
        from purser import appsettings

        wanted = list(appsettings.effective().price_benchmarks[:1])
    if len(wanted) > MAX_BENCHMARKS:
        raise LedgerError(f"at most {MAX_BENCHMARKS} benchmarks")

    if scope.kind == "lot":
        return _lot_result(session, scope, end, wanted)

    first_value = inv.first_value_day(session, scope.accounts)
    if start is not None:
        opening = start - timedelta(days=1)
    else:
        opening = opening_of(period or "1y", end, first_value)
    clamped_from: date | None = None
    if first_value is not None and opening < first_value:
        clamped_from = opening + timedelta(days=1)
        opening = first_value
    if opening >= end:
        opening = end - timedelta(days=1)
    first_day = opening + timedelta(days=1)
    indexes = {
        symbol_: index_info(session, symbol_, opening, end, scope=scope) for symbol_ in wanted
    }

    if scope.kind == "holding":
        return _holding_result(
            session, scope, first_day, end, opening, clamped_from, indexes, chart
        )

    found = inv.scope_series(session, scope.accounts, first_day, end)
    # Its own span: to the day before it closed, when every account did.
    series = own_span(found.series.days, found.accounts) or found.series
    fig = perf.figures(series)
    bench = [_benchmark(series, fig.your_return, s, info) for s, info in indexes.items()]
    result = Result(
        scope=scope,
        start=series.opening + timedelta(days=1),
        end=series.end,
        opening=series.opening,
        clamped_from=clamped_from,
        figures=fig,
        steps=perf.steps(fig),
        benchmarks=bench,
        uncategorized_in=found.uncategorized_in,
        uncategorized_out=found.uncategorized_out,
        uncategorized_rows=found.uncategorized_rows,
        daily=series,
    )
    first_index = next(iter(indexes.values()), None)
    if wanted and wanted[0] == TARGET_MIX:
        # The target measures the scope, not the rows within it (decision 374).
        first_index = IndexInfo(None, SCOPE_ONLY, False, None)
    if breakdown == "account":
        result.rows = _account_rows(session, found, opening, first_index)
    elif breakdown == "tax_treatment":
        result.rows = _tax_rows(found, scope, first_day, end, opening, first_index)
    elif breakdown == "holding":
        result.rows = _holding_rows(
            session, scope, first_day, series.end, opening, fig, first_index
        )
    elif breakdown == "asset_class":
        result.rows = _class_rows(session, scope, first_day, series.end, opening, fig, first_index)
    if chart:
        result.points = _points(series, fig, bench)
    return result


def _benchmark(s: perf.Series, yours: perf.Rate, symbol: str, info: IndexInfo) -> BenchmarkResult:
    if info.index is None or info.reason is not None:
        return _result(symbol, info, None, info.reason)
    figures = perf.benchmark(s, info.index, yours)
    reason = figures.your_return.reason if figures.end_value is None else None
    return _result(symbol, info, figures, reason)


def own_span(days: Sequence[perf.Day], accounts: Sequence[inv.AccountSeries]) -> perf.Series | None:
    """``days`` over the accounts' own span inside them: from the later of
    the period's opening and their first value day (that day's value is the
    opening value, as a scope's own read clamps), to the earlier of the
    period's end and the day before the last of them closed (when every one
    did). A row, a scope's own read and a portfolio account line all figure
    over it, so a row that joined or left partway is never stretched over
    the whole period (whole-period or yearly follows the span). None when
    they hold nothing in the period."""
    first = days[0].on
    span = own_dates(
        first, days[-1].on, [a.starts_on for a in accounts], [a.closed_on for a in accounts]
    )
    if span is None:
        return None
    opening, last = span
    return perf.Series(days[(opening - first).days : (last - first).days + 1])


def own_dates(
    first: date, last: date, starts: Sequence[date | None], closes: Sequence[date | None]
) -> tuple[date, date] | None:
    """The opening and last day of :func:`own_span` for accounts with these
    start days and close dates, inside ``[first, last]``; None when they hold
    nothing in it. The allocation history samples the same days (#1345)."""
    known = [s for s in starts if s is not None]
    if not known:
        return None
    opening = max(first, min(known))
    if closes and all(c is not None for c in closes):
        last = min(last, max(c for c in closes if c is not None) - timedelta(days=1))
    if opening >= last:
        opening = last - timedelta(days=1)
    if opening < first or last <= first:
        return None
    return opening, last


@dataclass(frozen=True)
class HeldSpan:
    """A holding's own span inside the period (review, blocker): it opens on
    the first day it is held when it held nothing at the opening, and ends on
    the day it was sold out when it holds nothing at the end, so a holding
    bought or sold partway is never figured over days it was not held."""

    opening: date
    end: date
    opening_value: Decimal
    end_value: Decimal
    flows: list[tuple[date, Decimal]]


def held_span(parts: Sequence[inv._Walked], opening: date, end: date) -> HeldSpan:
    """The span of a holding's parts (one account's, or a security's across
    several), from each part's value changes."""
    moves: dict[date, Decimal] = defaultdict(lambda: ZERO)
    flows_by: dict[date, Decimal] = defaultdict(lambda: ZERO)
    for part in parts:
        before = ZERO
        for day, value in part.changes:
            moves[day] += value - before
            before = value
        for day, amount in part.flows.items():
            flows_by[day] += amount
    days = sorted(moves)
    values: list[tuple[date, Decimal]] = []
    running = ZERO
    for day in days:
        running += moves[day]
        values.append((day, running))

    def value_at(day: date) -> Decimal:
        found = ZERO
        for on, value in values:
            if on > day:
                break
            found = value
        return found

    start, stop = opening, end
    bought = False
    if value_at(opening) == 0:
        start = next((d for d, v in values if d > opening and v != 0), opening)
        bought = start != opening
    if value_at(end) == 0:
        held = [d for d, v in values if start <= d <= end and v != 0]
        if held:
            stop = next((d for d, _v in values if d > held[-1]), end)  # the day it was sold
    if start >= stop:
        start = max(opening, stop - timedelta(days=1))
    return HeldSpan(
        start,
        stop,
        # Bought in the period: it opens on what its first day put in (what
        # the first buy paid), so that day's gain against the close is the
        # holding's, as its row counts it (second review of #1344 D2).
        flows_by[start] if bought and flows_by.get(start) else value_at(start),
        value_at(stop),
        sorted((d, f) for d, f in flows_by.items() if f and start < d <= stop),
    )


def held_series(s: perf.Series) -> perf.Series:
    """A holding's daily series over its own span (``held_span``'s rule)."""
    days = list(s.days)
    i, j = 0, len(days) - 1
    if days[0].value == 0:
        i = next((k for k, d in enumerate(days) if k > 0 and d.value != 0), 0)
        if i and days[i].flow:
            # It opens on what its first day put in (``held_span``).
            days[i] = replace(days[i], value=days[i].flow)
    if days[-1].value == 0:
        last = max((k for k, d in enumerate(days) if k >= i and d.value != 0), default=None)
        if last is not None:
            j = min(last + 1, len(days) - 1)
    if i >= j:
        i = max(0, j - 1)
    return perf.Series(days[i : j + 1])


def _vs(s: perf.Series, rate: perf.Rate, info: IndexInfo | None) -> Decimal | None:
    if info is None or info.index is None or info.reason is not None or rate.value is None:
        return None
    return perf.benchmark(s, info.index, rate, daily=False).difference_points


def _tax_rows(
    found: inv.ScopeSeries,
    scope: Scope,
    first_day: date,
    end: date,
    opening: date,
    info: IndexInfo | None,
) -> list[Row]:
    """One row per tax type (decision 321): its accounts' days summed."""
    treatment = {a.id: a.tax_treatment for a in scope.accounts}
    rows = []
    for tax in TAX_TREATMENTS:
        mine = [a for a in found.accounts if treatment.get(a.account_id) == tax]
        if not mine:
            continue
        whole = inv.sum_series(mine, first_day, end)
        if all(d.value == 0 and d.flow == 0 for d in whole.days):
            continue
        s = own_span(whole.days, mine)
        if s is None:
            continue
        fig = perf.figures(s)
        rows.append(
            Row(
                kind="tax_treatment",
                key=tax,
                name=tax,
                since=None,
                start_value=fig.start_value,
                money_added=fig.added,
                joined=fig.joined,
                gain=fig.gain,
                end_value=fig.end_value,
                your_return=fig.your_return,
                vs_benchmark_points=_vs(s, fig.your_return, info),
                reason=fig.your_return.reason,
            )
        )
    rows.sort(key=lambda r: r.end_value, reverse=True)
    return rows


def _account_rows(
    session: Session, found: inv.ScopeSeries, opening: date, info: IndexInfo | None
) -> list[Row]:
    names = {
        a.id: a.name
        for a in inv.investment_accounts(session, [a.account_id for a in found.accounts])
    }
    rows = []
    for account in found.accounts:
        if all(d.value == 0 and d.flow == 0 for d in account.days):
            continue
        s = own_span(account.days, [account])
        if s is None:
            continue
        fig = perf.figures(s)
        rows.append(
            Row(
                kind="account",
                key=str(account.account_id),
                name=names.get(account.account_id, ""),
                since=account.starts_on
                if account.starts_on and account.starts_on > opening
                else None,
                start_value=fig.start_value,
                money_added=fig.added,
                joined=fig.joined,
                gain=fig.gain,
                end_value=fig.end_value,
                your_return=fig.your_return,
                vs_benchmark_points=_vs(s, fig.your_return, info),
                reason=fig.your_return.reason,
            )
        )
    rows.sort(key=lambda r: r.end_value, reverse=True)
    return rows


def _index_of(session: Session, opening: date, end: date) -> inv.IndexOf:
    """Each held security's total-return index, read in one statement for
    every holder; a plan fund with no ticker answers price only."""

    def prepare(symbols: list[str]) -> Callable[[str], tuple[perf.ReturnIndex | None, bool]]:
        tickers = {s: overlay.normalized(s) for s in symbols}
        indexes = prices.total_return_indexes(
            session, [t for t in tickers.values() if t is not None], opening, end
        )

        def index_of(symbol: str) -> tuple[perf.ReturnIndex | None, bool]:
            ticker = tickers.get(symbol)
            if ticker is None:
                return None, True  # a plan fund: the feed's own price
            index = indexes[ticker]
            return (index if index.segments else None), False

        return index_of

    return prepare


def _holding_rows(
    session: Session,
    scope: Scope,
    first_day: date,
    end: date,
    opening: date,
    total: perf.Figures,
    info: IndexInfo | None,
) -> list[Row]:
    held = inv.holding_series(
        session, scope.accounts, first_day, end, index_of=_index_of(session, opening, end)
    )
    names = _security_names(session, [a.id for a in scope.accounts])
    rows = []
    start_sum = added_sum = joined_sum = gain_sum = end_sum = ZERO
    for symbol, h in held.items():
        if h.opening_value == 0 and h.end_value == 0 and not h.flows:
            continue
        span = held_span(list(h.parts.values()), opening, end)
        rate, reason, vs = _held_return(
            span, h.paid_out or ZERO, h.paid_out is not None, h.reason, info
        )
        # Its gain counts what it paid out to cash, as its return does.
        gain = _money(h.gain + (h.paid_out or ZERO))
        rows.append(
            Row(
                kind="holding",
                key=symbol,
                name=names.get(symbol) or symbol,
                since=None,
                start_value=_money(h.opening_value),
                money_added=_money(h.added),
                joined=_money(h.joined),
                gain=gain,
                end_value=_money(h.end_value),
                your_return=rate,
                vs_benchmark_points=vs,
                reason=reason,
                paid_out=_money(h.paid_out) if h.paid_out is not None else None,
                account_id=next(iter(h.parts)) if len(h.parts) == 1 else None,
            )
        )
        start_sum += _money(h.opening_value)
        added_sum += _money(h.added)
        joined_sum += _money(h.joined)
        gain_sum += gain
        end_sum += _money(h.end_value)
    rows.sort(key=lambda r: r.end_value, reverse=True)
    # Cash and everything else the holdings do not carry (income, fees,
    # transfers, true-ups), so the rows add up to the scope.
    rows.append(
        Row(
            kind="other",
            key="other",
            name="Cash and other",
            since=None,
            start_value=_money(total.start_value - start_sum),
            money_added=_money(total.added - added_sum),
            joined=_money(total.joined - joined_sum),
            gain=_money(total.gain - gain_sum),
            end_value=_money(total.end_value - end_sum),
            your_return=None,
            vs_benchmark_points=None,
        )
    )
    return rows


def _held_return(
    span: HeldSpan, paid_out: Decimal, known: bool, reason: str | None, info: IndexInfo | None
) -> tuple[perf.Rate, str | None, Decimal | None]:
    """A holding row's return over its own span (money-weighted, with what
    it paid out in its end value), why it has none, and its points against
    the first benchmark given the same flows. ``known``: every part of
    ``paid_out`` is known (else it is the known parts' sum)."""
    rate = perf.money_weighted(
        span.opening_value, span.end_value + paid_out, span.flows, span.opening, span.end
    )
    reason = reason or rate.reason
    vs: Decimal | None = None
    if not known:
        # Without what it paid out, its return is price only: no fair
        # comparison with a total-return benchmark.
        reason = reason or perf.NO_TOTAL_RETURN
    elif info is not None and info.index is not None and info.reason is None:
        vs = perf.benchmark_flows(
            span.opening_value,
            span.end_value + paid_out,
            span.flows,
            span.opening,
            span.end,
            info.index,
            rate,
        ).difference_points
    return rate, reason, vs


def _split(part: inv._Walked, weights: dict[str, Decimal]) -> dict[str, inv._Walked]:
    """One account's part of a holding (one line) split by its mix into a
    part per class: its figures by ``allocation.split_parts``, so each
    line's parts add up to it exactly, as the Holdings and Allocation reads
    split a line; its dated values and flows (the return's) scaled."""
    figures = {
        name: allocation.split_parts(getattr(part, name), weights)
        for name in ("opening_value", "end_value", "added", "joined")
    }
    paid = allocation.split_parts(part.paid_out, weights) if part.paid_out is not None else None
    out = {}
    for cls, weight in weights.items():
        f = weight / 100
        scaled = inv._Walked(
            opening_value=figures["opening_value"][cls],
            end_value=figures["end_value"][cls],
            added=figures["added"][cls],
            joined=figures["joined"][cls],
            paid_out=paid[cls] if paid is not None else None,
            reason=part.reason,
            changes=[(d, v * f) for d, v in part.changes],
        )
        for day, amount in part.flows.items():
            scaled.flows[day] = amount * f
        out[cls] = scaled
    return out


def _class_rows(
    session: Session,
    scope: Scope,
    first_day: date,
    end: date,
    opening: date,
    total: perf.Figures,
    info: IndexInfo | None,
) -> list[Row]:
    """One row per asset class (#1345, plan 2.4), from the by-holding pass:
    each holding's account lines split by its mix (``mix_of``'s order) as
    ``_split`` splits them, and summed; the gain derived from the sums (end -
    start - added - joined + what was paid out, the known part of it when
    some is unknown), the return money-weighted on the summed flows. The
    scope's residual (account cash, income, fees, true-ups) joins the Cash
    row, which has no return of its own, so the rows add up to the scope.
    Class order, Unclassified last; a class with nothing is left out."""
    held = inv.holding_series(
        session, scope.accounts, first_day, end, index_of=_index_of(session, opening, end)
    )
    stored, crypto = allocation.mixes(session), allocation.crypto_keys(session)
    parts: dict[str, list[inv._Walked]] = defaultdict(list)
    for symbol, h in held.items():
        if h.opening_value == 0 and h.end_value == 0 and not h.flows:
            continue
        mix = allocation.mix_of(allocation.mix_key(symbol), stored, crypto)
        for line in h.parts.values():
            for cls, split in _split(line, mix.weights).items():
                parts[cls].append(split)
    rows: dict[str, Row] = {}
    for cls, walked in parts.items():
        # What was paid out, from the lines that know it; the row's own
        # paid_out only when every line does.
        paid = sum((p.paid_out for p in walked if p.paid_out is not None), ZERO)
        known = all(p.paid_out is not None for p in walked)
        start_value = _money(sum((p.opening_value for p in walked), ZERO))
        added = _money(sum((p.added for p in walked), ZERO))
        joined = _money(sum((p.joined for p in walked), ZERO))
        end_value = _money(sum((p.end_value for p in walked), ZERO))
        span = held_span(walked, opening, end)
        rate, reason, vs = _held_return(
            span, paid, known, next((p.reason for p in walked if p.reason), None), info
        )
        rows[cls] = Row(
            kind="asset_class",
            key=cls,
            name=allocation.ASSET_CLASS_NAMES[cls],
            since=None,
            start_value=start_value,
            money_added=added,
            joined=joined,
            gain=end_value - start_value - added - joined + _money(paid),
            end_value=end_value,
            your_return=rate,
            vs_benchmark_points=vs,
            reason=reason,
            paid_out=_money(paid) if known else None,
        )
    # The residual, in the Cash row: named "Cash", its end value is the
    # Allocation tab's Cash class, which carries the account cash too.
    cash = Row(
        kind="asset_class",
        key="cash",
        name=allocation.ASSET_CLASS_NAMES["cash"],
        since=None,
        start_value=_money(total.start_value - sum((r.start_value for r in rows.values()), ZERO)),
        money_added=_money(total.added - sum((r.money_added for r in rows.values()), ZERO)),
        joined=_money(total.joined - sum((r.joined for r in rows.values()), ZERO)),
        gain=_money(total.gain - sum((r.gain for r in rows.values()), ZERO)),
        end_value=_money(total.end_value - sum((r.end_value for r in rows.values()), ZERO)),
        your_return=None,
        vs_benchmark_points=None,
    )
    held_cash = rows.get("cash")
    if held_cash is not None:
        cash.start_value += held_cash.start_value
        cash.money_added += held_cash.money_added
        cash.joined += held_cash.joined
        cash.gain += held_cash.gain
        cash.end_value += held_cash.end_value
    if any((cash.start_value, cash.money_added, cash.joined, cash.gain, cash.end_value)):
        rows["cash"] = cash
    else:
        rows.pop("cash", None)
    order = [*allocation.CLASSES, allocation.UNCLASSIFIED]
    return [rows[c] for c in order if c in rows]


def _security_names(session: Session, account_ids: list[uuid.UUID]) -> dict[str, str]:
    """Each symbol's name as a position of these accounts records it (the
    oldest position's), for the breakdown by holding."""
    out: dict[str, str] = {}
    for symbol, name in session.execute(
        select(Position.symbol, Position.name)
        .where(Position.account_id.in_(account_ids), Position.name.is_not(None))
        .order_by(Position.opened_on, Position.id)
    ):
        if name:
            out.setdefault(symbol, name)
    return out


def _holding_result(
    session: Session,
    scope: Scope,
    first_day: date,
    end: date,
    opening: date,
    clamped_from: date | None,
    indexes: dict[str, IndexInfo],
    chart: bool,
) -> Result:
    assert scope.symbol is not None
    held = inv.holding_series(
        session,
        scope.accounts,
        first_day,
        end,
        index_of=_index_of(session, opening, end),
        symbol=scope.symbol,
        daily=True,
    )
    h = held.get(scope.symbol)
    if h is None:
        raise NotHeld(f"{scope.symbol} is not held in this scope over the period")
    assert h.series is not None
    series = held_series(h.series)  # its own span
    bought = h.series.days[0].value == 0 and series.opening > h.series.opening
    if series.opening > opening:
        clamped_from = clamped_from or first_day
    opening, end = series.opening, series.end
    fig = perf.figures(series)
    row_rate = perf.holding_return(series, h.paid_out or ZERO)
    ticker = overlay.normalized(scope.symbol)
    own = index_info(session, ticker, opening, end) if ticker is not None else None
    security = (
        perf.total_return(own.index, opening, end)
        if own is not None and own.index is not None and own.reason is None
        else perf.none(
            perf.NO_TOTAL_RETURN, "yearly" if perf.is_yearly(opening, end) else "whole_period"
        )
    )
    bench = [_benchmark(series, row_rate, s, info) for s, info in indexes.items()]
    first_info = next(iter(indexes.values()), None)
    market: perf.Rate | None = None
    if first_info is not None:
        market = (
            perf.total_return(first_info.index, opening, end)
            if first_info.index is not None and first_info.reason is None
            else perf.none(first_info.reason or perf.NO_TOTAL_RETURN, security.basis)
        )
    versus = (
        ((security.value - market.value) * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        if market is not None and security.value is not None and market.value is not None
        else None
    )
    for b in bench:
        if b.figures is None:
            continue
        if h.paid_out is None:
            # Price only without what it paid out: not comparable.
            b.figures = replace(b.figures, difference_points=None)
            b.reason = b.reason or perf.NO_TOTAL_RETURN
        else:
            b.figures = replace(
                b.figures,
                difference_value=_money(
                    series.days[-1].value + h.paid_out - (b.figures.end_value or ZERO)
                ),
            )
    result = Result(
        scope=scope,
        start=opening + timedelta(days=1),
        end=end,
        opening=opening,
        clamped_from=clamped_from,
        figures=fig,
        steps=perf.steps(fig),
        benchmarks=bench,
        holding=HoldingResult(
            # What it paid out to cash counts, as its return counts it.
            gain_on_it=_money(fig.gain + (h.paid_out or ZERO)),
            # Bought in the period, its opening is what its first day put in.
            money_added=_money(fig.added + fig.joined + (series.days[0].value if bought else ZERO)),
            paid_out=h.paid_out,
            security_return=security,
            row_return=row_rate,
            price_only=h.price_only,
            reason=h.reason,
            changes=[(d.on, _money(d.flow)) for d in series.days[1:] if d.flow],
            benchmark_return=market,
            security_vs_benchmark_points=versus,
        ),
        daily=series,
    )
    if chart:
        result.points = _points(series, fig, bench)
        _security_lines(session, result.points, ticker or scope.symbol, own, opening, end)
    return result


def _security_lines(
    session: Session,
    points: list[Point],
    symbol: str,
    own: IndexInfo | None,
    opening: date,
    end: date,
) -> None:
    """A holding's Price and Growth % lines on its chart points: the raw
    close in effect each day (the newest stored close on or before it, one
    entered by hand first on a tie) and the security's total return since
    the opening, null where it has no data."""
    index: perf.Index | None = None
    if own is not None and own.index is not None and own.reason is None:
        index = own.index.within(opening, end)
    base = index(opening) if index is not None else None
    closes = closes_in_effect(session, symbol, [opening, *(p.on for p in points)])
    for point in points:
        point.price = closes[point.on]
        if index is not None and base is not None and base > 0:
            level = index(point.on)
            point.security_growth = level / base - 1 if level is not None else None


def closes_in_effect(
    session: Session, symbol: str, days: Sequence[date]
) -> dict[date, Decimal | None]:
    """The raw close in effect on each of ``days`` (the newest stored close
    on or before it, one entered by hand first on a tie), in two reads: the
    close in effect on the first day, then every close after it."""
    if not days:
        return {}
    ordered = sorted(set(days))
    current = _close_on(session, symbol, ordered[0])
    rows = session.execute(
        select(SecurityPrice.price_date, SecurityPrice.source, SecurityPrice.close).where(
            SecurityPrice.symbol == symbol,
            SecurityPrice.price_date > ordered[0],
            SecurityPrice.price_date <= ordered[-1],
        )
    ).all()
    best: dict[date, tuple[int, Decimal]] = {}
    for day, source, close in rows:
        rank = core.source_rank(source)
        if day not in best or rank < best[day][0]:
            best[day] = (rank, Decimal(close))
    dated = sorted(best.items())
    out: dict[date, Decimal | None] = {}
    k = 0
    for day in ordered:
        while k < len(dated) and dated[k][0] <= day:
            current = dated[k][1][1]
            k += 1
        out[day] = current
    return out


@dataclass(frozen=True)
class LotReturn:
    """A lot's total return on its cost and the benchmark's total return
    over the same days, from its purchase to today or to its sale."""

    total_return: perf.Rate
    benchmark_return: perf.Rate | None


def lot_returns(
    session: Session,
    symbol: str,
    views: Sequence[lot_service.LotView],
    benchmark: str | None,
    today: date,
) -> dict[uuid.UUID, LotReturn]:
    """Each lot's total return (decision 324) and ``benchmark``'s, over the
    lot's own span: from its acquisition to today, or to its last sale when
    it is closed. Each index and the acquisition days' closes are read once
    for all of them (the holding page's Lots card, #1344 D2)."""
    if not views:
        return {}
    ends = _sold_out_on(session, [v.lot.id for v in views if v.status == "closed"])
    spans = {v.lot.id: (v.lot.acquired_on, ends.get(v.lot.id, today)) for v in views}
    first = min(a for a, _e in spans.values()) - timedelta(days=1)
    last = max(e for _a, e in spans.values())
    own = index_info(session, symbol, first, last)
    own_index: perf.Index = own.index if own.index is not None else _no_index
    bench = index_info(session, benchmark, first, last) if benchmark is not None else None
    closes = closes_in_effect(session, symbol, [a for a, _e in spans.values()])
    factors = lot_service.acquired_factors(session, sorted({v.lot.position_id for v in views}))
    out: dict[uuid.UUID, LotReturn] = {}
    for view in views:
        lot = view.lot
        acquired, end = spans[lot.id]
        rate: perf.Rate | None = None
        if bench is not None:
            rate = (
                perf.total_return(bench.index, acquired, end)
                if bench.index is not None
                else perf.none(
                    bench.reason or perf.NO_TOTAL_RETURN,
                    "yearly" if perf.is_yearly(acquired, end) else "whole_period",
                )
            )
        out[lot.id] = LotReturn(
            total_return=perf.lot_return(
                close_on_acquired=_in_lot_shares(closes[acquired], factors.get(lot.id)),
                basis=Decimal(lot.cost_basis) if lot.cost_basis is not None else None,
                quantity=Decimal(lot.quantity),
                index=own_index,
                acquired_on=acquired,
                end=end,
            ),
            benchmark_return=rate,
        )
    return out


def _in_lot_shares(close: Decimal | None, factor: Fraction | None) -> Decimal | None:
    """The acquisition day's raw close in the lot's own shares: divided by
    the splits between that day and the day the lot counts from."""
    if close is None or factor is None or factor == 1:
        return close
    return close * factor.denominator / factor.numerator


def _sold_out_on(session: Session, lot_ids: list[uuid.UUID]) -> dict[uuid.UUID, date]:
    """The day each closed lot's last share left: its newest disposition
    whose event was not reversed."""
    if not lot_ids:
        return {}
    reversal = aliased(PositionEvent)
    rows = session.execute(
        select(LotDisposition.lot_id, func.max(LotDisposition.disposed_on))
        .where(
            LotDisposition.lot_id.in_(lot_ids),
            ~exists().where(reversal.reverses_id == LotDisposition.event_id),
            LotDisposition.voided_at.is_(None),  # a voided closed lot (decision 366)
        )
        .group_by(LotDisposition.lot_id)
    ).all()
    return {lot_id: day for lot_id, day in rows if lot_id is not None}


def _close_on(session: Session, symbol: str, day: date) -> Decimal | None:
    """The close in effect on ``day``, raw (as traded that day): the newest
    stored close dated on or before it, a manual one first on a tie."""
    rows = session.execute(
        select(SecurityPrice.price_date, SecurityPrice.source, SecurityPrice.close)
        .where(SecurityPrice.symbol == symbol, SecurityPrice.price_date <= day)
        .order_by(SecurityPrice.price_date.desc())
        .limit(8)
    ).all()
    if not rows:
        return None
    newest = rows[0][0]
    same = [r for r in rows if r[0] == newest]
    same.sort(key=lambda r: core.source_rank(r[1]))
    return Decimal(same[0][2])


def _no_index(_day: date) -> Decimal | None:
    return None


def _lot_result(session: Session, scope: Scope, end: date, wanted: list[str]) -> Result:
    """A lot since it was acquired: its unrealized gain in dollars (price
    and tax basis) and its total return on its cost, against the
    benchmark's total return over the same days (decision 324). Figured to
    today's remaining shares."""
    assert scope.lot_id is not None and scope.symbol is not None
    view = lot_service.lot_detail(session, scope.lot_id).view
    lot = view.lot
    acquired = lot.acquired_on
    if view.status == "closed":
        # Its own span, as the Lots card reads it: to the day it was sold out.
        end = _sold_out_on(session, [lot.id]).get(lot.id, end)
    close_end = _close_on(session, scope.symbol, end)
    unrealized = (
        _money(view.remaining * close_end - view.remaining_basis)
        if close_end is not None and view.remaining_basis is not None
        else None
    )
    own = index_info(session, scope.symbol, acquired - timedelta(days=1), end)
    own_index: perf.Index = own.index if own.index is not None else _no_index
    factor = lot_service.acquired_factors(session, [lot.position_id]).get(lot.id)
    total = perf.lot_return(
        close_on_acquired=_in_lot_shares(_close_on(session, scope.symbol, acquired), factor),
        basis=Decimal(lot.cost_basis) if lot.cost_basis is not None else None,
        quantity=Decimal(lot.quantity),
        index=own_index,
        acquired_on=acquired,
        end=end,
    )
    bench: list[BenchmarkResult] = []
    first_rate: perf.Rate | None = None
    for symbol in wanted:
        info = index_info(session, symbol, acquired - timedelta(days=1), end)
        if info.index is None or info.reason is not None:
            bench.append(_result(symbol, info, None, info.reason))
            continue
        rate = perf.total_return(info.index, acquired, end)
        first_rate = first_rate or rate
        bench.append(_result(symbol, info, None, rate.reason, rate))
    return Result(
        scope=scope,
        start=acquired,
        end=end,
        opening=acquired,
        clamped_from=None,
        figures=None,
        steps=[],
        benchmarks=bench,
        lot=LotResult(
            acquired_on=acquired,
            remaining=Decimal(view.remaining),
            remaining_basis=Decimal(view.remaining_basis)
            if view.remaining_basis is not None
            else None,
            unrealized_gain=unrealized,
            total_return=total,
            benchmark_return=first_rate,
        ),
    )


def _points(s: perf.Series, fig: perf.Figures, bench: list[BenchmarkResult]) -> list[Point]:
    """The chart, sampled on the account chart's ladder (#594): every value
    computed on the full daily series first, then sampled."""
    put_in = dict(perf.put_in(s))
    growth = dict(fig.investment_return.growth)
    lines: list[tuple[dict[date, Decimal], dict[date, Decimal]]] = []
    for b in bench:
        if b.figures is None:
            lines.append(({}, {}))
        else:
            lines.append((dict(b.figures.values), dict(b.figures.growth)))
    days = sampling.sample_dates(
        s.opening, s.end, intervals=CHART_INTERVALS_DAYS, max_points=CHART_MAX_POINTS
    )
    by_day = {d.on: d for d in s.days}
    return [
        Point(
            on=day,
            value=_money(by_day[day].value),
            put_in=_money(put_in[day]),
            gain=_money(by_day[day].value) - _money(put_in[day]),
            growth=growth.get(day),
            benchmarks=[(values.get(day), growths.get(day)) for values, growths in lines],
        )
        for day in days
    ]


# ---------------------------------------------------------------------------
# The Holdings tab's Performance columns (2b's portfolio read)
# ---------------------------------------------------------------------------


@dataclass
class LinePerformance:
    """A holding's gain and return over the period, against the benchmark:
    one account's line, or a security summed over a section's accounts."""

    # The end value less the basis, plus what the shares paid out to cash:
    # the same thing the return measures.
    gain: Decimal | None
    your_return: perf.Rate
    # The starting value plus the money added.
    basis: Decimal
    vs_benchmark_points: Decimal | None
    reason: str | None
    paid_out: Decimal | None = None  # None without total-return data
    # "You added": an account's money added less withdrawals; a holding's
    # money put into it less taken out, trades from the account's cash
    # included. Joining is left out.
    added: Decimal = ZERO


class HoldingPerformance:
    """Every holding of a set of accounts over one period, read once: a
    line's figures (``line``) and a security's over some of the accounts
    (``across``)."""

    def __init__(
        self,
        session: Session,
        accounts: list[Account],
        *,
        period: str,
        end: date | None = None,
        benchmark: str | None = None,
    ) -> None:
        end = end or clock.ledger_today()
        first_value = inv.first_value_day(session, accounts)
        opening = opening_of(period, end, first_value)
        if first_value is not None and opening < first_value:
            opening = first_value
        if opening >= end:
            opening = end - timedelta(days=1)
        self.opening, self.end = opening, end
        self.held = inv.holding_series(
            session,
            accounts,
            opening + timedelta(days=1),
            end,
            index_of=_index_of(session, opening, end),
        )
        self.info = index_info(session, benchmark, opening, end) if benchmark else None
        # Each account whole, its cash too, as the breakdown by account
        # figures it.
        self.accounts = {
            a.account_id: a
            for a in inv.scope_series(session, accounts, opening + timedelta(days=1), end).accounts
        }

    def account(self, account_id: uuid.UUID) -> LinePerformance | None:
        """One account's figures over the period: its row of the breakdown
        by account (``_account_rows``), in a line's shape."""
        found = self.accounts.get(account_id)
        if found is None:
            return None
        s = own_span(found.days, [found])
        if s is None:
            return None
        fig = perf.figures(s)
        return LinePerformance(
            fig.gain,
            fig.your_return,
            fig.start_value + fig.added + fig.joined,
            _vs(s, fig.your_return, self.info),
            fig.your_return.reason,
            added=fig.added,
        )

    def _held(self, symbol: str) -> inv.HoldingSeries | None:
        """The holding a line's symbol names, or None for a description a
        feed sent in place of a ticker: no price, so no performance."""
        try:
            return self.held.get(core.normalize_symbol(symbol))
        except ValueError:
            return None

    def line(self, account_id: uuid.UUID, symbol: str) -> LinePerformance | None:
        h = self._held(symbol)
        if h is None or account_id not in h.parts:
            return None
        return self._figures([h.parts[account_id]])

    def across(self, symbol: str, account_ids: list[uuid.UUID]) -> LinePerformance | None:
        h = self._held(symbol)
        if h is None:
            return None
        parts = [h.parts[a] for a in account_ids if a in h.parts]
        return self._figures(parts) if parts else None

    def _figures(self, parts: list[inv._Walked]) -> LinePerformance:
        """The figures of these accounts' parts, with their own reason: one
        account's missing data never marks another account's line."""
        reason = next((p.reason for p in parts if p.reason is not None), None)
        v0 = sum((p.opening_value for p in parts), ZERO)
        v1 = sum((p.end_value for p in parts), ZERO)
        flows_by: dict[date, Decimal] = {}
        for part in parts:
            for day, amount in part.flows.items():
                flows_by[day] = flows_by.get(day, ZERO) + amount
        flows = sorted((d, f) for d, f in flows_by.items() if f)
        paid = [p.paid_out for p in parts]
        paid_out = None if any(x is None for x in paid) else sum((x for x in paid if x), ZERO)
        basis = v0 + sum((f for _d, f in flows), ZERO)
        gain = v1 - basis + (paid_out or ZERO)
        # The rate and the comparison over its own span.
        span = held_span(parts, self.opening, self.end)
        rate = perf.money_weighted(
            span.opening_value,
            span.end_value + (paid_out or ZERO),
            span.flows,
            span.opening,
            span.end,
        )
        vs: Decimal | None = None
        why = reason or rate.reason
        if paid_out is None:
            why = why or perf.NO_TOTAL_RETURN
        elif self.info is not None and self.info.index is not None and self.info.reason is None:
            vs = perf.benchmark_flows(
                span.opening_value,
                span.end_value + paid_out,
                span.flows,
                span.opening,
                span.end,
                self.info.index,
                rate,
            ).difference_points
        return LinePerformance(
            _money(gain),
            rate,
            _money(basis),
            vs,
            why,
            _money(paid_out) if paid_out is not None else None,
            added=_money(sum((p.added for p in parts), ZERO)),
        )
