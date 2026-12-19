"""Pure performance arithmetic (issue #1344, decisions 322-324 and 344).

Synthetic figures only; every amount is a Decimal (guardrail 1)."""

from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from purser.core import performance as perf

D = Decimal
OPEN = date(2024, 1, 1)
TOL = D("1e-9")


def series(
    values: list[Decimal], added: dict[int, Decimal] | None = None, **flows: dict[int, Decimal]
) -> perf.Series:
    """Days from OPEN with these end-of-day values; ``added`` / ``joined`` /
    ``income`` / ``fees`` map a day's index to its amount."""
    added = added or {}
    joined = flows.get("joined", {})
    income = flows.get("income", {})
    fees = flows.get("fees", {})
    return perf.Series(
        [
            perf.Day(
                OPEN + timedelta(days=i),
                v,
                added=added.get(i, D(0)),
                joined=joined.get(i, D(0)),
                income=income.get(i, D(0)),
                fees=fees.get(i, D(0)),
            )
            for i, v in enumerate(values)
        ]
    )


def grown(index: list[Decimal], start: Decimal, flows: dict[int, Decimal]) -> list[Decimal]:
    """A value that moves exactly with ``index`` plus the flows: what a
    portfolio invested entirely in that index would be worth each day."""
    out = [start]
    for i in range(1, len(index)):
        out.append(out[-1] * index[i] / index[i - 1] + flows.get(i, D(0)))
    return out


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

money = st.decimals(min_value=D("-5000"), max_value=D("5000"), places=4, allow_nan=False)
positive = st.decimals(min_value=D("100"), max_value=D("100000"), places=4, allow_nan=False)
moves = st.decimals(min_value=D("0.95"), max_value=D("1.05"), places=4, allow_nan=False)


@st.composite
def random_series(draw: st.DrawFn, *, max_days: int = 40) -> perf.Series:
    n = draw(st.integers(min_value=1, max_value=max_days))
    values = draw(st.lists(positive, min_size=n + 1, max_size=n + 1))
    picks = st.dictionaries(st.integers(min_value=1, max_value=n), money, max_size=5)
    return series(
        values,
        draw(picks),
        joined=draw(picks),
        income=draw(picks),
        fees=draw(picks),
    )


# ---------------------------------------------------------------------------
# The breakdown
# ---------------------------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(random_series())
def test_breakdown_sums_to_the_cent(s: perf.Series) -> None:
    fig = perf.figures(s)
    rows = perf.steps(fig)
    start, end = rows[0], rows[-1]
    assert start.kind == "start" and end.kind == "end"
    assert sum((r.amount for r in rows[1:-1]), start.amount) == end.amount
    for row in rows:
        assert row.amount == row.amount.quantize(perf.CENT)
    kinds = [r.kind for r in rows]
    assert ("joined" in kinds) == (fig.joined.quantize(perf.CENT, rounding=ROUND_HALF_EVEN) != 0)


def test_breakdown_rounds_each_row_then_takes_the_market_gain_as_the_rest() -> None:
    s = series(
        [D("1000.004"), D("1100.006")],
        {1: D("50.005")},
        income={1: D("10.005")},
        fees={1: D("-1.005")},
    )
    rows = {r.kind: r.amount for r in perf.steps(perf.figures(s))}
    # Half to even, as core.holdings.money and the read paths round.
    assert rows == {
        "start": D("1000.00"),
        "added": D("50.00"),
        "income": D("10.00"),
        "fees": D("-1.00"),
        "market": D("41.01"),
        "end": D("1100.01"),
    }


def test_gain_and_market_gain() -> None:
    s = series([D(1000), D(1500), D(1600)], {1: D(400)}, income={2: D(30)}, fees={2: D(-5)})
    fig = perf.figures(s)
    assert fig.gain == D("200.0000")
    assert fig.market_gain == D("175.0000")
    assert fig.added == D("400.0000")


# ---------------------------------------------------------------------------
# Returns with no flows agree
# ---------------------------------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(st.lists(positive, min_size=2, max_size=60))
def test_with_no_flows_every_return_is_the_value_change(values: list[Decimal]) -> None:
    s = series(values)
    fig = perf.figures(s)
    simple = values[-1] / values[0] - 1
    assert fig.your_return.basis == "whole_period"
    assert fig.your_return.value is not None
    assert abs(fig.your_return.value - simple) < TOL
    assert fig.investment_return.total.value is not None
    assert abs(fig.investment_return.total.value - simple) < TOL


def test_over_a_year_with_no_flows_the_yearly_rates_agree() -> None:
    days = 730
    values = [D(1000)] + [D(1000)] * (days - 1) + [D(1210)]
    s = series(values)
    fig = perf.figures(s)
    assert fig.your_return.basis == "yearly"
    assert fig.your_return.value is not None
    assert abs(fig.your_return.value - D("0.1")) < D("1e-8")
    yearly = fig.investment_return.yearly
    assert yearly is not None and yearly.value is not None
    assert abs(yearly.value - D("0.1")) < D("1e-8")


def test_one_year_exactly_is_a_whole_period_and_a_day_more_is_yearly() -> None:
    assert not perf.is_yearly(date(2025, 1, 1), date(2026, 1, 1))
    assert perf.is_yearly(date(2025, 1, 1), date(2026, 1, 2))
    # Feb 29's anniversary is Feb 28, as a lot's term.
    assert perf.is_yearly(date(2024, 2, 29), date(2025, 3, 1))
    assert not perf.is_yearly(date(2024, 2, 29), date(2025, 2, 28))


# ---------------------------------------------------------------------------
# Modified Dietz
# ---------------------------------------------------------------------------


def test_modified_dietz_weights_a_flow_by_the_part_of_the_period_it_was_in() -> None:
    # 10 days; 1,000 added on day 5 is invested for the 5 days after it.
    s = series([D(1000)] * 5 + [D(2000)] * 5 + [D(2150)], {5: D(1000)})
    rate = perf.figures(s).your_return
    assert rate.value == D(150) / (D(1000) + D(1000) * D(5) / D(10))


def test_nothing_invested_is_no_figure() -> None:
    # 200 out after the first of two days: the average money invested is 0.
    s = series([D(100), D(-100), D(-100)], {1: D(-200)})
    rate = perf.figures(s).your_return
    assert rate.value is None and rate.reason == perf.NOTHING_INVESTED


def test_an_empty_scope_has_no_value() -> None:
    fig = perf.figures(series([D(0), D(0), D(0)]))
    assert fig.your_return.reason == perf.NO_VALUE
    assert fig.investment_return.total.reason == perf.NO_VALUE


# ---------------------------------------------------------------------------
# The yearly rate (XIRR)
# ---------------------------------------------------------------------------


def _flows(s: perf.Series) -> list[tuple[date, Decimal]]:
    return s.flows()


@settings(max_examples=60, deadline=None)
@given(
    st.integers(min_value=400, max_value=2000),
    positive,
    # Rates the bracket holds: a deposit at least 200 days before the end, a
    # fall or rise the period can carry without leaving -99%..+1000% a year.
    st.decimals(min_value=D("0.8"), max_value=D("2.5"), places=4, allow_nan=False),
    st.dictionaries(st.integers(min_value=1, max_value=200), positive, max_size=6),
)
def test_the_yearly_rate_is_a_root_inside_its_final_bracket(
    days: int, start: Decimal, growth: Decimal, deposits: dict[int, Decimal]
) -> None:
    end_value = (start + sum(deposits.values(), D(0))) * growth
    values = [start] + [start] * (days - 1) + [end_value]
    s = series(values, deposits)
    rate = perf.yearly_rate(values[0], values[-1], _flows(s), s.opening, s.end)
    assert rate.value is not None, rate.reason
    terms = [(start, D(days) / perf.DAYS_A_YEAR)]
    terms += [(f, D((s.end - d).days) / perf.DAYS_A_YEAR) for d, f in _flows(s)]
    terms.append((-end_value, D(0)))
    below = perf._npv(rate.value - perf.RATE_WIDTH, terms)[0]
    above = perf._npv(rate.value + perf.RATE_WIDTH, terms)[0]
    assert below == 0 or above == 0 or (below > 0) != (above > 0)


def test_a_known_yearly_rate() -> None:
    # 1,000 at the start and 1,000 a year later, worth 2,310 after two years:
    # 1000*1.1^2 + 1000*1.1 = 2310.
    opening, end = date(2023, 1, 1), date(2024, 12, 31)
    mid = date(2023, 12, 31) + timedelta(days=1)
    n = (end - opening).days
    m = (end - mid).days
    assert (n, m) == (730, 365)
    rate = perf.yearly_rate(D(1000), D(2310), [(mid, D(1000))], opening, end)
    assert rate.value is not None and abs(rate.value - D("0.1")) < D("1e-9")


def test_no_sign_change_in_the_bracket_is_no_rate() -> None:
    # Money only ever leaves and the end value is larger than anything put in
    # could grow to: nothing in [-99%, +1000%] solves it.
    rate = perf.yearly_rate(D(1), D(10**9), [], date(2020, 1, 1), date(2022, 1, 1))
    assert rate.value is None and rate.reason == perf.NO_RATE


@settings(max_examples=60, deadline=None)
@given(random_series(max_days=30), st.decimals(min_value=D("0.01"), max_value=D("1000"), places=2))
def test_scaling_every_amount_leaves_the_rates_unchanged(s: perf.Series, k: Decimal) -> None:
    scaled = perf.Series(
        [
            perf.Day(d.on, d.value * k, d.added * k, d.joined * k, d.income * k, d.fees * k)
            for d in s.days
        ]
    )
    a, b = perf.figures(s), perf.figures(scaled)
    for x, y in (
        (a.your_return, b.your_return),
        (a.investment_return.total, b.investment_return.total),
    ):
        assert x.reason == y.reason
        if x.value is not None and y.value is not None:
            assert abs(x.value - y.value) < D("1e-15")


@settings(max_examples=100, deadline=None)
@given(random_series(max_days=30), st.data())
def test_how_a_days_flow_is_split_between_added_and_joined_changes_no_return(
    s: perf.Series, data: st.DataObject
) -> None:
    moved = perf.Series(
        [
            perf.Day(d.on, d.value, d.joined, d.added, d.income, d.fees)  # swapped
            for d in s.days
        ]
    )
    a, b = perf.figures(s), perf.figures(moved)
    assert a.gain == b.gain
    assert a.your_return == b.your_return
    assert a.investment_return.total == b.investment_return.total


def test_the_solver_takes_a_decade_of_daily_flows_quickly() -> None:
    import time

    opening = date(2015, 1, 1)
    days = 3650
    flows = [(opening + timedelta(days=i), D("25.00")) for i in range(1, days + 1, 3)]
    began = time.perf_counter()
    rate = perf.yearly_rate(D("10000"), D("60000"), flows, opening, opening + timedelta(days=days))
    elapsed = time.perf_counter() - began
    assert rate.value is not None
    assert elapsed < 5, elapsed  # a bound against a runaway, not a benchmark


# ---------------------------------------------------------------------------
# The time-weighted chain
# ---------------------------------------------------------------------------


def test_the_chain_leaves_the_money_added_out() -> None:
    # +10% on day 1, 1,000 added on day 2 with a flat market, +10% on day 3.
    s = series([D(1000), D(1100), D(2100), D(2310)], {2: D(1000)})
    chain = perf.figures(s).investment_return
    assert chain.total.value == D("1.21") - 1
    assert [g for _d, g in chain.growth] == [D("0.1"), D("0.1"), D("0.21")]


def test_a_day_that_wipes_the_value_out_nulls_the_chain_with_its_date() -> None:
    s = series([D(1000), D(1000), D(-50), D(100)])
    chain = perf.figures(s).investment_return
    assert chain.total.value is None
    assert chain.total.reason == perf.VALUE_WIPED_OUT
    assert chain.total.on == OPEN + timedelta(days=2)
    assert chain.growth[-1][1] is None


def test_days_with_nothing_invested_are_skipped() -> None:
    s = series([D(0), D(0), D(500), D(550)], joined={2: D(500)})
    chain = perf.figures(s).investment_return
    assert chain.total.value == D("0.1")


# ---------------------------------------------------------------------------
# Benchmark given the same flows
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(
    st.lists(moves, min_size=2, max_size=40),
    positive,
    st.dictionaries(st.integers(min_value=1, max_value=39), positive, max_size=5),
)
def test_a_benchmark_equal_to_the_scopes_own_index_makes_no_difference(
    steps: list[Decimal], start: Decimal, deposits: dict[int, Decimal]
) -> None:
    index = [D(100)]
    for m in steps[1:]:
        index.append(index[-1] * m)
    deposits = {i: f for i, f in deposits.items() if i < len(index)}
    values = grown(index, start, deposits)
    s = series(values, deposits)
    by_day = {OPEN + timedelta(days=i): v for i, v in enumerate(index)}
    fig = perf.figures(s)
    bench = perf.benchmark(s, by_day.get, fig.your_return)
    assert bench.end_value is not None and bench.difference_value is not None
    assert abs(bench.difference_value) <= D("0.0002") * len(index)
    if bench.difference_points is not None:
        assert abs(bench.difference_points) <= D("0.01")


def test_the_benchmark_receives_the_same_deposits() -> None:
    index = {OPEN: D(100), OPEN + timedelta(days=1): D(110), OPEN + timedelta(days=2): D(110)}
    # Yours stays flat; 1,000 is added on day 2.
    s = series([D(1000), D(1000), D(2000)], {2: D(1000)})
    bench = perf.benchmark(s, index.get, perf.figures(s).your_return)
    assert bench.end_value == D("2100.0000")
    assert bench.difference_value == D("-100.0000")
    assert [v for _d, v in bench.growth] == [D("0.1"), D("0.1")]


def test_a_benchmark_missing_a_day_is_no_total_return() -> None:
    index = {OPEN: D(100), OPEN + timedelta(days=2): D(110)}
    s = series([D(1000), D(1000), D(1000)])
    bench = perf.benchmark(s, index.get, perf.figures(s).your_return)
    assert bench.end_value is None
    assert bench.your_return.reason == perf.NO_TOTAL_RETURN


# ---------------------------------------------------------------------------
# A holding and a lot
# ---------------------------------------------------------------------------


def test_a_holding_return_counts_the_cash_it_paid_out() -> None:
    s = series([D(1000), D(1000)])
    assert perf.holding_return(s, D(0)).value == D(0)
    assert perf.holding_return(s, D(20)).value == D("0.02")


def test_a_lot_return_is_total_return_on_its_cost_across_a_later_split() -> None:
    acquired, end = date(2025, 3, 3), date(2025, 9, 1)
    # Raw closes: 100 on the acquisition day; a 2:1 split later; 55 at the end.
    # The provider's adjusted (split-neutral) index: 50 then 55, plus a
    # dividend worth 1% inside it.
    index = {acquired: D(50), end: D("55.55")}
    rate = perf.lot_return(
        close_on_acquired=D(100),
        basis=D(1000),
        quantity=D(10),
        index=index.get,
        acquired_on=acquired,
        end=end,
    )
    assert rate.basis == "whole_period"
    assert rate.value == D("0.111")
    # The same lot with no split: its raw close is the index's own level.
    unsplit = perf.lot_return(
        close_on_acquired=D(50),
        basis=D(500),
        quantity=D(10),
        index=index.get,
        acquired_on=acquired,
        end=end,
    )
    assert unsplit.value == rate.value


def test_a_lot_bought_at_a_discount_shows_it() -> None:
    day = date(2025, 1, 2)
    index = {day: D(100)}
    rate = perf.lot_return(
        close_on_acquired=D(100),
        basis=D(850),
        quantity=D(10),
        index=index.get,
        acquired_on=day,
        end=day,
    )
    assert rate.value is not None and rate.value.quantize(D("0.0001")) == D("0.1765")


@pytest.mark.parametrize("basis", [None, D(0)])
def test_a_lot_without_basis_has_no_return(basis: Decimal | None) -> None:
    day = date(2025, 1, 2)
    rate = perf.lot_return(
        close_on_acquired=D(1),
        basis=basis,
        quantity=D(1),
        index={day: D(1)}.get,
        acquired_on=day,
        end=day,
    )
    assert rate.reason == perf.NO_BASIS


def test_a_lot_held_over_a_year_is_a_yearly_rate() -> None:
    acquired, end = date(2022, 1, 3), date(2024, 1, 3)
    index = {acquired: D(100), end: D(121)}
    rate = perf.lot_return(
        close_on_acquired=D(100),
        basis=D(1000),
        quantity=D(10),
        index=index.get,
        acquired_on=acquired,
        end=end,
    )
    assert rate.basis == "yearly"
    assert rate.value is not None
    # 730 days: (1.21)^(365/730) - 1 = 10%.
    assert abs(rate.value - D("0.1")) < D("1e-15")


def test_total_return_without_an_index_is_no_figure() -> None:
    rate = perf.total_return({}.get, date(2025, 1, 1), date(2025, 2, 1))
    assert rate.reason == perf.NO_TOTAL_RETURN


def test_put_in_is_the_opening_value_plus_every_flow() -> None:
    s = series([D(100), D(150), D(150)], {1: D(40)}, joined={2: D(10)})
    assert [v for _d, v in perf.put_in(s)] == [D(100), D(140), D(150)]


def test_series_days_must_be_consecutive() -> None:
    with pytest.raises(ValueError):
        perf.Series([perf.Day(OPEN, D(1)), perf.Day(OPEN + timedelta(days=2), D(1))])


def test_percent() -> None:
    assert perf.Rate(D("0.073456")).percent() == D("7.35")
    assert perf.Rate(None, reason=perf.NO_VALUE).percent() is None


# ---------------------------------------------------------------------------
# The total-return index from stored factors
# ---------------------------------------------------------------------------


def test_the_index_chains_factors_from_the_first_stored_date() -> None:
    d = [date(2025, 3, 3) + timedelta(days=i) for i in range(3)]
    index = perf.chain_index({"tiingo": {d[0]: None, d[1]: D("1.1"), d[2]: D("1.1")}}, ["tiingo"])
    assert [index(day) for day in d] == [D(1), D("1.1"), D("1.21")]
    assert index(d[0] - timedelta(days=1)) is None  # before the first close
    assert index(d[2] + timedelta(days=3)) == D("1.21")  # a weekend carries the last level


def test_the_source_is_chosen_step_by_step() -> None:
    d = [date(2025, 3, 3) + timedelta(days=i) for i in range(4)]
    rows = {
        # The provider misses d[2]; its d[3] factor spans d[1]..d[3], so it
        # cannot take the step d[2] -> d[3] either.
        "tiingo": {d[0]: None, d[1]: D("1.1"), d[3]: D("1.21")},
        "eodhd": {d[1]: None, d[2]: D("1.5"), d[3]: D("1.5")},
    }
    index = perf.chain_index(rows, ["tiingo", "eodhd"])
    assert index(d[1]) == D("1.1")
    assert index(d[2]) == D("1.65")  # the fallback's step d[1] -> d[2]
    assert index(d[3]) == D("2.475")  # and d[2] -> d[3]: no overlap with tiingo's d[3]


def test_a_step_no_source_can_take_starts_a_new_segment() -> None:
    d = [date(2025, 3, 3) + timedelta(days=i) for i in range(4)]
    index = perf.chain_index(
        {"tiingo": {d[0]: None, d[1]: D("1.2"), d[2]: None, d[3]: D("1.1")}}, ["tiingo"]
    )
    assert index.broken_at == [d[2]]
    # Within a segment the figures stand; one spanning the gap has no index.
    assert index.within(d[0], d[1])(d[1]) == D("1.2")
    assert index.within(d[2], d[3])(d[3]) == D("1.1")
    assert index.within(d[0], d[3])(d[0]) is None
    rate = perf.total_return(index.within(d[0], d[3]), d[0], d[3])
    assert rate.reason == perf.NO_TOTAL_RETURN
    assert perf.total_return(index.within(d[2], d[3]), d[2], d[3]).value == D("0.1")


def test_nothing_invested_before_the_last_day_has_no_yearly_rate() -> None:
    rate = perf.yearly_rate(
        D(0), D(1000), [(date(2024, 1, 1), D(1000))], date(2021, 1, 1), date(2024, 1, 1)
    )
    assert rate.value is None and rate.reason == perf.NOTHING_INVESTED
    fig = perf.figures(series([D(0)] * 400 + [D(1000)], {400: D(1000)}))
    assert fig.your_return.reason == perf.NOTHING_INVESTED


# ---------------------------------------------------------------------------
# Wide inputs: zero and negative values, an empty opening, flows on the last
# day and deposits close to the end
# ---------------------------------------------------------------------------

anything = st.decimals(min_value=D("-5000"), max_value=D("100000"), places=4, allow_nan=False)


@st.composite
def wide_series(draw: st.DrawFn, *, max_days: int = 40) -> perf.Series:
    n = draw(st.integers(min_value=1, max_value=max_days))
    values = draw(st.lists(st.one_of(st.just(D(0)), anything), min_size=n + 1, max_size=n + 1))
    if draw(st.booleans()):
        values[0] = D(0)  # an empty opening
    late = st.integers(min_value=max(1, n - 2), max_value=n)  # on or near the last day
    picks = st.dictionaries(
        st.one_of(late, st.integers(min_value=1, max_value=n)), money, max_size=5
    )
    return series(values, draw(picks), joined=draw(picks), income=draw(picks), fees=draw(picks))


@settings(max_examples=400, deadline=None)
@given(wide_series())
def test_any_series_gives_figures_or_reasons(s: perf.Series) -> None:
    fig = perf.figures(s)
    rows = perf.steps(fig)
    assert sum((r.amount for r in rows[1:-1]), rows[0].amount) == rows[-1].amount
    for rate in (fig.your_return, fig.investment_return.total):
        assert (rate.value is None) == (rate.reason is not None)
    chain = fig.investment_return
    if chain.total.reason == perf.VALUE_WIPED_OUT:
        assert chain.total.on is not None


@settings(max_examples=80, deadline=None)
@given(
    st.integers(min_value=400, max_value=1500),
    st.one_of(st.just(D(0)), positive),
    st.decimals(min_value=D("0.8"), max_value=D("2.5"), places=4, allow_nan=False),
    st.data(),
)
def test_the_yearly_rate_with_an_empty_opening_and_late_deposits(
    days: int, start: Decimal, growth: Decimal, data: st.DataObject
) -> None:
    keys = st.integers(min_value=1, max_value=days)  # the last day included
    deposits = data.draw(st.dictionaries(keys, positive, min_size=1, max_size=4))
    end_value = (start + sum(deposits.values(), D(0))) * growth
    opening = date(2020, 1, 1)
    end = opening + timedelta(days=days)
    flows = [(opening + timedelta(days=k), f) for k, f in deposits.items()]
    rate = perf.yearly_rate(start, end_value, flows, opening, end)
    if rate.value is None:
        assert rate.reason in (perf.NO_RATE, perf.NOTHING_INVESTED)
        if start == 0 and all(d == end for d, _f in flows):
            assert rate.reason == perf.NOTHING_INVESTED
        return
    terms = [(start, D(days) / perf.DAYS_A_YEAR)] if start else []
    terms += [(f, D((end - d).days) / perf.DAYS_A_YEAR) for d, f in flows]
    terms.append((-end_value, D(0)))
    below = perf._npv(rate.value - perf.RATE_WIDTH, terms)[0]
    above = perf._npv(rate.value + perf.RATE_WIDTH, terms)[0]
    assert below == 0 or above == 0 or (below > 0) != (above > 0)


def test_the_figures_guard_an_index_with_a_gap_themselves() -> None:
    """A ReturnIndex passed as it is never compares two segments' levels."""
    d = [date(2025, 3, 3) + timedelta(days=i) for i in range(4)]
    index = perf.chain_index(
        {"tiingo": {d[0]: None, d[1]: D("1.2"), d[2]: None, d[3]: D("1.1")}}, ["tiingo"]
    )
    assert perf.total_return(index, d[0], d[3]).reason == perf.NO_TOTAL_RETURN
    s = perf.Series([perf.Day(d[i], D(100)) for i in range(4)])
    bench = perf.benchmark(s, index, perf.figures(s).your_return)
    assert bench.your_return.reason == perf.NO_TOTAL_RETURN
    lot = perf.lot_return(
        close_on_acquired=D(1), basis=D(1), quantity=D(1), index=index, acquired_on=d[0], end=d[3]
    )
    assert lot.reason == perf.NO_TOTAL_RETURN
