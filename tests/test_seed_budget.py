"""seed-demo's budget (#706): one active budget sized against the seeded
transactions so the demo shows on-track, projected-over and over lines.

The seeded transactions fill the two months before the ledger day and the
current month up to it (#733), and the rent schedule falls on the 19th, so
the clock is pinned to the 10th of a month: the current month still expects
the rent, and the two months before it are complete.
tests/test_seed_current_month.py covers the other days of a month.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import budgets
from purser.models import Budget
from purser.seed import DEMO_BUDGET, DEMO_BUDGET_LINES, seed_demo
from tests.conftest import PinnedClock


def _pin(pinned_clock: PinnedClock) -> None:
    pinned_clock.set(datetime(2026, 11, 10, 12, 0, tzinfo=UTC))


def _states(out: dict[str, Any]) -> dict[str, str]:
    return {row["category"]: row["state"] for row in out["lines"] + out["yearly_lines"]}


def _demo(session: Session) -> Budget:
    return budgets.resolve_budget(session, DEMO_BUDGET)


class TestSeedBudget:
    def test_seeds_one_active_budget_with_its_lines(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock
    ) -> None:
        _pin(pinned_clock)
        stats = seed_demo(db_session)
        assert stats["budgets"] == 1
        budget = _demo(db_session)
        assert budget.is_active
        # It starts with the seeded history: two months before the ledger day.
        assert budget.starts_on == date(2026, 9, 1)
        detail = budgets.get_budget(db_session, budget)
        lines = {line["category"]: line for line in detail["lines"]}
        assert set(lines) == {category for category, _, _ in DEMO_BUDGET_LINES}
        assert lines["expenses.utilities"]["period"] == "yearly"
        assert lines["income.salary"]["kind"] == "income"
        assert detail["warnings"] == []

    def test_a_seeded_month_shows_over_and_on_track_lines(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock
    ) -> None:
        _pin(pinned_clock)
        seed_demo(db_session)
        out = budgets.budget_status(db_session, _demo(db_session), period="2026-10")
        assert _states(out) == {
            "income.salary": "on_track",
            "expenses.housing": "over",
            "expenses.groceries": "on_track",
            "expenses.dining": "over",
            "expenses.dining.coffee": "on_track",
            "expenses.utilities": "on_track",
        }
        rows = {row["category"]: row for row in out["lines"]}
        assert rows["expenses.dining"]["actual"] == Decimal("86.45")
        # Coffee is a sub-allocation: dining reports everything else.
        assert rows["expenses.dining.coffee"]["parent"] == "expenses.dining"
        assert rows["expenses.dining"]["everything_else"]["budget"] == Decimal("65.00")
        assert rows["expenses.dining"]["everything_else"]["actual"] == Decimal("80.20")
        assert out["totals"]["expense"]["budget"] == Decimal("2175.00")
        assert out["totals"]["expense"]["actual"] == Decimal("2187.80")
        assert out["totals"]["income"]["actual"] == Decimal("4800.00")
        assert out["counts"]["over"] == 2

    def test_the_current_month_projects_the_rent_over(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock
    ) -> None:
        _pin(pinned_clock)
        seed_demo(db_session)
        out = budgets.budget_status(db_session, budgets.resolve_budget(db_session, "active"))
        assert out["period"] == "2026-11" and out["paced"]
        states = _states(out)
        assert states["expenses.housing"] == "projected_over"
        assert states["expenses.groceries"] == "on_track"
        rows = {row["category"]: row for row in out["lines"]}
        assert rows["expenses.housing"]["scheduled_remaining"] == Decimal("1850.00")
        # The month to date: groceries on the 3rd, dining on the 5th.
        assert rows["expenses.groceries"]["actual"] == Decimal("84.12")
        assert out["totals"]["expense"]["actual"] == Decimal("107.52")
        # The yearly line is judged on the year to date: both complete
        # months and this month's bill on the 8th.
        yearly = {row["category"]: row for row in out["yearly_lines"]}
        assert yearly["expenses.utilities"]["actual"] == Decimal("355.65")

    def test_a_forced_reseed_keeps_one_demo_budget(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock
    ) -> None:
        _pin(pinned_clock)
        seed_demo(db_session)
        assert seed_demo(db_session, force=True)["budgets"] == 0
        count = db_session.execute(
            select(func.count()).select_from(Budget).where(Budget.name == DEMO_BUDGET)
        ).scalar_one()
        assert count == 1

    def test_a_forced_seed_never_replaces_the_active_budget(
        self, clean_db: None, db_session: Session, pinned_clock: PinnedClock
    ) -> None:
        _pin(pinned_clock)
        mine = budgets.create_budget(db_session, name="Household", activate=True, token=None)
        seed_demo(db_session, force=True)
        assert budgets.resolve_budget(db_session, "active").id == mine["id"]
        assert not _demo(db_session).is_active
