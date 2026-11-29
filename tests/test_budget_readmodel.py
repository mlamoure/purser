"""readmodel.v1_budget_month (issue #706, decision 145) agrees with the budget
maths in ``purser.core.budgets``: generated budgets with version changes,
ended lines, seasonal amounts and a leap year, plus worked examples and the
join with v1_spending_by_category_month. Synthetic data only."""

import uuid
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import text
from sqlalchemy.orm import Session

from purser.core import budgets as core
from tests.conftest import today

CATEGORIES = {
    "expenses.view_a": "category_expense",
    "expenses.view_b": "category_expense",
    "income.view_c": "category_income",
}
FOUR = Decimal("0.0001")


def _categories(session: Session) -> dict[str, uuid.UUID]:
    out = {}
    for path, type_ in CATEGORIES.items():
        out[path] = session.execute(
            text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES (:n, :t, true, CAST(:p AS ltree)) RETURNING id"
            ),
            {"n": path.rsplit(".", 1)[1], "t": type_, "p": path},
        ).scalar_one()
    return out


def _budget(
    session: Session,
    starts_on: date,
    lines: dict[uuid.UUID, list[core.Version]],
    *,
    active: bool = False,
    name: str | None = None,
) -> uuid.UUID:
    budget_id: uuid.UUID = session.execute(
        text("INSERT INTO budgets (name, starts_on, is_active) VALUES (:n, :s, :a) RETURNING id"),
        {"n": name or f"Plan {uuid.uuid4().hex[:8]}", "s": starts_on, "a": active},
    ).scalar_one()
    for account_id, versions in lines.items():
        for v in versions:
            session.execute(
                text(
                    "INSERT INTO budget_lines (budget_id, account_id, effective_from, period,"
                    " amount, month_amounts)"
                    " VALUES (:b, :c, :d, :p, :x, CAST(:m AS NUMERIC(20,4)[]))"
                ),
                {
                    "b": budget_id,
                    "c": account_id,
                    "d": v.effective_from,
                    "p": v.period,
                    "x": v.amount,
                    "m": list(v.month_amounts) if v.month_amounts is not None else None,
                },
            )
    return budget_id


def _view(session: Session, budget_id: uuid.UUID) -> dict[tuple[str, str], tuple[str, Decimal]]:
    rows = session.execute(
        text(
            "SELECT category_path, month, period, amount FROM readmodel.v1_budget_month"
            " WHERE budget_id = :b"
        ),
        {"b": budget_id},
    ).all()
    out = {(r.category_path, r.month): (r.period, Decimal(r.amount)) for r in rows}
    assert len(out) == len(rows), "one row per budget, category and month"
    return out


def _expected(
    session: Session,
    starts_on: date,
    lines: dict[str, list[core.Version]],
) -> dict[tuple[str, str], tuple[str, Decimal]]:
    """What the Python maths says for every month the view covers."""
    ledger_day: date = session.execute(text("SELECT readmodel.ledger_today()")).scalar_one()
    last_year = max(ledger_day.year + 1, starts_on.year)
    out: dict[tuple[str, str], tuple[str, Decimal]] = {}
    for path, unordered in lines.items():
        versions = core.ordered(unordered)
        for month in core.months_touched(date(starts_on.year, 1, 1), date(last_year, 12, 31)):
            monthly = core.monthly_amount_for(versions, month, starts_on)
            yearly = core.yearly_amount_for(versions, month.year, starts_on)
            if monthly is None and yearly is None:
                continue
            amount = core.budget_for_range(versions, month, core.month_end(month), starts_on)
            out[(path, f"{month.year:04d}-{month.month:02d}")] = (
                core.MONTHLY if monthly is not None else core.YEARLY,
                amount.quantize(FOUR, rounding=ROUND_HALF_EVEN),
            )
    return out


_amounts = st.integers(min_value=0, max_value=10**8).map(lambda n: Decimal(n) / Decimal(10**4))


@st.composite
def _versions(draw: st.DrawFn, start_year: int) -> list[core.Version]:
    count = draw(st.integers(min_value=1, max_value=4))
    out: dict[date, core.Version] = {}
    for _ in range(count):
        year = draw(st.integers(min_value=start_year - 1, max_value=start_year + 2))
        period = draw(st.sampled_from(core.PERIODS))
        month = 1 if period == core.YEARLY else draw(st.integers(min_value=1, max_value=12))
        amount = draw(st.none() | _amounts)
        seasonal = None
        if period == core.MONTHLY and amount is not None and draw(st.booleans()):
            seasonal = tuple(draw(st.lists(st.none() | _amounts, min_size=12, max_size=12)))
        on = date(year, month, 1)
        out[on] = core.Version(on, period, amount, seasonal)
    return list(out.values())


@st.composite
def _budgets(draw: st.DrawFn) -> tuple[date, dict[str, list[core.Version]]]:
    # 2024 is a leap year; 2023 and 2025 bracket it.
    start = date(draw(st.sampled_from([2023, 2024, 2025])), draw(st.integers(1, 12)), 1)
    paths = draw(st.lists(st.sampled_from(sorted(CATEGORIES)), min_size=1, max_size=3, unique=True))
    return start, {p: draw(_versions(start.year)) for p in paths}


@settings(
    max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(case=_budgets())
def test_the_view_agrees_with_the_python_maths(
    clean_db: None, db_session: Session, case: tuple[date, dict[str, list[core.Version]]]
) -> None:
    db_session.execute(text("DELETE FROM budgets"))
    db_session.execute(text("DELETE FROM accounts WHERE path <@ 'expenses' OR path <@ 'income'"))
    ids = _categories(db_session)
    starts_on, lines = case
    budget_id = _budget(db_session, starts_on, {ids[p]: v for p, v in lines.items()})
    db_session.commit()
    assert _view(db_session, budget_id) == _expected(db_session, starts_on, lines)


class TestWorkedExamples:
    def test_leap_year_seasonal_versions_and_an_ended_line(
        self, clean_db: None, db_session: Session
    ) -> None:
        ids = _categories(db_session)
        seasonal = tuple([None] * 11 + [Decimal("500.00")])  # December
        lines = {
            # Monthly 300 from the start, seasonal December, 350 from 2024-07.
            "expenses.view_a": [
                core.Version(date(2024, 3, 1), core.MONTHLY, Decimal("300.00"), seasonal),
                core.Version(date(2024, 7, 1), core.MONTHLY, Decimal("350.00")),
            ],
            # Yearly 3660 in leap 2024, ended from 2025-01.
            "expenses.view_b": [
                core.Version(date(2024, 1, 1), core.YEARLY, Decimal("3660.00")),
                core.Version(date(2025, 1, 1), core.MONTHLY, None),
            ],
            "income.view_c": [core.Version(date(2024, 3, 1), core.MONTHLY, Decimal("5000.00"))],
        }
        budget_id = _budget(
            db_session,
            date(2024, 3, 1),
            {ids[p]: v for p, v in lines.items()},
            active=True,
            name="Worked example",
        )
        db_session.commit()
        view = _view(db_session, budget_id)
        assert view == _expected(db_session, date(2024, 3, 1), lines)
        # No monthly budget before the start; the yearly line covers the
        # whole start year, prorated by days in a leap year.
        assert ("expenses.view_a", "2024-02") not in view
        assert view[("expenses.view_b", "2024-01")] == ("yearly", Decimal("310.0000"))
        assert view[("expenses.view_b", "2024-02")] == ("yearly", Decimal("290.0000"))
        assert sum(
            amount for (path, month), (_, amount) in view.items() if path == "expenses.view_b"
        ) == Decimal("3660.0000")
        assert ("expenses.view_b", "2025-01") not in view  # ended
        assert view[("expenses.view_a", "2024-06")] == ("monthly", Decimal("300.0000"))
        assert view[("expenses.view_a", "2024-12")] == ("monthly", Decimal("350.0000"))
        assert view[("expenses.view_a", "2025-12")] == ("monthly", Decimal("350.0000"))
        row = db_session.execute(
            text(
                "SELECT budget_name, is_active, kind FROM readmodel.v1_budget_month"
                " WHERE budget_id = :b AND category_path = 'income.view_c' LIMIT 1"
            ),
            {"b": budget_id},
        ).one()
        assert (row.budget_name, row.is_active, row.kind) == ("Worked example", True, "income")
        # Through December of the year after the ledger day.
        last = db_session.execute(
            text("SELECT max(month) FROM readmodel.v1_budget_month WHERE budget_id = :b"),
            {"b": budget_id},
        ).scalar_one()
        assert last == f"{today().year + 1:04d}-12"

    def test_a_yearly_day_share_rounds_half_to_even(
        self, clean_db: None, db_session: Session
    ) -> None:
        ids = _categories(db_session)
        # Ties exist only in a leap year: 0.0183 x 31 / 366 = 0.00155 and
        # 0.0183 x 29 / 366 = 0.00145 round to the even 0.0016 and 0.0014,
        # as Decimal's ROUND_HALF_EVEN does; 0.0073 x 31 / 365 = 0.00062.
        lines = {
            "expenses.view_a": [core.Version(date(2024, 1, 1), core.YEARLY, Decimal("0.0183"))],
            "expenses.view_b": [core.Version(date(2025, 1, 1), core.YEARLY, Decimal("0.0073"))],
        }
        budget_id = _budget(db_session, date(2024, 1, 1), {ids[p]: v for p, v in lines.items()})
        db_session.commit()
        view = _view(db_session, budget_id)
        assert view == _expected(db_session, date(2024, 1, 1), lines)
        assert view[("expenses.view_a", "2024-01")][1] == Decimal("0.0016")
        assert view[("expenses.view_a", "2024-02")][1] == Decimal("0.0014")
        assert view[("expenses.view_b", "2025-01")][1] == Decimal("0.0006")

    def test_it_joins_spending_by_category_month(
        self, admin_client: Any, db_session: Session
    ) -> None:
        assert admin_client.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        ).is_success
        for name, path in [("Dining", "expenses.dining"), ("Coffee", "expenses.dining.coffee")]:
            resp = admin_client.post(
                "/categories", json={"name": name, "type": "category_expense", "path": path}
            )
            assert resp.status_code == 201, resp.text
        for category, amount in [
            ("expenses.dining", "-60.00"),
            ("expenses.dining.coffee", "-15.00"),
        ]:
            assert admin_client.post(
                "/transactions",
                json={
                    "account": "assets.checking",
                    "category": category,
                    "amount": amount,
                    "date": today().isoformat(),
                    "status": "posted",
                },
            ).is_success
        first = core.month_start(today())
        resp = admin_client.post(
            "/budgets",
            json={
                "name": "Household",
                "starts_on": first.isoformat(),
                "activate": True,
                "lines": [{"category": "expenses.dining", "amount": "200.00"}],
            },
        )
        assert resp.status_code == 201, resp.text
        month = f"{first.year:04d}-{first.month:02d}"
        row = db_session.execute(
            text(
                """
                SELECT b.month, b.category_path, b.amount AS budget,
                       COALESCE(SUM(s.total), 0) AS actual
                FROM readmodel.v1_budget_month b
                LEFT JOIN readmodel.v1_spending_by_category_month s
                  ON s.month = b.month
                 AND CAST(s.category_path AS ltree) <@ CAST(b.category_path AS ltree)
                WHERE b.is_active AND b.kind = 'expense' AND b.month = :m
                GROUP BY b.month, b.category_path, b.amount
                """
            ),
            {"m": month},
        ).one()
        assert (row.category_path, Decimal(row.budget), Decimal(row.actual)) == (
            "expenses.dining",
            Decimal("200.0000"),
            Decimal("75.0000"),
        )
