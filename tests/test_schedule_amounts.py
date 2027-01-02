# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""One answer for a planned payment: its amount, whether that is an estimate,
and where it comes from in words (#1900)."""

from datetime import date
from decimal import Decimal

import pytest

from purser import occurrences, schedule_amounts
from purser.core import amounts
from purser.models import Schedule
from tests.test_schedule_figures import CLOSE_DAY, Setting, World, post, world  # noqa: F401

D = Decimal
SLOTS = tuple(date(2026, m, 28) for m in (3, 4, 5))


def card(payment: str | None, later: str | None, **extra: object) -> Setting:
    values: dict[str, object] = {
        "amount_type": "estimated",
        "basis": "rolling_avg_3",
        "amount": None,
        "close_day": CLOSE_DAY,
        **extra,
    }
    return Setting("card", payment=payment, later=later, **values)  # type: ignore[arg-type]


def bill(basis: str | None, amount: str | None, payments: int = 0) -> Setting:
    return Setting("bill", "estimated" if basis else "fixed", basis, amount, payments=payments)


OPEN = "50.00 charged so far, plus 12.55 a day until Apr 5"
CLOSED = "Statement closed Mar 5"
AVERAGE = "Average of the last 6 statements"


@pytest.mark.parametrize(
    ("setting", "sources"),
    [
        (bill(None, "-120.00"), ["= Fixed amount"] * 3),
        (bill("last", None, 5), ["≈ The last payment, Feb 27"] * 3),
        (bill("rolling_avg_3", None, 5), ["≈ Average of the last 3 payments"] * 3),
        # Five payments on record: the words say what was read, not what was asked.
        (bill("rolling_avg_12", None, 5), ["≈ Average of the last 5 payments"] * 3),
        (bill("rolling_avg_12", None, 1), ["≈ The last payment, Feb 27"] * 3),
        (bill("last", "-120.00"), ["≈ Amount until there are past payments"] * 3),
        (bill("last", None), ["≈ No past payments to estimate from"] * 3),
        (
            card("statement_balance", "statement_average"),
            [f"= {CLOSED}", f"≈ {OPEN}", f"≈ {AVERAGE}"],
        ),
        (
            card("statement_balance", "same_cycle_last_year"),
            [f"= {CLOSED}", f"≈ {OPEN}", "≈ The statement that closed May 5, 2025"],
        ),
        (
            card("statement_balance", "fixed", amount="-40.00"),
            [f"= {CLOSED}", f"≈ {OPEN}", "≈ An amount you typed"],
        ),
        (
            card("cycle_to_date", "none"),
            [f"= {CLOSED}", "≈ 50.00 charged so far", "≈ No estimate"],
        ),
        (
            card("current_balance", "statement_average"),
            ["≈ 401.00 owed today", f"≈ {AVERAGE}", f"≈ {AVERAGE}"],
        ),
        (
            card("minimum_due", "statement_average", amount="-40.00"),
            ["= The minimum due you typed"] * 3,
        ),
        # Less is owed than the minimum typed: the payment is what is owed.
        (
            card("minimum_due", "statement_average", amount="-360.00"),
            [f"= {CLOSED}", "= The minimum due you typed", "= The minimum due you typed"],
        ),
        (card("fixed", "statement_average", amount="-40.00"), ["= Fixed amount"] * 3),
        (
            card("statement_balance", "statement_average", empty_card=True, amount="-40.00"),
            [
                "≈ Amount until there are past payments",
                "≈ 0.00 charged so far",
                "≈ Amount until there are past payments",
            ],
        ),
    ],
)
def test_each_figure_says_where_it_comes_from(
    world: World, setting: Setting, sources: list[str]
) -> None:
    schedule = world.schedule(setting)
    figures = schedule_amounts.planned(world.session, schedule, SLOTS)
    assert [f"{'≈' if figures[s].estimated else '='} {figures[s].source}" for s in SLOTS] == sources
    for figure in figures.values():
        assert figure.estimated or figure.amount != 0


def test_money_since_the_close_is_in_the_words(world: World) -> None:
    legs = [(world.card, D("51.00")), (world.checking, D("-51.00"))]
    schedule = world.schedule(card("statement_balance", "none"))
    post(world.session, date(2026, 3, 9), legs, "posted")
    figure = schedule_amounts.planned(world.session, schedule, SLOTS[:1])[SLOTS[0]]
    assert figure.amount == D("-300")
    assert (figure.source, figure.source_plain) == (
        "Statement of 351.00 closed Mar 5, less 51.00 paid or credited since",
        CLOSED,
    )


def test_thousands_and_years_read_plainly() -> None:
    today = date(2026, 12, 30)
    assert amounts.balance(D("12345.6")).text == "12,345.60 owed today"
    source = amounts.so_far(D(25), D(80), date(2027, 1, 20), today)
    assert source.text == "25.00 charged so far, plus 80.00 a day until Jan 20, 2027"
    assert source.plain == "Charged so far, plus the usual daily spending until Jan 20, 2027"


class TestNextPayments:
    def _saved(self, world: World, setting: Setting) -> Schedule:
        from purser import schedules

        schedule = world.schedule(setting)
        schedules.materialize_schedule(world.session, schedule)
        return schedule

    def _read(self, world: World, schedule: Schedule, count: int = 3) -> list[tuple[object, ...]]:
        return [
            (p.date.isoformat(), str(p.amount), p.estimated, p.source)
            for p in schedule_amounts.next_payments(world.session, schedule, count)
        ]

    def test_rows_then_the_rules_free_slots(self, world: World) -> None:
        schedule = self._saved(world, card("statement_balance", "statement_average"))
        assert self._read(world, schedule) == [
            ("2026-03-28", "-351.0000", False, CLOSED),
            ("2026-04-28", "-376.2220", True, OPEN),
            ("2026-05-28", "-378.5000", True, AVERAGE),
        ]

    def test_no_amount_says_why(self, world: World) -> None:
        schedule = self._saved(world, card("cycle_to_date", "none"))
        assert self._read(world, schedule)[2] == ("2026-05-28", "None", False, "No estimate")

    def test_a_row_behind_its_figure_drops_the_money(self, world: World) -> None:
        schedule = self._saved(world, card("current_balance", "statement_average"))
        spend = [(world.card, D("-3.00")), (world.spending, D("3.00"))]
        post(world.session, date(2026, 3, 10), spend, "posted")
        assert self._read(world, schedule, 1) == [
            ("2026-03-28", "-401.0000", True, "The balance owed today")
        ]

    def test_an_amount_of_its_own_is_known(self, world: World) -> None:
        from purser import schedules

        schedule = self._saved(world, card("current_balance", "statement_average"))
        [row, *_] = schedules._live_instances(world.session, schedule)
        schedules._set_instance_amount(world.session, row, D("-75.00"), schedule.account_id)
        occurrences.ensure(world.session, row).amount_overridden = True
        world.session.flush()
        assert self._read(world, schedule, 1) == [
            ("2026-03-28", "-75.00", False, "Set for this payment")
        ]
