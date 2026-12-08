"""Budget maths (issue #706, DESIGN §3.8): pure, no I/O, Decimal only.

A budget is a set of tracking targets on categories (decision 143). Each line
is a list of effective-dated versions, so an edit never rewrites a past
period. This module answers, from those versions and from per-category
totals the service reads, every number a budget report carries:

- the budget of a line for any date range, prorated by days (a whole month or
  a whole year is exact; the result is never rounded here, the service
  rounds to cents at the edge);
- which version is in effect for a month or a year;
- which version is current (a line whose only versions lie ahead is not);
- the coverage rule: the months a line has a target in, the only months its
  actual counts (activity outside them is unbudgeted for those days);
- the hierarchy of budgeted categories: the nearest budgeted ancestor, a
  sub-allocation (same period) or a carve-out (a different period), the
  "everything else" remainder, and over-allocation;
- the attribution of each category total to the lines that count it, so no
  posting counts in two top-most lines and none in a budgeted subtree is lost;
- pacing and the deterministic line state (income lines never go "over");
- the suggestion rule over a category's monthly history.

Paths are ltree text (``expenses.dining``); a path covers itself and every
path below it.
"""

import calendar
import itertools
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

MONTHLY = "monthly"
YEARLY = "yearly"
PERIODS = (MONTHLY, YEARLY)

EXPENSE = "expense"
INCOME = "income"

STATE_ON_TRACK = "on_track"
STATE_OVER = "over"
STATE_PROJECTED_OVER = "projected_over"
# An income line that received more than planned: informational, never an
# overage (no count, no ranking, no event, never the danger colour).
STATE_ABOVE_PLAN = "above_plan"

ZERO = Decimal(0)
CENT = Decimal("0.01")


# ---------------------------------------------------------------------------
# Calendar helpers
# ---------------------------------------------------------------------------


def month_start(day: date) -> date:
    return day.replace(day=1)


def month_end(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def year_start(day: date) -> date:
    return date(day.year, 1, 1)


def year_end(day: date) -> date:
    return date(day.year, 12, 31)


def add_months(day: date, months: int) -> date:
    """The first of the month ``months`` after ``day``'s month (negative goes back)."""
    total = day.year * 12 + (day.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


def days_in_month(day: date) -> int:
    return calendar.monthrange(day.year, day.month)[1]


def days_in_year(year: int) -> int:
    return 366 if calendar.isleap(year) else 365


def days_between(start: date, end: date) -> int:
    """Days in the inclusive range [start, end]; 0 when it is empty."""
    return max((end - start).days + 1, 0)


def overlap_days(start: date, end: date, other_start: date, other_end: date) -> int:
    return days_between(max(start, other_start), min(end, other_end))


def months_touched(start: date, end: date) -> list[date]:
    """The first day of every month the inclusive range touches."""
    out: list[date] = []
    cursor = month_start(start)
    while cursor <= end:
        out.append(cursor)
        cursor = add_months(cursor, 1)
    return out


def share(amount: Decimal, days: int, total_days: int) -> Decimal:
    """``amount`` times ``days / total_days``; exact when the range is whole."""
    if days <= 0:
        return ZERO
    if days >= total_days:
        return amount
    return amount * Decimal(days) / Decimal(total_days)


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENT)


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Version:
    """One effective-dated version of a budget line.

    ``amount`` None ends the line from ``effective_from``. ``month_amounts``
    (monthly versions only) holds twelve per-calendar-month amounts, January
    first; a None element falls back to ``amount``."""

    effective_from: date
    period: str
    amount: Decimal | None
    month_amounts: tuple[Decimal | None, ...] | None = None

    def month_amount(self, month: int) -> Decimal | None:
        """This version's amount for calendar month ``month`` (1..12)."""
        if self.amount is None:
            return None
        if self.month_amounts is not None:
            seasonal = self.month_amounts[month - 1]
            if seasonal is not None:
                return seasonal
        return self.amount


def ordered(versions: Iterable[Version]) -> list[Version]:
    return sorted(versions, key=lambda v: v.effective_from)


def version_on(versions: Sequence[Version], day: date) -> Version | None:
    """The version in effect on ``day``: the latest with ``effective_from``
    on or before it. ``versions`` must be ordered by date."""
    found: Version | None = None
    for version in versions:
        if version.effective_from > day:
            break
        found = version
    return found


def monthly_amount_for(versions: Sequence[Version], month: date, starts_on: date) -> Decimal | None:
    """A month's monthly budget, or None when the line is not monthly then
    (no version yet, ended, a yearly version in effect, or before the budget
    starts: monthly lines have no budget before ``starts_on``)."""
    if month < month_start(starts_on):
        return None
    version = version_on(versions, month_start(month))
    if version is None or version.period != MONTHLY:
        return None
    return version.month_amount(month.month)


def yearly_amount_for(versions: Sequence[Version], year: int, starts_on: date) -> Decimal | None:
    """A year's yearly budget, or None when the line is not yearly that year.

    Yearly versions are dated January 1, so the version for year Y is the
    latest on or before Y-01-01 (decision 143). A yearly line is judged on the
    whole calendar year, including the year the budget starts partway
    through; years before that have none."""
    if year < starts_on.year:
        return None
    version = version_on(versions, date(year, 1, 1))
    if version is None or version.period != YEARLY:
        return None
    return version.amount


def budget_for_range(
    versions: Sequence[Version], start: date, end: date, starts_on: date
) -> Decimal:
    """The line's budget for the inclusive range [start, end], prorated.

    A monthly version contributes, for every month the range touches, that
    month's amount times the share of the month's days inside the range; a
    yearly version contributes its amount times the share of the year's days
    inside the range. A whole month or year is exact. Unrounded."""
    if end < start:
        return ZERO
    total = ZERO
    for month in months_touched(start, end):
        amount = monthly_amount_for(versions, month, starts_on)
        if amount is None:
            continue
        days = overlap_days(start, end, month, month_end(month))
        total += share(amount, days, days_in_month(month))
    for year in range(start.year, end.year + 1):
        amount = yearly_amount_for(versions, year, starts_on)
        if amount is None:
            continue
        days = overlap_days(start, end, date(year, 1, 1), date(year, 12, 31))
        total += share(amount, days, days_in_year(year))
    return total


def period_in_range(
    versions: Sequence[Version], start: date, end: date, starts_on: date
) -> str | None:
    """The period the line has inside [start, end]: ``monthly`` or
    ``yearly`` when it has a budget there, None otherwise. A line has one
    period per calendar year (a change between periods takes effect on a
    January 1); a range across years reports the latest period it has."""
    found: str | None = None
    months = months_touched(start, end)
    for year in range(start.year, end.year + 1):
        if yearly_amount_for(versions, year, starts_on) is not None:
            found = YEARLY
        elif any(
            monthly_amount_for(versions, m, starts_on) is not None for m in months if m.year == year
        ):
            found = MONTHLY
    return found


def current_version(versions: Sequence[Version], today: date, starts_on: date) -> Version | None:
    """The version a line has now: the one in effect on the later of today
    and the budget's start. A line whose versions all lie ahead is not
    current (it is upcoming), except in a budget that itself starts in the
    future, whose lines are read at their first version."""
    found = version_on(versions, max(today, starts_on))
    if found is None and versions and starts_on > today:
        return versions[0]
    return found


def is_current(versions: Sequence[Version], today: date, starts_on: date) -> bool:
    """Whether the line has an amount in effect now (``current_version``)."""
    version = current_version(versions, today, starts_on)
    return version is not None and version.amount is not None


def period_on(versions: Sequence[Version], month: date, starts_on: date) -> str | None:
    """The line's period in ``month``: ``monthly`` when it has a monthly
    target that month, ``yearly`` when it has a yearly target that year,
    None when it has none (the line does not cover the month)."""
    if monthly_amount_for(versions, month, starts_on) is not None:
        return MONTHLY
    if yearly_amount_for(versions, month.year, starts_on) is not None:
        return YEARLY
    return None


def coverage(
    versions: Sequence[Version], start: date, end: date, starts_on: date
) -> frozenset[date]:
    """The coverage rule (decision 143, amended): the months touched by
    [start, end] (each as its first day) in which the line has a target in
    effect. A monthly line covers the months from its first version's (never
    before the budget's start) until an ending version; a yearly line covers
    every month of each calendar year it has a target for. A line's actual
    counts only in these months; activity in its subtree outside them is
    unbudgeted for those days."""
    return frozenset(
        m for m in months_touched(start, end) if period_on(versions, m, starts_on) is not None
    )


def covered_span(covered: Iterable[date], start: date, end: date) -> tuple[date, date] | None:
    """The first and last covered day of [start, end] (``covered`` holds
    month starts), or None when the line covers the whole window (or none
    of it). A line ended and restarted inside the window has a gap between
    the two; the span names its outer days."""
    months = sorted(covered)
    if not months:
        return None
    first = max(months[0], start)
    last = min(month_end(months[-1]), end)
    if first <= start and last >= end:
        return None
    return first, last


def monthly_equivalent(versions: Sequence[Version], on: date, starts_on: date) -> Decimal:
    """The current version (``current_version`` on ``on``) as a monthly
    figure: a monthly version's twelve months averaged (seasonal amounts
    included), a yearly version's amount over twelve. Unrounded; zero when
    none is in effect."""
    version = current_version(versions, on, starts_on)
    if version is None or version.amount is None:
        return ZERO
    if version.period == YEARLY:
        return version.amount / Decimal(12)
    if version.month_amounts is None:
        return version.amount
    months = [version.month_amount(m) or ZERO for m in range(1, 13)]
    return sum(months, ZERO) / Decimal(12)


def period_change_refusal(versions: Sequence[Version], candidate: Version) -> str | None:
    """Why ``candidate`` cannot join ``versions`` (ordered, ``candidate``
    replacing any version on its date), or None.

    A change between monthly and yearly takes effect on a January 1 only:
    between two consecutive versions of different periods the later must be
    dated January 1, unless the earlier one ends the line (amount None)."""
    merged = ordered(
        [v for v in versions if v.effective_from != candidate.effective_from] + [candidate]
    )
    for earlier, later in itertools.pairwise(merged):
        if earlier.period == later.period or earlier.amount is None:
            continue
        if (later.effective_from.month, later.effective_from.day) != (1, 1):
            return (
                f"a change between {earlier.period} and {later.period} takes effect on a "
                f"January 1 only ({later.effective_from.isoformat()} is not)"
            )
    return None


# ---------------------------------------------------------------------------
# Hierarchy
# ---------------------------------------------------------------------------


def covers(ancestor: str, path: str) -> bool:
    """Whether ``ancestor``'s subtree holds ``path`` (``path <@ ancestor``)."""
    return path == ancestor or path.startswith(ancestor + ".")


def nearest_ancestors(paths: Iterable[str]) -> dict[str, str | None]:
    """Each budgeted path's nearest budgeted ancestor among ``paths`` (None
    for a top-most line)."""
    unique = set(paths)
    out: dict[str, str | None] = {}
    for path in unique:
        labels = path.split(".")
        parent: str | None = None
        for depth in range(len(labels) - 1, 0, -1):
            candidate = ".".join(labels[:depth])
            if candidate in unique:
                parent = candidate
                break
        out[path] = parent
    return out


def top_most(paths: Iterable[str]) -> list[str]:
    """The paths no other path in the set covers, sorted."""
    return sorted(p for p, parent in nearest_ancestors(paths).items() if parent is None)


def children_of(paths: Iterable[str]) -> dict[str, list[str]]:
    """Each budgeted path's sub-allocations: the paths whose nearest budgeted
    ancestor it is (sorted)."""
    out: dict[str, list[str]] = {}
    for path, parent in nearest_ancestors(paths).items():
        out.setdefault(path, [])
        if parent is not None:
            out.setdefault(parent, []).append(path)
    return {k: sorted(v) for k, v in out.items()}


def subtree_total(totals: Mapping[str, Decimal], path: str) -> Decimal:
    """The sum of every category total in ``path``'s subtree."""
    return sum((amount for p, amount in totals.items() if covers(path, p)), ZERO)


def outside(totals: Mapping[str, Decimal], paths: Iterable[str]) -> dict[str, Decimal]:
    """The category totals no budgeted path covers."""
    budgeted = list(paths)
    return {p: amount for p, amount in totals.items() if not any(covers(b, p) for b in budgeted)}


@dataclass(frozen=True)
class Remainder:
    """A parent line's "everything else": its budget less its
    sub-allocations', against its actual less theirs."""

    budget: Decimal
    actual: Decimal


def remainder(
    parent_budget: Decimal,
    parent_actual: Decimal,
    child_budgets: Iterable[Decimal],
    child_actuals: Iterable[Decimal],
) -> Remainder:
    return Remainder(
        budget=parent_budget - sum(child_budgets, ZERO),
        actual=parent_actual - sum(child_actuals, ZERO),
    )


def over_allocated(parent_budget: Decimal, child_budgets: Iterable[Decimal]) -> Decimal | None:
    """The sub-allocations' sum when it exceeds the parent's budget, else None."""
    allocated = sum(child_budgets, ZERO)
    return allocated if allocated > parent_budget else None


def top_most_total(values: Mapping[str, Decimal]) -> Decimal:
    """Sum ``values`` (keyed by budgeted path) over the top-most paths only,
    so no subtree is counted twice."""
    return sum((values[p] for p in top_most(values)), ZERO)


@dataclass(frozen=True)
class Placement:
    """Where a line sits in a view's hierarchy.

    ``ancestor`` is its nearest budgeted ancestor among the view's lines.
    When the two share a period (and the ancestor covers every month the
    line covers) the line is a sub-allocation: ``parent`` is that ancestor.
    Otherwise the line is *carved out* of it (``carved_from``): judged on its
    own, a top-most line in totals, and its subtree leaves the ancestor's
    actual, scheduled-remaining and "everything else" on the days it covers.
    """

    path: str
    ancestor: str | None
    parent: str | None
    carved_from: str | None

    @property
    def top_most(self) -> bool:
        """Counted in totals: no ancestor, or carved out of it."""
        return self.parent is None


def place(
    periods: Mapping[str, str],
    covered: Mapping[str, frozenset[date]] | None = None,
) -> dict[str, Placement]:
    """The carve-out rule (decision 143, amended) over a view's lines.

    ``periods`` holds each line's period in the view; ``covered`` its covered
    months there (``coverage``). A line whose period differs from its nearest
    budgeted ancestor's is carved out of it; so is one the ancestor does not
    cover throughout (an ancestor added later than the line), since a
    sub-allocation's months must lie inside its parent's for "everything
    else" and the totals to add up. Otherwise the line is a sub-allocation."""
    out: dict[str, Placement] = {}
    for path, ancestor in nearest_ancestors(periods).items():
        if ancestor is None:
            out[path] = Placement(path, None, None, None)
            continue
        nested = covered is None or covered.get(path, frozenset()) <= covered.get(
            ancestor, frozenset()
        )
        if periods[path] == periods[ancestor] and nested:
            out[path] = Placement(path, ancestor, ancestor, None)
        else:
            out[path] = Placement(path, ancestor, None, ancestor)
    return out


def sub_allocations(placements: Mapping[str, Placement]) -> dict[str, list[str]]:
    """Each line's sub-allocations (sorted); carved-out lines are not one."""
    out: dict[str, list[str]] = {path: [] for path in placements}
    for path, placement in placements.items():
        if placement.parent is not None:
            out[placement.parent].append(path)
    return {k: sorted(v) for k, v in out.items()}


def carved_out_of(placements: Mapping[str, Placement]) -> dict[str, list[str]]:
    """Each line's carved-out descendants that name it (sorted)."""
    out: dict[str, list[str]] = {path: [] for path in placements}
    for path, placement in placements.items():
        if placement.carved_from is not None:
            out[placement.carved_from].append(path)
    return {k: sorted(v) for k, v in out.items()}


def _ancestry(path: str) -> list[str]:
    """``path`` and its ancestors, deepest first."""
    labels = path.split(".")
    return [".".join(labels[:depth]) for depth in range(len(labels), 0, -1)]


class Attribution:
    """Which lines count a category amount dated in a month.

    For a category path and a month, take the lines covering the month whose
    subtree holds the path, deepest first. Each counts it, up to and
    including the first carved-out one: a carved-out line takes its subtree
    away from every line above it, but only in the months it covers (in the
    others its ancestor's target covers the subtree as before). With no
    covering line the amount is unbudgeted. So among the top-most lines
    (``Placement.top_most``) exactly one counts each amount in a budgeted
    subtree, and none counts an unbudgeted one."""

    def __init__(self, placements: Mapping[str, Placement], covered: Mapping[str, frozenset[date]]):
        self._carved = {p for p, placement in placements.items() if placement.carved_from}
        self._by_month: dict[date, set[str]] = {}
        for path in placements:
            for month in covered.get(path, frozenset()):
                self._by_month.setdefault(month, set()).add(path)

    def lines(self, path: str, month: date) -> list[str]:
        """The lines that count an amount on ``path`` in ``month`` (deepest
        first; empty when it is unbudgeted)."""
        present = self._by_month.get(month)
        if not present:
            return []
        out: list[str] = []
        for candidate in _ancestry(path):
            if candidate in present:
                out.append(candidate)
                if candidate in self._carved:
                    break
        return out


def allocate(
    activity: Mapping[date, Mapping[str, Decimal]],
    placements: Mapping[str, Placement],
    covered: Mapping[str, frozenset[date]],
    *,
    months: Iterable[date] | None = None,
    within: str | None = None,
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    """Each line's actual and the unbudgeted amount per category path.

    ``activity`` maps a month (its first day) to category totals dated in
    it. ``months`` keeps those months only; ``within`` keeps the paths in one
    subtree. Amounts are raw (the caller applies a line's reading)."""
    attribution = Attribution(placements, covered)
    keep = set(months) if months is not None else None
    actual = {path: ZERO for path in placements}
    unbudgeted: dict[str, Decimal] = {}
    for month, totals in activity.items():
        if keep is not None and month not in keep:
            continue
        for path, amount in totals.items():
            if within is not None and not covers(within, path):
                continue
            counted = attribution.lines(path, month)
            if not counted:
                unbudgeted[path] = unbudgeted.get(path, ZERO) + amount
            for line in counted:
                actual[line] += amount
    return actual, unbudgeted


# ---------------------------------------------------------------------------
# Pacing and state
# ---------------------------------------------------------------------------


def line_state(
    budget: Decimal,
    actual: Decimal,
    scheduled_remaining: Decimal | None,
    kind: str = EXPENSE,
) -> str:
    """An expense line: ``over`` when the actual is above the budget,
    ``projected_over`` when the actual plus what is still scheduled is,
    ``on_track`` otherwise. An income line: ``above_plan`` when more was
    received than planned, else ``on_track`` (never an overage)."""
    if kind == INCOME:
        return STATE_ABOVE_PLAN if actual > budget else STATE_ON_TRACK
    if actual > budget:
        return STATE_OVER
    if scheduled_remaining is not None and actual + scheduled_remaining > budget:
        return STATE_PROJECTED_OVER
    return STATE_ON_TRACK


@dataclass(frozen=True)
class Pace:
    expected_to_date: Decimal
    scheduled_remaining: Decimal
    left: Decimal
    days_remaining: int
    per_day: Decimal | None


def pace(
    *,
    budget: Decimal,
    actual: Decimal,
    expected_to_date: Decimal,
    scheduled_remaining: Decimal,
    today: date,
    period_end: date,
    per_day: bool,
) -> Pace:
    """Pacing for a period that holds ``today``. ``days_remaining`` counts
    today (it can still be spent on); ``per_day`` is ``left`` over them, for
    monthly lines with something left."""
    left = budget - actual - scheduled_remaining
    days = days_between(today, period_end)
    return Pace(
        expected_to_date=expected_to_date,
        scheduled_remaining=scheduled_remaining,
        left=left,
        days_remaining=days,
        per_day=left / Decimal(days) if per_day and left > 0 and days > 0 else None,
    )


# ---------------------------------------------------------------------------
# Suggestions from history
# ---------------------------------------------------------------------------


def median(values: Sequence[Decimal]) -> Decimal:
    ordered_values = sorted(values)
    count = len(ordered_values)
    if count == 0:
        return ZERO
    middle = count // 2
    if count % 2:
        return ordered_values[middle]
    return (ordered_values[middle - 1] + ordered_values[middle]) / Decimal(2)


@dataclass(frozen=True)
class HistoryFacts:
    months: int
    months_active: int
    total: Decimal
    mean: Decimal
    median: Decimal
    low: Decimal
    high: Decimal
    # The last twelve complete months (fewer when history is shorter: then
    # ``trailing_months`` says how many), whatever the lookback.
    trailing_12_total: Decimal
    trailing_months: int
    scheduled_monthly: Decimal

    @property
    def yearly(self) -> Decimal:
        """The yearly figure: the trailing twelve months' total, or, with
        fewer complete months, that total annualized (times 12 over the months)."""
        if self.trailing_months >= 12 or self.trailing_months == 0:
            return self.trailing_12_total
        return self.trailing_12_total * Decimal(12) / Decimal(self.trailing_months)

    @property
    def yearly_basis(self) -> str:
        if self.trailing_months >= 12 or self.trailing_months == 0:
            return BASIS_TRAILING
        return f"annualized_from_{self.trailing_months}_months"


def history_facts(
    monthly_totals: Sequence[Decimal],
    active: Sequence[bool],
    scheduled_monthly: Decimal,
    trailing: Sequence[Decimal] | None = None,
) -> HistoryFacts:
    """Facts over complete months, oldest first; a month without activity is
    a zero. ``active`` says which months had any activity. ``trailing`` is
    the last (up to) twelve complete months whatever the lookback (default:
    the last twelve of ``monthly_totals``)."""
    months = len(monthly_totals)
    total = sum(monthly_totals, ZERO)
    window = list(trailing) if trailing is not None else list(monthly_totals[-12:])
    return HistoryFacts(
        months=months,
        months_active=sum(1 for flag in active if flag),
        total=total,
        mean=total / Decimal(months) if months else ZERO,
        median=median(monthly_totals),
        low=min(monthly_totals, default=ZERO),
        high=max(monthly_totals, default=ZERO),
        trailing_12_total=sum(window[-12:], ZERO),
        trailing_months=len(window[-12:]),
        scheduled_monthly=scheduled_monthly,
    )


BASIS_MEDIAN = "median_month"
BASIS_SCHEDULED = "scheduled_monthly_equivalent"
BASIS_TRAILING = "trailing_12_months"
BASIS_ANNUALIZED_PREFIX = "annualized_from_"


@dataclass(frozen=True)
class Suggested:
    period: str
    amount: Decimal
    basis: str


def suggest(facts: HistoryFacts) -> Suggested | None:
    """The suggestion rule (decision 143, amended in the #706 fix round).

    A category active in **more than half** of the complete months is
    monthly at its median month; any other is yearly at its trailing
    twelve months' total (annualized from fewer months when history is
    shorter, ``annualized_from_N_months``). The scheduled monthly equivalent
    is a floor for both: a category whose yearly figure would fall below
    twelve scheduled months (a new subscription with little history) is
    monthly at the scheduled figure, and a monthly suggestion is never below
    it. A category with activity is never suggested at 0: when its figure
    rounds to nothing the other figures are tried (a lookback longer than
    twelve months whose activity is all older is annualized over the
    lookback), and with none positive (refunds netting it out) there is no
    suggestion. The median is
    deliberate: a mean is skewed by one large purchase. Rounded to cents."""
    # In cents before it is compared: a figure that rounds to nothing is no
    # floor, and would otherwise be suggested at 0.00 (#1235).
    scheduled = cents(max(facts.scheduled_monthly, ZERO))
    if facts.months == 0:
        if scheduled > 0:
            return Suggested(MONTHLY, scheduled, BASIS_SCHEDULED)
        return None
    regular = facts.months_active * 2 > facts.months
    yearly = cents(max(facts.yearly, ZERO))
    monthly = cents(max(facts.median, ZERO))
    below_floor = scheduled > facts.median if regular else yearly < scheduled * 12
    if scheduled > 0 and below_floor:
        return Suggested(MONTHLY, scheduled, BASIS_SCHEDULED)
    if regular and monthly > 0:
        return Suggested(MONTHLY, monthly, BASIS_MEDIAN)
    if yearly > 0:
        return Suggested(YEARLY, yearly, facts.yearly_basis)
    # Activity only before the last twelve months (a long lookback): the
    # lookback's total annualized, rather than a zero.
    spread = cents(facts.total * Decimal(12) / Decimal(facts.months)) if facts.total > 0 else ZERO
    if spread > 0:
        return Suggested(YEARLY, spread, f"{BASIS_ANNUALIZED_PREFIX}{facts.months}_months")
    if monthly > 0:
        return Suggested(MONTHLY, monthly, BASIS_MEDIAN)
    return None


def first_complete_month(first_activity: date) -> date:
    """The first month that begins on or after the first activity: a
    history starting mid-month makes that month partial, not complete."""
    if first_activity.day == 1:
        return first_activity
    return add_months(first_activity, 1)


def complete_months(lookback: int, today: date, first_activity: date | None) -> list[date]:
    """The complete calendar months a suggestion reads, oldest first: up to
    ``lookback`` months ending with the month before ``today``'s, never
    before the first month that begins on or after ``first_activity`` (a
    partial first month of history is not complete)."""
    last = add_months(today, -1)
    first = add_months(today, -lookback)
    if first_activity is None:
        return []
    first = max(first, first_complete_month(first_activity))
    out: list[date] = []
    cursor = first
    while cursor <= last:
        out.append(cursor)
        cursor = add_months(cursor, 1)
    return out
