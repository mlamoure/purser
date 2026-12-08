"""Budget maths (issue #706, purser.core.budgets): property tests for
proration, version resolution, the hierarchy and the suggestion rule.
Pure functions, no database; Decimal throughout (guardrail 1)."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from purser.core import budgets as core

# Proration divides by a month's or a year's days, so two adjacent pieces
# can differ from the whole in the last of Decimal's 28 significant digits.
# Far below a cent: the output is rounded to cents only at the edge.
TOLERANCE = Decimal("1e-18")

amounts = st.decimals(
    min_value=Decimal("0"),
    max_value=Decimal("999999.9999"),
    places=4,
    allow_nan=False,
    allow_infinity=False,
)
years = st.integers(min_value=2020, max_value=2030)


@st.composite
def months(draw: st.DrawFn) -> date:
    return date(draw(years), draw(st.integers(1, 12)), 1)


@st.composite
def days(draw: st.DrawFn) -> date:
    return draw(st.dates(min_value=date(2020, 1, 1), max_value=date(2031, 12, 31)))


@st.composite
def version_lists(draw: st.DrawFn) -> list[core.Version]:
    """A valid line: versions ordered, yearly ones on January 1, a period
    change only on a January 1, a NULL amount now and then."""
    count = draw(st.integers(1, 5))
    out: list[core.Version] = []
    cursor = date(draw(st.integers(2020, 2024)), draw(st.integers(1, 12)), 1)
    period = draw(st.sampled_from(core.PERIODS))
    for _ in range(count):
        change = draw(st.booleans())
        if change:
            cursor = date(cursor.year + 1, 1, 1)
            period = core.YEARLY if period == core.MONTHLY else core.MONTHLY
        if period == core.YEARLY and (cursor.month, cursor.day) != (1, 1):
            cursor = date(cursor.year + 1, 1, 1)
        amount = draw(st.one_of(st.none(), amounts)) if out else draw(amounts)
        seasonal = None
        if period == core.MONTHLY and amount is not None and draw(st.booleans()):
            seasonal = tuple(
                draw(st.lists(st.one_of(st.none(), amounts), min_size=12, max_size=12))
            )
        out.append(core.Version(cursor, period, amount, seasonal))
        step = draw(st.integers(1, 18))
        cursor = core.add_months(cursor, step)
    return out


starts = st.builds(lambda y, m: date(y, m, 1), st.integers(2019, 2025), st.integers(1, 12))


class TestProration:
    @settings(max_examples=300)
    @given(version_lists(), days(), days(), days(), starts)
    def test_additive_over_adjacent_ranges(
        self, versions: list[core.Version], a: date, b: date, c: date, starts_on: date
    ) -> None:
        first, middle, last = sorted((a, b, c))
        whole = core.budget_for_range(versions, first, last, starts_on)
        left = core.budget_for_range(versions, first, middle, starts_on)
        right = core.budget_for_range(versions, middle + timedelta(days=1), last, starts_on)
        assert isinstance(whole, Decimal) and isinstance(left, Decimal)
        assert isinstance(right, Decimal)
        assert abs(left + right - whole) <= TOLERANCE

    @given(version_lists(), months(), starts)
    def test_a_whole_month_is_exact(
        self, versions: list[core.Version], month: date, starts_on: date
    ) -> None:
        budget = core.budget_for_range(versions, month, core.month_end(month), starts_on)
        monthly = core.monthly_amount_for(versions, month, starts_on)
        yearly = core.yearly_amount_for(versions, month.year, starts_on)
        expected = Decimal(0)
        if monthly is not None:
            expected += monthly
        if yearly is not None:
            expected += yearly * core.days_in_month(month) / core.days_in_year(month.year)
        assert budget == expected
        assert isinstance(budget, Decimal)

    @given(version_lists(), years, starts)
    def test_a_whole_year_is_exact(
        self, versions: list[core.Version], year: int, starts_on: date
    ) -> None:
        budget = core.budget_for_range(versions, date(year, 1, 1), date(year, 12, 31), starts_on)
        expected = sum(
            (
                core.monthly_amount_for(versions, date(year, m, 1), starts_on) or Decimal(0)
                for m in range(1, 13)
            ),
            Decimal(0),
        )
        expected += core.yearly_amount_for(versions, year, starts_on) or Decimal(0)
        assert budget == expected

    def test_a_monthly_line_is_prorated_by_the_months_days(self) -> None:
        versions = [core.Version(date(2026, 1, 1), core.MONTHLY, Decimal("300.00"))]
        nov = core.budget_for_range(
            versions, date(2026, 11, 1), date(2026, 11, 10), date(2026, 1, 1)
        )
        assert nov == Decimal("100.00")
        # Spanning two months: 10 of November's 30 days and 3 of December's 31.
        span = core.budget_for_range(
            versions, date(2026, 11, 21), date(2026, 12, 3), date(2026, 1, 1)
        )
        assert core.cents(span) == Decimal("129.03")

    def test_seasonal_amounts_fall_back_to_the_amount(self) -> None:
        seasonal = (Decimal("900"),) + (None,) * 11
        versions = [core.Version(date(2026, 1, 1), core.MONTHLY, Decimal("100"), seasonal)]
        assert core.monthly_amount_for(versions, date(2026, 1, 1), date(2026, 1, 1)) == 900
        assert core.monthly_amount_for(versions, date(2026, 2, 1), date(2026, 1, 1)) == 100

    def test_monthly_lines_have_no_budget_before_the_start(self) -> None:
        versions = [core.Version(date(2026, 3, 1), core.MONTHLY, Decimal("100"))]
        starts_on = date(2026, 6, 1)
        assert core.monthly_amount_for(versions, date(2026, 5, 1), starts_on) is None
        assert core.monthly_amount_for(versions, date(2026, 6, 1), starts_on) == 100

    def test_a_yearly_line_counts_the_whole_start_year(self) -> None:
        versions = [core.Version(date(2026, 1, 1), core.YEARLY, Decimal("1200"))]
        starts_on = date(2026, 7, 1)
        assert core.yearly_amount_for(versions, 2026, starts_on) == 1200
        assert core.yearly_amount_for(versions, 2025, starts_on) is None
        assert (
            core.budget_for_range(versions, date(2026, 1, 1), date(2026, 12, 31), starts_on) == 1200
        )


class TestVersions:
    def test_the_latest_version_on_or_before_wins(self) -> None:
        v1 = core.Version(date(2026, 1, 1), core.MONTHLY, Decimal("100"))
        v2 = core.Version(date(2026, 6, 1), core.MONTHLY, Decimal("200"))
        ended = core.Version(date(2026, 9, 1), core.MONTHLY, None)
        versions = [v1, v2, ended]
        start = date(2026, 1, 1)
        assert core.monthly_amount_for(versions, date(2026, 5, 1), start) == 100
        assert core.monthly_amount_for(versions, date(2026, 6, 1), start) == 200
        assert core.monthly_amount_for(versions, date(2026, 9, 1), start) is None

    @given(version_lists(), months(), starts)
    def test_a_later_version_never_changes_an_earlier_month(
        self, versions: list[core.Version], month: date, starts_on: date
    ) -> None:
        """An edit effective after a month leaves that month's budget and its
        year-to-date budget unchanged."""
        later = core.add_months(month, 1)
        edited = [v for v in versions if v.effective_from != later]
        edited = core.ordered([*edited, core.Version(later, core.MONTHLY, Decimal("12345.6789"))])
        for window in (
            (month, core.month_end(month)),
            (core.year_start(month), core.month_end(month)),
        ):
            before = core.budget_for_range(versions, *window, starts_on)
            after = core.budget_for_range(edited, *window, starts_on)
            assert before == after

    def test_a_period_change_takes_effect_on_a_january_first_only(self) -> None:
        monthly = core.Version(date(2026, 1, 1), core.MONTHLY, Decimal("100"))
        mid_year = core.Version(date(2026, 1, 1), core.YEARLY, Decimal("1"))
        assert core.period_change_refusal([monthly], mid_year) is None  # same date: replaces
        bad = core.Version(date(2026, 7, 1), core.MONTHLY, Decimal("5"))
        yearly = core.Version(date(2026, 1, 1), core.YEARLY, Decimal("1200"))
        assert core.period_change_refusal([yearly], bad) is not None
        good = core.Version(date(2027, 1, 1), core.MONTHLY, Decimal("5"))
        assert core.period_change_refusal([yearly], good) is None

    def test_an_ended_line_may_restart_with_another_period(self) -> None:
        ended = core.Version(date(2026, 1, 1), core.YEARLY, None)
        restart = core.Version(date(2026, 5, 1), core.MONTHLY, Decimal("50"))
        assert core.period_change_refusal([ended], restart) is None


paths = st.lists(st.sampled_from(["a", "b", "c"]), min_size=1, max_size=4).map(
    lambda labels: ".".join(["root", *labels])
)


class TestHierarchy:
    @given(
        st.lists(paths, min_size=1, max_size=8, unique=True),
        st.dictionaries(paths, amounts, min_size=0, max_size=12),
    )
    def test_top_most_lines_never_count_a_subtree_twice(
        self, budgeted: list[str], totals: dict[str, Decimal]
    ) -> None:
        top = core.top_most(budgeted)
        counted = sum((core.subtree_total(totals, p) for p in top), Decimal(0))
        covered = sum(
            (v for p, v in totals.items() if any(core.covers(b, p) for b in budgeted)),
            Decimal(0),
        )
        assert counted == covered
        assert isinstance(counted, Decimal)
        # Everything is either covered or outside, exactly once.
        outside = sum(core.outside(totals, budgeted).values(), Decimal(0))
        assert covered + outside == sum(totals.values(), Decimal(0))

    @given(st.dictionaries(paths, amounts, min_size=1, max_size=8))
    def test_top_most_total_sums_top_lines_only(self, values: dict[str, Decimal]) -> None:
        expected = sum((values[p] for p in core.top_most(values)), Decimal(0))
        assert core.top_most_total(values) == expected

    def test_nearest_ancestor_and_remainder(self) -> None:
        parents = core.nearest_ancestors(["exp.dining", "exp.dining.coffee.beans", "exp.travel"])
        assert parents == {
            "exp.dining": None,
            "exp.dining.coffee.beans": "exp.dining",
            "exp.travel": None,
        }
        rest = core.remainder(Decimal("300"), Decimal("250"), [Decimal("100")], [Decimal("80")])
        assert rest == core.Remainder(budget=Decimal("200"), actual=Decimal("170"))
        assert core.over_allocated(Decimal("300"), [Decimal("200"), Decimal("150")]) == 350
        assert core.over_allocated(Decimal("300"), [Decimal("200")]) is None

    def test_covers_respects_label_boundaries(self) -> None:
        assert core.covers("exp.dining", "exp.dining.coffee")
        assert not core.covers("exp.dining", "exp.diningroom")


class TestState:
    def test_states(self) -> None:
        assert core.line_state(Decimal(100), Decimal(101), None) == core.STATE_OVER
        assert core.line_state(Decimal(100), Decimal(60), Decimal(50)) == core.STATE_PROJECTED_OVER
        assert core.line_state(Decimal(100), Decimal(60), Decimal(40)) == core.STATE_ON_TRACK

    def test_pace_per_day_counts_today(self) -> None:
        paced = core.pace(
            budget=Decimal("5400"),
            actual=Decimal("3210"),
            expected_to_date=Decimal("2000"),
            scheduled_remaining=Decimal("640"),
            today=date(2026, 11, 13),
            period_end=date(2026, 11, 30),
            per_day=True,
        )
        assert paced.left == Decimal("1550")
        assert paced.days_remaining == 18
        assert paced.per_day is not None and core.cents(paced.per_day) == Decimal("86.11")


class TestSuggestion:
    def _facts(self, monthly: list[str], scheduled: str = "0") -> core.HistoryFacts:
        values = [Decimal(v) for v in monthly]
        return core.history_facts(values, [v != 0 for v in values], Decimal(scheduled))

    def test_regular_spending_is_monthly_at_the_median(self) -> None:
        facts = self._facts(["100", "120", "900", "110", "105", "0"])
        suggested = core.suggest(facts)
        assert suggested == core.Suggested(core.MONTHLY, Decimal("107.50"), core.BASIS_MEDIAN)
        assert facts.months_active == 5 and facts.high == 900 and facts.low == 0

    def test_sporadic_spending_is_yearly_at_the_trailing_twelve_months(self) -> None:
        facts = self._facts(["0"] * 10 + ["600", "0", "0", "400", "0"])
        assert core.suggest(facts) == core.Suggested(
            core.YEARLY, Decimal("1000.00"), core.BASIS_TRAILING
        )

    def test_the_scheduled_equivalent_is_a_floor(self) -> None:
        assert core.suggest(self._facts(["40", "40", "40"], scheduled="55.00")) == core.Suggested(
            core.MONTHLY, Decimal("55.00"), core.BASIS_SCHEDULED
        )
        # A new subscription with no history is monthly, not yearly at zero.
        assert core.suggest(self._facts(["0", "0", "0"], scheduled="15.99")) == core.Suggested(
            core.MONTHLY, Decimal("15.99"), core.BASIS_SCHEDULED
        )

    def test_a_scheduled_figure_under_half_a_cent_is_no_floor(self) -> None:
        # #1235: it rounded to a monthly suggestion of 0.00.
        assert core.suggest(self._facts(["0"], scheduled="0.0001")) is None
        assert core.suggest(self._facts(["40", "40", "40"], scheduled="0.0040")) == core.Suggested(
            core.MONTHLY, Decimal("40.00"), core.BASIS_MEDIAN
        )

    @given(st.lists(amounts, min_size=1, max_size=36), amounts)
    def test_suggestions_stay_decimal(self, monthly: list[Decimal], scheduled: Decimal) -> None:
        facts = core.history_facts(monthly, [v != 0 for v in monthly], scheduled)
        suggested = core.suggest(facts)
        if suggested is None:
            # Only a category with nothing to budget gets no suggestion.
            assert core.cents(scheduled) == 0
            assert all(core.cents(v) == 0 for v in monthly) or core.cents(facts.yearly) == 0
            return
        assert isinstance(suggested.amount, Decimal)
        assert suggested.amount == core.cents(suggested.amount)
        # Never 0 for a category with activity (#706 fix round, item 7).
        assert suggested.amount > 0
        if suggested.period == core.MONTHLY:
            assert suggested.amount >= core.cents(scheduled)
        else:
            assert suggested.amount >= core.cents(scheduled) * 12 - Decimal("0.12")

    @given(
        st.lists(
            st.decimals(min_value=Decimal("0.01"), max_value=Decimal("5000"), places=2),
            min_size=1,
            max_size=36,
        ),
        st.lists(st.booleans(), min_size=36, max_size=36),
    )
    def test_the_rule_is_more_than_half_the_months(
        self, values: list[Decimal], mask: list[bool]
    ) -> None:
        monthly = [v if on else Decimal(0) for v, on in zip(values, mask, strict=False)]
        facts = core.history_facts(monthly, [v != 0 for v in monthly], Decimal(0))
        suggested = core.suggest(facts)
        if facts.months_active == 0:
            assert suggested is None
            return
        assert suggested is not None and suggested.amount > 0
        expected = core.MONTHLY if facts.months_active * 2 > facts.months else core.YEARLY
        assert suggested.period == expected

    def test_a_category_active_in_five_of_twelve_months_is_yearly(self) -> None:
        """Item 7: travel at 120 in 5 of 12 months was suggested at a 0.00
        median; it is yearly at its 600.00 total."""
        facts = self._facts(["120", "0", "0", "120", "0", "120", "0", "0", "120", "0", "120", "0"])
        assert core.suggest(facts) == core.Suggested(
            core.YEARLY, Decimal("600.00"), core.BASIS_TRAILING
        )
        # Seven of twelve: monthly at the median.
        regular = self._facts(["120"] * 7 + ["0"] * 5)
        assert core.suggest(regular) == core.Suggested(
            core.MONTHLY, Decimal("120.00"), core.BASIS_MEDIAN
        )

    def test_the_yearly_figure_reads_twelve_months_whatever_the_lookback(self) -> None:
        """Item 6: a 3-month lookback still reads the last twelve complete
        months for the yearly figure; with only six months of history it is
        annualized and says so."""
        twelve = [Decimal("300")] + [Decimal(0)] * 10 + [Decimal("150")]
        lookback = twelve[-3:]
        facts = core.history_facts(lookback, [v != 0 for v in lookback], Decimal(0), twelve)
        assert facts.trailing_12_total == Decimal("450") and facts.trailing_months == 12
        assert core.suggest(facts) == core.Suggested(
            core.YEARLY, Decimal("450.00"), core.BASIS_TRAILING
        )
        six = [Decimal("90"), Decimal(0), Decimal(0), Decimal(0), Decimal(0), Decimal("60")]
        short = core.history_facts(six, [v != 0 for v in six], Decimal(0), six)
        assert short.trailing_months == 6
        assert core.suggest(short) == core.Suggested(
            core.YEARLY, Decimal("300.00"), "annualized_from_6_months"
        )

    @pytest.mark.parametrize(
        ("today", "first", "expected"),
        [
            (date(2026, 11, 28), date(2020, 1, 5), (date(2025, 11, 1), date(2026, 10, 1), 12)),
            # Item 8: history from August 20 makes August partial, not complete.
            (date(2026, 11, 28), date(2026, 8, 20), (date(2026, 9, 1), date(2026, 10, 1), 2)),
            (date(2026, 11, 28), date(2026, 8, 1), (date(2026, 8, 1), date(2026, 10, 1), 3)),
            (date(2026, 11, 28), date(2026, 10, 2), None),
            (date(2026, 11, 28), date(2026, 11, 2), None),
        ],
    )
    def test_complete_months_are_bounded_by_history(
        self, today: date, first: date, expected: tuple[date, date, int] | None
    ) -> None:
        got = core.complete_months(12, today, first)
        if expected is None:
            assert got == []
        else:
            assert (got[0], got[-1], len(got)) == expected


# ---------------------------------------------------------------------------
# The coverage and carve-out rules (#706 fix round, items 2, 3 and 5)
# ---------------------------------------------------------------------------

TREE = [
    "expenses",
    "expenses.home",
    "expenses.home.insurance",
    "expenses.home.insurance.car",
    "expenses.home.repairs",
    "expenses.dining",
    "expenses.dining.coffee",
    "income",
    "income.salary",
]
YEAR_MONTHS = [date(2026, m, 1) for m in range(1, 13)]
signed = st.decimals(
    min_value=Decimal("-500"), max_value=Decimal("5000"), places=2, allow_nan=False
)


@st.composite
def views(
    draw: st.DrawFn,
) -> tuple[dict[str, str], dict[str, frozenset[date]], dict[date, dict[str, Decimal]]]:
    """Random lines on the tree (a period and covered months each) and
    random category activity per month, on any path of the tree."""
    paths = draw(st.lists(st.sampled_from(TREE), min_size=1, max_size=len(TREE), unique=True))
    periods = {p: draw(st.sampled_from(core.PERIODS)) for p in paths}
    covered = {
        p: frozenset(draw(st.lists(st.sampled_from(YEAR_MONTHS), max_size=12))) for p in paths
    }
    activity: dict[date, dict[str, Decimal]] = {}
    for month in draw(st.lists(st.sampled_from(YEAR_MONTHS), max_size=12, unique=True)):
        activity[month] = {
            p: draw(signed) for p in draw(st.lists(st.sampled_from(TREE), max_size=5, unique=True))
        }
    return periods, covered, activity


class TestCoverage:
    @settings(max_examples=200)
    @given(version_lists(), starts, st.lists(st.tuples(months(), signed), max_size=20))
    def test_budget_and_actual_are_judged_over_the_same_months(
        self,
        versions: list[core.Version],
        starts_on: date,
        spending: list[tuple[date, Decimal]],
    ) -> None:
        """A line's actual counts only in the months it has a target, which
        are exactly the months its budget is non-zero for (or would be, at a
        zero amount): no actual without a budget window, and the rest is
        unbudgeted."""
        start, end = date(2020, 1, 1), date(2031, 12, 31)
        covered = core.coverage(versions, start, end, starts_on)
        activity: dict[date, dict[str, Decimal]] = {}
        for month, amount in spending:
            bucket = activity.setdefault(month, {})
            bucket["expenses.dining"] = bucket.get("expenses.dining", Decimal(0)) + amount
        placements = core.place({"expenses.dining": core.MONTHLY})
        actual, unbudgeted = core.allocate(activity, placements, {"expenses.dining": covered})
        in_cover = sum(
            (b["expenses.dining"] for m, b in activity.items() if m in covered), Decimal(0)
        )
        outside = sum(
            (b["expenses.dining"] for m, b in activity.items() if m not in covered), Decimal(0)
        )
        assert actual["expenses.dining"] == in_cover
        assert unbudgeted.get("expenses.dining", Decimal(0)) == outside
        for month in core.months_touched(start, end):
            if month not in covered:
                assert core.budget_for_range(versions, month, core.month_end(month), starts_on) == 0

    def test_a_line_added_in_november_covers_november_on(self) -> None:
        """Item 2: groceries 500 a month from November; the year's coverage
        is November and December."""
        versions = [core.Version(date(2026, 11, 1), core.MONTHLY, Decimal("500"))]
        covered = core.coverage(versions, date(2026, 1, 1), date(2026, 12, 31), date(2026, 1, 1))
        assert covered == {date(2026, 11, 1), date(2026, 12, 1)}
        assert core.covered_span(covered, date(2026, 1, 1), date(2026, 12, 31)) == (
            date(2026, 11, 1),
            date(2026, 12, 31),
        )
        # A yearly line covers its whole calendar year, even one it starts in.
        yearly = [core.Version(date(2026, 1, 1), core.YEARLY, Decimal("1200"))]
        whole = core.coverage(yearly, date(2026, 1, 1), date(2026, 12, 31), date(2026, 6, 1))
        assert core.covered_span(whole, date(2026, 1, 1), date(2026, 12, 31)) is None
        assert len(whole) == 12

    def test_a_future_only_line_is_not_current(self) -> None:
        """Item 5: travel from 2027-01 is upcoming in November 2026, unless the
        budget itself starts in the future."""
        travel = [core.Version(date(2027, 1, 1), core.MONTHLY, Decimal("1500"))]
        today = date(2026, 11, 18)
        assert core.current_version(travel, today, date(2026, 1, 1)) is None
        assert not core.is_current(travel, today, date(2026, 1, 1))
        assert core.monthly_equivalent(travel, today, date(2026, 1, 1)) == 0
        assert core.current_version(travel, today, date(2027, 1, 1)) == travel[0]
        later = [core.Version(date(2027, 3, 1), core.MONTHLY, Decimal("10"))]
        assert core.current_version(later, today, date(2027, 1, 1)) == later[0]


class TestCarveOut:
    def test_a_yearly_child_of_a_monthly_parent_is_carved_out(self) -> None:
        """Item 3: home 2000 a month, a yearly insurance line inside it."""
        placements = core.place(
            {"expenses.home": core.MONTHLY, "expenses.home.insurance": core.YEARLY}
        )
        insurance = placements["expenses.home.insurance"]
        assert insurance.parent is None and insurance.carved_from == "expenses.home"
        assert insurance.top_most and placements["expenses.home"].top_most
        assert core.carved_out_of(placements)["expenses.home"] == ["expenses.home.insurance"]
        assert core.sub_allocations(placements)["expenses.home"] == []
        november = date(2026, 11, 1)
        cover = {p: frozenset({november}) for p in placements}
        activity = {
            november: {"expenses.home": Decimal("1000"), "expenses.home.insurance": Decimal("1200")}
        }
        actual, unbudgeted = core.allocate(activity, placements, cover)
        assert actual == {
            "expenses.home": Decimal("1000"),
            "expenses.home.insurance": Decimal("1200"),
        }
        assert unbudgeted == {}

    def test_a_carve_out_applies_only_in_the_months_it_covers(self) -> None:
        placements = core.place(
            {"expenses.home": core.YEARLY, "expenses.home.repairs": core.MONTHLY}
        )
        cover = {
            "expenses.home": frozenset(YEAR_MONTHS),
            "expenses.home.repairs": frozenset({date(2026, 11, 1), date(2026, 12, 1)}),
        }
        activity = {
            date(2026, 3, 1): {"expenses.home.repairs": Decimal("80")},
            date(2026, 11, 1): {"expenses.home.repairs": Decimal("50")},
        }
        actual, _ = core.allocate(activity, placements, cover)
        assert actual["expenses.home"] == Decimal("80")  # March: home's target covers it
        assert actual["expenses.home.repairs"] == Decimal("50")

    def test_a_same_period_child_older_than_its_parent_is_carved_out(self) -> None:
        """A parent added after its child cannot hold it as a sub-allocation
        for the months before the parent existed: the child is carved out."""
        periods = {"expenses.dining": core.MONTHLY, "expenses.dining.coffee": core.MONTHLY}
        cover = {
            "expenses.dining": frozenset({date(2026, 11, 1)}),
            "expenses.dining.coffee": frozenset(YEAR_MONTHS),
        }
        coffee = core.place(periods, cover)["expenses.dining.coffee"]
        assert coffee.carved_from == "expenses.dining" and coffee.parent is None
        nested = {**cover, "expenses.dining": frozenset(YEAR_MONTHS)}
        assert core.place(periods, nested)["expenses.dining.coffee"].parent == "expenses.dining"

    @settings(max_examples=300)
    @given(views())
    def test_no_posting_counts_twice_and_none_is_lost(
        self,
        view: tuple[dict[str, str], dict[str, frozenset[date]], dict[date, dict[str, Decimal]]],
    ) -> None:
        """Among the top-most lines (carved-out ones included) exactly one
        counts each amount in a covered subtree; with the unbudgeted rest,
        covered plus unbudgeted is all category activity."""
        periods, covered, activity = view
        placements = core.place(periods, covered)
        actual, unbudgeted = core.allocate(activity, placements, covered)
        top = [p for p, placement in placements.items() if placement.top_most]
        everything = sum((a for b in activity.values() for a in b.values()), Decimal(0))
        assert (
            sum((actual[p] for p in top), Decimal(0)) + sum(unbudgeted.values(), Decimal(0))
            == everything
        )
        attribution = core.Attribution(placements, covered)
        for month, bucket in activity.items():
            for path in bucket:
                counted = attribution.lines(path, month)
                assert sum(1 for line in counted if placements[line].top_most) == (
                    1 if counted else 0
                )
                # A sub-allocation never counts what its parent does not.
                for line in counted:
                    parent = placements[line].parent
                    if parent is not None:
                        assert parent in counted
