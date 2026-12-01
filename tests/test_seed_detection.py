"""seed-demo and the daily schedule detection (#787): the demo's restaurants,
coffee and grocery runs are not bills.

The seed posts three months, the current one to date (#733). A row that
repeats on the same day every month makes the detector propose a schedule
for its payee from the third charge: right for the paychecks, the utility
bill and the monthly savings transfer, wrong for a burrito. So in the two
earlier months those purchases fall on other days (DEMO_EARLIER_MONTHS).
This seeds a fresh database, runs the detection the daily job runs and
checks who gets a suggestion early, mid and late in a month.
"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import budgets, schedules
from purser.models import Suggestion
from purser.seed import DEMO_EARLIER_MONTHS, DEMO_SPEND, seed_demo
from tests.conftest import PinnedClock

PAYROLL = "Acme Corp Payroll"
UTILITIES = "City Utilities"
# The checking -> savings transfer on the 16th; a transfer has no payee.
SAVINGS = "transfer to assets.savings"

# The ledger day -> what the detector should suggest. By the 5th payroll has
# paid five times (the 1st and the 15th); the utility bill on the 8th and the
# transfer on the 16th need the current month's charge for a third. The rent
# is already a schedule, so it is never suggested.
EXPECTED = {
    date(2026, 3, 5): {PAYROLL},
    date(2026, 3, 20): {PAYROLL, UTILITIES, SAVINGS},
    date(2026, 3, 31): {PAYROLL, UTILITIES, SAVINGS},
    # The last day of a month after two 31-day months (July, August).
    date(2026, 9, 30): {PAYROLL, UTILITIES, SAVINGS},
}


def _seed(session: Session, clock: PinnedClock, day: date) -> None:
    clock.set(datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC))
    seed_demo(session)


@pytest.mark.parametrize("day", list(EXPECTED), ids=["5th", "20th", "last", "last-long"])
def test_only_payroll_utilities_and_the_transfer_are_suggested(
    clean_db: None, db_session: Session, pinned_clock: PinnedClock, day: date
) -> None:
    _seed(db_session, pinned_clock, day)
    # What the daily job (schedules.detect_job) runs.
    schedules.detect_schedules(db_session, actor_token_id=None)
    open_rows = db_session.execute(
        select(Suggestion).where(Suggestion.kind == "schedule", Suggestion.status == "open")
    ).scalars()
    suggested = {
        row.draft["payee"] or f"transfer to {row.draft['counterparty_account']}"
        for row in open_rows
    }
    assert suggested == EXPECTED[day]


def test_the_earlier_months_keep_each_category_total() -> None:
    """Moving a purchase changes its day and its amount, never what a month
    spends on a category: the budget and report figures stay as quoted."""
    current: dict[str, Decimal] = {}
    for _, _, category, amount, _ in DEMO_SPEND:
        current[category] = current.get(category, Decimal(0)) + Decimal(amount)
    for index in (0, 1):
        month: dict[str, Decimal] = {}
        for _, _, category, amount, payee in DEMO_SPEND:
            if payee in DEMO_EARLIER_MONTHS:
                amount = DEMO_EARLIER_MONTHS[payee][index][1]
            month[category] = month.get(category, Decimal(0)) + Decimal(amount)
        assert month == current
    # Every day exists in every month.
    assert all(day <= 28 for pair in DEMO_EARLIER_MONTHS.values() for day, _ in pair)


def test_each_earlier_month_spends_what_it_did(
    clean_db: None, db_session: Session, pinned_clock: PinnedClock
) -> None:
    """The two complete months report the same dining, coffee and grocery
    figures the budget docs quote."""
    _seed(db_session, pinned_clock, date(2026, 3, 31))
    budget = budgets.resolve_budget(db_session, "active")
    for period in ("2026-01", "2026-02"):
        rows = {
            row["category"]: row
            for row in budgets.budget_status(db_session, budget, period=period)["lines"]
        }
        assert rows["expenses.dining"]["actual"] == Decimal("86.45")
        assert rows["expenses.dining"]["everything_else"]["actual"] == Decimal("80.20")
        assert rows["expenses.dining.coffee"]["actual"] == Decimal("6.25")
        assert rows["expenses.groceries"]["actual"] == Decimal("251.35")
