"""seed-demo's current month (#733): the two complete months' rows again,
limited to those dated on or before the ledger day, so the demo budget, the
Dashboard and the reports open on a month with activity.

The seed has to hold on every day of a month, so each test pins the clock:
the 1st (only the first paycheck has happened), the 15th (mid-month, the
rent still to come) and the last day (every row is there), plus the rent's
own day, when the posted rent meets the schedule's occurrence.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import budgets
from purser.models import Match, Schedule, Transaction
from purser.seed import DEMO_PAYDAYS, DEMO_SPEND, DEMO_TRANSFER_DAY, seed_demo
from tests.conftest import PinnedClock

FIRST = date(2026, 3, 1)
MID = date(2026, 3, 15)
LAST = date(2026, 3, 31)
# Per complete month: two paychecks, eight purchases and one transfer.
COMPLETE_MONTH_ROWS = 11
# day -> (rows seeded in the current month, spent on the monthly budget
# lines, earned). Utilities (the 8th) is a yearly line, so it is spending
# but not part of the monthly total.
CURRENT_MONTH = {
    FIRST: (1, Decimal("0.00"), Decimal("2400.00")),
    MID: (7, Decimal("266.65"), Decimal("4800.00")),
    LAST: (11, Decimal("2187.80"), Decimal("4800.00")),
}
DAYS = pytest.mark.parametrize("day", [FIRST, MID, LAST], ids=["first", "mid", "last"])


def _seed(session: Session, clock: PinnedClock, day: date) -> dict[str, int]:
    clock.set(datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC))
    return seed_demo(session)


def _status(session: Session) -> dict[str, Any]:
    return budgets.budget_status(session, budgets.resolve_budget(session, "active"))


def _states(out: dict[str, Any]) -> dict[str, str]:
    return {row["category"]: row["state"] for row in out["lines"] + out["yearly_lines"]}


def _rent(session: Session, month: date, status: str) -> int:
    # The rent is the seed's one bill; the other schedule pays the card.
    rent = session.execute(
        select(Schedule.id).where(Schedule.counterparty_account_id.is_(None))
    ).scalar_one()
    by_schedule = session.execute(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.schedule_id == rent,
            Transaction.status == status,
            Transaction.date >= month,
            Transaction.date < date(month.year, month.month + 1, 1),
        )
    ).scalar_one()
    return int(by_schedule)


def test_the_fixture_days_follow_the_seed() -> None:
    """The expectations above are the seed's own rows, counted by day."""
    for day, (rows, _, earned) in CURRENT_MONTH.items():
        paychecks = sum(payday <= day.day for payday in DEMO_PAYDAYS)
        purchases = sum(row[0] <= day.day for row in DEMO_SPEND)
        assert rows == paychecks + purchases + (day.day >= DEMO_TRANSFER_DAY)
        assert earned == paychecks * Decimal("2400.00")
    # No row is dated past the 28th, so every month holds every row.
    assert max([*DEMO_PAYDAYS, DEMO_TRANSFER_DAY, *(row[0] for row in DEMO_SPEND)]) <= 28


class TestCurrentMonthToDate:
    @DAYS
    def test_seeds_the_current_month_up_to_the_ledger_day(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock, day: date
    ) -> None:
        stats = _seed(db_session, pinned_clock, day)
        rows, _, _ = CURRENT_MONTH[day]
        assert stats["transactions"] == 2 * COMPLETE_MONTH_ROWS + rows
        month = day.replace(day=1)
        posted = db_session.execute(
            select(Transaction.date).where(
                Transaction.status == "posted", Transaction.date >= month
            )
        ).scalars()
        dates = list(posted)
        assert len(dates) == rows
        # Nothing that has happened is dated in the future.
        assert all(when <= day for when in dates)
        # The two months before it are complete, as they always were.
        earlier = db_session.execute(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.status == "posted", Transaction.date < month)
        ).scalar_one()
        assert earlier == 2 * COMPLETE_MONTH_ROWS
        assert db_session.execute(select(func.min(Transaction.date))).scalar_one() == date(
            2026, 1, 1
        )

    @DAYS
    def test_the_current_month_budget_shows_what_was_spent(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock, day: date
    ) -> None:
        _seed(db_session, pinned_clock, day)
        _, spent, earned = CURRENT_MONTH[day]
        out = _status(db_session)
        assert out["period"] == "2026-03"
        assert out["totals"]["expense"]["actual"] == spent
        assert out["totals"]["income"]["actual"] == earned
        # The yearly line counts the year to date: January, February and
        # the 8th of this month once it has passed.
        yearly = {row["category"]: row for row in out["yearly_lines"]}
        utilities = Decimal("237.10") + (Decimal("118.55") if day.day >= 8 else Decimal("0.00"))
        assert yearly["expenses.utilities"]["actual"] == utilities

    @DAYS
    def test_a_line_is_over_or_projected_over(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock, day: date
    ) -> None:
        """Before the 19th the rent is a scheduled bill still to come, so
        housing is projected over; after it the rent is posted and housing is
        over. Dining is over from the 11th."""
        _seed(db_session, pinned_clock, day)
        out = _status(db_session)
        states = _states(out)
        rows = {row["category"]: row for row in out["lines"]}
        month = day.replace(day=1)
        if day.day < 19:
            assert states["expenses.housing"] == "projected_over"
            assert rows["expenses.housing"]["scheduled_remaining"] == Decimal("1850.00")
            assert _rent(db_session, month, "expected") == 1
        else:
            assert states["expenses.housing"] == "over"
            assert rows["expenses.housing"]["actual"] == Decimal("1850.00")
            assert rows["expenses.housing"]["scheduled_remaining"] == Decimal("0.00")
            assert _rent(db_session, month, "expected") == 0
        assert states["expenses.dining"] == ("over" if day.day >= 11 else "on_track")
        assert states["expenses.groceries"] == "on_track"
        assert out["counts"]["over"] + out["counts"]["projected_over"] >= 1

    @DAYS
    def test_a_second_seed_adds_nothing(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock, day: date
    ) -> None:
        _seed(db_session, pinned_clock, day)
        count = select(func.count()).select_from(Transaction)
        before = db_session.execute(count).scalar_one()
        assert seed_demo(db_session) == {"skipped": 1}
        assert db_session.execute(count).scalar_one() == before

    def test_on_the_rent_day_the_posted_rent_settles_the_occurrence(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock
    ) -> None:
        """On the 19th both exist: the seeded rent row and the schedule's
        occurrence for the same day. Matching pairs them, so the rent is
        counted once, in the budget and in the forecast."""
        _seed(db_session, pinned_clock, date(2026, 3, 19))
        month = date(2026, 3, 1)
        assert _rent(db_session, month, "expected") == 0
        assert _rent(db_session, month, "void") == 1
        assert db_session.execute(select(func.count()).select_from(Match)).scalar_one() == 1
        rows = {row["category"]: row for row in _status(db_session)["lines"]}
        assert rows["expenses.housing"]["actual"] == Decimal("1850.00")
        assert rows["expenses.housing"]["scheduled_remaining"] == Decimal("0.00")

    def test_a_short_month_holds_every_row(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock
    ) -> None:
        stats = _seed(db_session, pinned_clock, date(2027, 2, 28))
        assert stats["transactions"] == 3 * COMPLETE_MONTH_ROWS
        assert db_session.execute(select(func.min(Transaction.date))).scalar_one() == date(
            2026, 12, 1
        )
