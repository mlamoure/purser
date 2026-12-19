"""The blended benchmark's index (issue #1347, decision 374): one ETF per
class weighted by the scope's target, rebalanced on every price date.

Pure arithmetic on synthetic levels; every figure is a Decimal (guardrail 1).
"""

from datetime import date, timedelta
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from purser.core import performance as perf

D = Decimal
LOOKBACK = timedelta(days=10)
FRIDAY = date(2026, 3, 6)
SATURDAY = FRIDAY + timedelta(days=1)
MONDAY = FRIDAY + timedelta(days=3)


def _index(start: date, daily: list[str]) -> perf.ReturnIndex:
    """A leg stored on consecutive days from ``start``: level 1, then each
    day's step."""
    points = [(start, D(1))]
    for n, step in enumerate(daily, start=1):
        points.append((start + timedelta(days=n), points[-1][1] * D(step)))
    return perf.ReturnIndex([points])


def _levels(points: list[tuple[date, str]]) -> perf.ReturnIndex:
    return perf.ReturnIndex([[(d, D(v)) for d, v in points]])


class TestBlend:
    def test_two_legs_give_the_weighted_return_each_day(self) -> None:
        start = date(2026, 1, 1)
        stocks = _index(start, ["1.01", "0.98", "1.03"])
        bonds = _index(start, ["1.001", "1.002", "0.999"])
        index = perf.blend(
            [(D("0.6"), stocks), (D("0.4"), bonds)],
            start,
            start + timedelta(days=3),
            lookback=LOOKBACK,
        )
        assert index(start) == 1
        expected = D(1)
        for n, (a, b) in enumerate(
            [("1.01", "1.001"), ("0.98", "1.002"), ("1.03", "0.999")], start=1
        ):
            expected *= D("0.6") * D(a) + D("0.4") * D(b)
            assert index(start + timedelta(days=n)) == expected
        # Rebalanced daily: not the weighted sum of the legs' own growth.
        last = start + timedelta(days=3)
        drifted = D("0.6") * stocks(last) + D("0.4") * bonds(last)  # type: ignore[operator]
        assert index(last) != drifted

    def test_a_single_leg_at_weight_one_is_the_leg(self) -> None:
        start = date(2026, 1, 1)
        leg = _index(start, ["1.01", "0.97", "1.02", "1.005"])
        index = perf.blend([(D(1), leg)], start, start + timedelta(days=4), lookback=LOOKBACK)
        for n in range(5):
            day = start + timedelta(days=n)
            assert index(day) == leg(day)

    def test_an_opening_on_a_saturday_is_based_on_friday(self) -> None:
        """Legs stored Friday and Monday: the blend has a level on the
        Saturday opening, and Monday's step is the weighted Friday-to-Monday
        return."""
        a = _levels([(FRIDAY, "1"), (MONDAY, "1.02")])
        b = _levels([(FRIDAY, "1"), (MONDAY, "0.99")])
        index = perf.blend([(D("0.5"), a), (D("0.5"), b)], SATURDAY, MONDAY, lookback=LOOKBACK)
        assert index(SATURDAY) == 1
        assert index(FRIDAY) == 1  # its base
        assert index(MONDAY) == D("0.5") * D("1.02") + D("0.5") * D("0.99")
        assert index.within(SATURDAY, MONDAY)(MONDAY) == D("1.005")

    def test_no_leg_data_in_the_ten_days_before_the_opening_has_no_level(self) -> None:
        opening = date(2026, 3, 20)
        early = _levels([(opening - timedelta(days=30), "1"), (opening + timedelta(days=1), "1.1")])
        later = _levels([(opening + timedelta(days=1), "1")])
        index = perf.blend(
            [(D("0.5"), early), (D("0.5"), later)],
            opening,
            opening + timedelta(days=5),
            lookback=LOOKBACK,
        )
        assert index(opening) is None

    def test_a_leg_with_no_level_by_the_opening_has_no_level(self) -> None:
        """Every leg needs a level on the base: one that starts after the
        opening leaves the blend without one there."""
        opening = date(2026, 3, 20)
        a = _levels([(opening - timedelta(days=2), "1"), (opening + timedelta(days=1), "1.1")])
        b = _levels([(opening + timedelta(days=1), "1")])
        index = perf.blend(
            [(D("0.5"), a), (D("0.5"), b)], opening, opening + timedelta(days=1), lookback=LOOKBACK
        )
        assert index(opening) is None

    def test_a_legs_gap_splits_the_segment(self) -> None:
        start = date(2026, 1, 1)
        whole = _index(start, ["1.01"] * 6)
        gap = start + timedelta(days=3)
        broken = perf.ReturnIndex(
            [
                [(start + timedelta(days=n), D("1.02") ** n) for n in range(3)],
                [(gap + timedelta(days=n), D("1.02") ** n) for n in range(4)],
            ]
        )
        end = start + timedelta(days=6)
        index = perf.blend([(D("0.5"), whole), (D("0.5"), broken)], start, end, lookback=LOOKBACK)
        assert index.broken_at == [gap]
        assert index.within(start, end)(end) is None
        assert index.within(gap, end)(end) is not None
        # A figure across the gap is no_total_return, as for one symbol.
        rate = perf.total_return(index, start, end)
        assert rate.value is None and rate.reason == perf.NO_TOTAL_RETURN

    def test_legs_with_different_trading_days_step_on_the_union(self) -> None:
        """A coin leg stored every day, a fund leg on weekdays: the blend
        steps on every day, the fund's level carried over the weekend."""
        coin = _levels([(FRIDAY + timedelta(days=n), str(1 + n)) for n in range(4)])
        fund = _levels([(FRIDAY, "1"), (MONDAY, "1.1")])
        index = perf.blend([(D("0.5"), coin), (D("0.5"), fund)], FRIDAY, MONDAY, lookback=LOOKBACK)
        saturday = D("0.5") * D(2) + D("0.5")
        sunday = saturday * (D("0.5") * D(3) / D(2) + D("0.5"))
        monday = sunday * (D("0.5") * D(4) / D(3) + D("0.5") * D("1.1"))
        assert index(SATURDAY) == saturday
        assert index(SATURDAY + timedelta(days=1)) == sunday
        assert index(MONDAY) == monday

    def test_no_legs_no_level(self) -> None:
        start = date(2026, 1, 1)
        assert perf.blend([], start, start, lookback=LOOKBACK)(start) is None


ratio = st.decimals(min_value=D("0.5"), max_value=D("1.5"), places=4)


@settings(max_examples=60, deadline=None)
@given(
    st.lists(st.integers(min_value=1, max_value=100), min_size=1, max_size=4),
    st.data(),
)
def test_each_step_lies_between_the_legs_lowest_and_highest_ratio(
    shares: list[int], data: st.DataObject
) -> None:
    """For any legs and weights adding up to 1, every day's step of the
    blend is a weighted mean of the legs' ratios that day: between the
    lowest and the highest. Decimal throughout."""
    total = sum(shares)
    weights = [D(s) / D(total) for s in shares]
    weights[-1] = D(1) - sum(weights[:-1], D(0))  # exactly 1
    days = data.draw(st.integers(min_value=1, max_value=12))
    start = date(2026, 1, 1)
    legs = [_index(start, [str(data.draw(ratio)) for _ in range(days)]) for _ in weights]
    index = perf.blend(
        list(zip(weights, legs, strict=True)),
        start,
        start + timedelta(days=days),
        lookback=LOOKBACK,
    )
    for n in range(1, days + 1):
        day, before = start + timedelta(days=n), start + timedelta(days=n - 1)
        level, previous = index(day), index(before)
        assert isinstance(level, Decimal) and isinstance(previous, Decimal)
        step = level / previous
        ratios = [leg(day) / leg(before) for leg in legs]  # type: ignore[operator]
        tolerance = D("1e-20")
        assert min(ratios) - tolerance <= step <= max(ratios) + tolerance
