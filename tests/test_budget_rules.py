"""Budgets: the #706 fix round, scenario by scenario (DESIGN §3.8, decision
143 as amended). Each test reproduces a review finding with its numbers on a
clock pinned to a fixed day, so month and year boundaries are explicit:
the coverage rule, the carve-out rule, a filter below a line, upcoming
lines, line edits (remove after an edit, seasonal amounts kept, yearly
removal, creation defaults), income states, rounding, scheduled bills to
come (overdue, settled pending confirmation, income, a yearly line's whole
year) and January and leap-year behaviour. Synthetic data only."""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Engine, select, text

from purser import budgets as service
from purser.core import budgets as core
from purser.models import Event
from tests.conftest import PinnedClock
from tests.test_schedules import _import_row, _propose

CATEGORIES = [
    ("Expenses", "category_expense", "expenses"),
    ("Groceries", "category_expense", "expenses.groceries"),
    ("Home", "category_expense", "expenses.home"),
    ("Insurance", "category_expense", "expenses.home.insurance"),
    ("Dining", "category_expense", "expenses.dining"),
    ("Coffee", "category_expense", "expenses.dining.coffee"),
    ("Travel", "category_expense", "expenses.travel"),
    ("Utilities", "category_expense", "expenses.utilities"),
    ("Income", "category_income", "income"),
    ("Salary", "category_income", "income.salary"),
]
NOV_18 = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _pin(pinned_clock: PinnedClock, day: date) -> None:
    pinned_clock.set(datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC))


def _setup(client: TestClient) -> TestClient:
    assert client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    ).is_success
    for name, type_, path in CATEGORIES:
        resp = client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    return client


@pytest.fixture
def nov(admin_client: TestClient, pinned_clock: PinnedClock) -> TestClient:
    """The ledger day is 2026-11-18; checking and a category tree."""
    pinned_clock.set(NOV_18)
    return _setup(admin_client)


def _post(client: TestClient, category: str, amount: str, on: date) -> None:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": category,
            "amount": amount,
            "date": on.isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text


def _create(client: TestClient, lines: list[dict[str, Any]], **body: Any) -> dict[str, Any]:
    payload = {"name": "Household", "starts_on": "2026-01-01", "lines": lines, **body}
    resp = client.post("/budgets", json=payload)
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def _put(client: TestClient, budget: dict[str, Any], *lines: dict[str, Any]) -> dict[str, Any]:
    resp = client.put(f"/budgets/{budget['id']}/lines", json={"lines": list(lines)})
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _status(client: TestClient, budget: dict[str, Any], **params: str) -> dict[str, Any]:
    resp = client.get(f"/budgets/{budget['id']}/status", params=params)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _row(status: dict[str, Any], category: str, group: str = "lines") -> dict[str, Any]:
    return next(r for r in status[group] if r["category"] == category)


def _versions(client: TestClient, budget: dict[str, Any], category: str) -> list[Any]:
    detail = client.get(f"/budgets/{budget['id']}", params={"history": "true"}).json()
    line = next(x for x in detail["lines"] + detail["upcoming_lines"] if x["category"] == category)
    return [(v["effective_from"], v["period"], v["amount"]) for v in line["versions"]]


class TestRemoveAfterAnEdit:
    """Item 1: an edit and a removal in the same period used to fail on the
    version key (the INSERT of the ending row ran before the DELETE)."""

    def test_a_monthly_line(self, nov: TestClient) -> None:
        budget = _create(
            nov,
            [{"category": "expenses.groceries", "amount": "300", "effective_from": "2026-09-01"}],
        )
        _put(nov, budget, {"category": "expenses.groceries", "amount": "400"})
        assert _versions(nov, budget, "expenses.groceries")[-1] == (
            "2026-11-01",
            "monthly",
            "400.00",
        )
        removed = _put(nov, budget, {"category": "expenses.groceries", "remove": True})
        assert removed["lines"] == []
        assert _versions(nov, budget, "expenses.groceries") == [
            ("2026-09-01", "monthly", "300.00"),
            ("2026-11-01", "monthly", None),
        ]
        assert (
            _row(_status(nov, budget, period="2026-10"), "expenses.groceries")["budget"] == "300.00"
        )
        assert _status(nov, budget)["lines"] == []

    def test_a_yearly_line(self, nov: TestClient) -> None:
        budget = _create(
            nov,
            [
                {
                    "category": "expenses.travel",
                    "period": "yearly",
                    "amount": "1200",
                    "effective_from": "2025-01-01",
                }
            ],
            starts_on="2025-01-01",
        )
        _put(nov, budget, {"category": "expenses.travel", "amount": "1500"})
        _put(nov, budget, {"category": "expenses.travel", "remove": True})
        assert _versions(nov, budget, "expenses.travel") == [
            ("2025-01-01", "yearly", "1200.00"),
            ("2026-01-01", "yearly", None),
        ]
        assert _row(_status(nov, budget, period="2025"), "expenses.travel")["budget"] == "1200.00"
        assert _status(nov, budget, period="2026")["lines"] == []


class TestCoverage:
    """Item 2: a line's actual counts only on days it has a target."""

    @pytest.fixture
    def groceries(self, nov: TestClient) -> dict[str, Any]:
        for month in range(1, 12):
            _post(nov, "expenses.groceries", "-500.00", date(2026, month, 5))
        return _create(
            nov,
            [{"category": "expenses.groceries", "amount": "500", "effective_from": "2026-11-01"}],
        )

    def test_the_year_view(self, nov: TestClient, groceries: dict[str, Any]) -> None:
        year = _status(nov, groceries, period="2026")
        row = _row(year, "expenses.groceries")
        assert (row["budget"], row["actual"]) == ("1000.00", "500.00")  # was 5500.00 of 1000.00
        assert (row["covered_from"], row["covered_to"]) == ("2026-11-01", "2026-12-31")
        assert year["unbudgeted"]["total"] == "5000.00"
        assert year["unbudgeted"]["categories"] == [
            {"category": "expenses.groceries", "actual": "5000.00"}
        ]
        assert year["totals"]["expense"]["actual_with_unbudgeted"] == "5500.00"

    def test_the_month_views_year_to_date(self, nov: TestClient, groceries: dict[str, Any]) -> None:
        row = _row(_status(nov, groceries), "expenses.groceries")
        assert row["covered_from"] is None  # the month is covered
        assert row["ytd"] == {
            "budget": "500.00",
            "actual": "500.00",
            "variance": "0.00",
            "covered_from": "2026-11-01",
            "covered_to": "2026-11-30",
        }

    def test_a_range_and_the_history(self, nov: TestClient, groceries: dict[str, Any]) -> None:
        ranged = _status(nov, groceries, start="2026-10-01", end="2026-11-18")
        row = _row(ranged, "expenses.groceries")
        assert (row["budget"], row["actual"]) == ("300.00", "500.00")  # 18/30 of November
        assert ranged["unbudgeted"]["total"] == "500.00"  # October's
        history = nov.get(f"/budgets/{groceries['id']}/history", params={"months": 3}).json()
        series = next(x for x in history["lines"] if x["category"] == "expenses.groceries")[
            "series"
        ]
        assert [(p["month"], p["actual"], p["covered"]) for p in series] == [
            ("2026-09", "0.00", False),
            ("2026-10", "0.00", False),
            ("2026-11", "500.00", True),
        ]
        assert [m["expense"]["actual"] for m in history["months"]] == ["0.00", "0.00", "500.00"]


class TestCarveOut:
    """Item 3: a yearly insurance line inside a monthly home line."""

    @pytest.fixture
    def home(self, nov: TestClient) -> dict[str, Any]:
        _post(nov, "expenses.home", "-1000.00", date(2026, 11, 3))
        _post(nov, "expenses.home.insurance", "-1200.00", date(2026, 11, 10))
        return _create(
            nov,
            [
                {"category": "expenses.home", "amount": "2000", "effective_from": "2026-01-01"},
                {"category": "expenses.home.insurance", "period": "yearly", "amount": "1200"},
            ],
        )

    def test_the_month_view(self, nov: TestClient, home: dict[str, Any]) -> None:
        status = _status(nov, home)
        row = _row(status, "expenses.home")
        assert (row["budget"], row["actual"], row["state"]) == ("2000.00", "1000.00", "on_track")
        assert row["carved_out"] == ["expenses.home.insurance"] and row["everything_else"] is None
        insurance = _row(status, "expenses.home.insurance", "yearly_lines")
        assert insurance["carved_from"] == "expenses.home" and insurance["parent"] is None
        assert insurance["top_most"] is True and insurance["actual"] == "1200.00"
        assert status["totals"]["expense"]["actual"] == "1000.00"
        assert status["yearly_totals"]["expense"]["actual"] == "1200.00"
        assert status["warnings"] == [] and status["unbudgeted"]["total"] == "0.00"

    def test_the_year_view_and_history(self, nov: TestClient, home: dict[str, Any]) -> None:
        year = _status(nov, home, period="2026")
        assert _row(year, "expenses.home")["actual"] == "1000.00"
        assert _row(year, "expenses.home.insurance")["actual"] == "1200.00"
        assert year["totals"]["expense"]["budget"] == "25200.00"
        assert year["totals"]["expense"]["actual"] == "2200.00"
        history = nov.get(f"/budgets/{home['id']}/history", params={"months": 1}).json()
        (month,) = history["months"]
        # 2000.00 plus November's 30/365 of 1200.00, each counted once.
        assert month["expense"] == {"budget": "2098.63", "actual": "2200.00"}

    def test_listing_counts_both_and_over_allocation_ignores_another_period(
        self, nov: TestClient, home: dict[str, Any]
    ) -> None:
        (listed,) = nov.get("/budgets").json()
        assert listed["monthly_equivalent"]["expense"] == "2100.00"  # 2000 + 1200 / 12
        saved = _put(nov, home, {"category": "expenses.home.insurance", "amount": "30000"})
        assert saved["warnings"] == []
        assert _status(nov, home)["warnings"] == []


def test_a_filter_below_a_line_reports_the_covering_line(nov: TestClient) -> None:
    """Item 4: a line on dining, filtered to coffee."""
    _post(nov, "expenses.dining.coffee", "-40.00", date(2026, 11, 4))
    budget = _create(
        nov, [{"category": "expenses.dining", "amount": "300", "effective_from": "2026-01-01"}]
    )
    status = _status(nov, budget, category="expenses.dining.coffee")
    assert status["lines"] == []
    assert status["unbudgeted"]["total"] == "0.00"  # covered, never unbudgeted
    covering = status["covering_line"]
    assert covering["category"] == "expenses.dining"
    assert (covering["budget"], covering["actual"], covering["line_actual"]) == (
        "300.00",
        "40.00",
        "40.00",
    )
    assert _status(nov, budget)["covering_line"] is None


def test_a_line_that_starts_next_year_is_upcoming(nov: TestClient) -> None:
    """Item 5: groceries now and travel from 2027-01-01."""
    budget = _create(
        nov,
        [
            {"category": "expenses.groceries", "amount": "600", "effective_from": "2026-01-01"},
            {"category": "expenses.travel", "amount": "1500", "effective_from": "2027-01-01"},
        ],
    )
    (listed,) = nov.get("/budgets").json()
    assert listed["line_count"] == 1 and listed["monthly_equivalent"]["expense"] == "600.00"
    detail = nov.get(f"/budgets/{budget['id']}").json()
    assert [x["category"] for x in detail["lines"]] == ["expenses.groceries"]
    (upcoming,) = detail["upcoming_lines"]
    assert (upcoming["category"], upcoming["effective_from"]) == ("expenses.travel", "2027-01-01")
    # An undated edit changes it where it starts, not from this month.
    _put(nov, budget, {"category": "expenses.travel", "amount": "1800"})
    assert _versions(nov, budget, "expenses.travel") == [("2027-01-01", "monthly", "1800.00")]
    assert [x["category"] for x in nov.get(f"/budgets/{budget['id']}").json()["lines"]] == [
        "expenses.groceries"
    ]


def test_an_amount_only_edit_keeps_the_seasonal_amounts(nov: TestClient) -> None:
    """Item 9: December 900, then an amount-only edit to 120."""
    seasonal: list[str | None] = [None] * 11 + ["900"]
    budget = _create(
        nov,
        [
            {
                "category": "expenses.groceries",
                "amount": "100",
                "month_amounts": seasonal,
                "effective_from": "2026-01-01",
            }
        ],
    )
    saved = _put(nov, budget, {"category": "expenses.groceries", "amount": "120"})
    (line,) = saved["lines"]
    assert line["amount"] == "120.00" and line["month_amounts"][11] == "900.00"
    assert _row(_status(nov, budget, period="2026-12"), "expenses.groceries")["budget"] == "900.00"
    cleared = _put(
        nov, budget, {"category": "expenses.groceries", "amount": "120", "month_amounts": None}
    )
    assert cleared["lines"][0]["month_amounts"] is None


def test_removing_a_yearly_line_ends_this_years_target_unless_dated(nov: TestClient) -> None:
    """Item 10: undated, a yearly line ends from January 1 of this year;
    dated next January 1, this year's target stays."""
    lines = [
        {
            "category": "expenses.travel",
            "period": "yearly",
            "amount": "1200",
            "effective_from": "2025-01-01",
        },
        {
            "category": "expenses.utilities",
            "period": "yearly",
            "amount": "600",
            "effective_from": "2025-01-01",
        },
    ]
    budget = _create(nov, lines, starts_on="2025-01-01")
    _put(
        nov,
        budget,
        {"category": "expenses.travel", "remove": True},
        {"category": "expenses.utilities", "remove": True, "effective_from": "2027-01-01"},
    )
    year = _status(nov, budget, period="2026")
    assert [r["category"] for r in year["lines"]] == ["expenses.utilities"]
    assert _status(nov, budget, period="2027")["lines"] == []


def test_lines_given_at_creation_start_with_the_budget(nov: TestClient) -> None:
    """Item 17: a back-dated new budget has its first months; a later edit
    still takes effect this month."""
    budget = _create(
        nov,
        [
            {"category": "expenses.groceries", "amount": "400"},
            {"category": "expenses.travel", "period": "yearly", "amount": "2400"},
        ],
        starts_on="2026-09-01",
    )
    assert _versions(nov, budget, "expenses.groceries") == [("2026-09-01", "monthly", "400.00")]
    assert _versions(nov, budget, "expenses.travel") == [("2026-01-01", "yearly", "2400.00")]
    _put(nov, budget, {"category": "expenses.groceries", "amount": "450"})
    assert _versions(nov, budget, "expenses.groceries")[-1] == ("2026-11-01", "monthly", "450.00")


def test_income_above_plan_is_not_over(nov: TestClient) -> None:
    """Item 11: more received than planned is above_plan, never an overage."""
    _post(nov, "income.salary", "2500.00", date(2026, 11, 1))
    _post(nov, "expenses.groceries", "-700.00", date(2026, 11, 2))
    budget = _create(
        nov,
        [
            {"category": "income.salary", "amount": "2400", "effective_from": "2026-01-01"},
            {"category": "expenses.groceries", "amount": "500", "effective_from": "2026-01-01"},
        ],
    )
    status = _status(nov, budget)
    assert _row(status, "income.salary")["state"] == "above_plan"
    assert _row(status, "expenses.groceries")["state"] == "over"
    assert status["counts"] == {"lines": 2, "over": 1, "projected_over": 0, "above_plan": 1}


class TestRounding:
    """Item 15: totals are the sums of the rounded rows shown."""

    def test_three_yearly_lines_over_one_day(self, nov: TestClient) -> None:
        budget = _create(
            nov,
            [
                {"category": c, "period": "yearly", "amount": "100"}
                for c in ("expenses.dining", "expenses.groceries", "expenses.travel")
            ],
        )
        ranged = _status(nov, budget, start="2026-11-18", end="2026-11-18")
        assert [r["budget"] for r in ranged["lines"]] == ["0.27", "0.27", "0.27"]
        assert ranged["totals"]["expense"]["budget"] == "0.81"  # was 0.82

    def test_per_day_only_in_the_month_view_and_amounts_to_cents(self, nov: TestClient) -> None:
        budget = _create(
            nov,
            [
                {
                    "category": "expenses.groceries",
                    "amount": "123.4567",
                    "effective_from": "2026-01-01",
                }
            ],
        )
        assert nov.get(f"/budgets/{budget['id']}").json()["lines"][0]["amount"] == "123.46"
        assert _row(_status(nov, budget), "expenses.groceries")["per_day"] is not None
        year = _status(nov, budget, period="2026")
        assert _row(year, "expenses.groceries")["per_day"] is None
        assert year["totals"]["expense"]["per_day"] is None

    @given(
        st.lists(
            st.tuples(
                st.decimals(min_value=Decimal("0"), max_value=Decimal("9999"), places=4),
                st.decimals(min_value=Decimal("-99"), max_value=Decimal("9999"), places=4),
                st.booleans(),
            ),
            min_size=1,
            max_size=8,
        )
    )
    def test_totals_and_remainders_add_up_as_shown(
        self, figures: list[tuple[Decimal, Decimal, bool]]
    ) -> None:
        """Any rows: a total is the sum of the rounded rows, and a parent's
        everything_else is its rounded figure less its children's."""

        def judged(path: str, budget: Decimal, actual: Decimal, paced: bool) -> Any:
            account = SimpleNamespace(id=None, type="category_expense", path=path)
            line = service._Line(account=account)  # type: ignore[arg-type]
            j = service._Judged(
                line=line,
                period=core.MONTHLY,
                window=(date(2026, 11, 1), date(2026, 11, 30)),
                placement=core.Placement(path, None, None, None),
                budget=core.cents(budget),
                actual=core.cents(actual),
                covered=frozenset({date(2026, 11, 1)}),
            )
            if paced:
                j.scheduled_remaining = core.cents(actual / 3)
            return j

        rows = [judged(f"expenses.c{i}", b, a, p) for i, (b, a, p) in enumerate(figures)]
        built = [
            {**service._line_row(j, [], [], top_most=True, parent=None), "path": j.line.path}
            for j in rows
        ]
        totals = service._totals(built, paced=True, days=13, per_day=True, unbudgeted=None)
        expense = totals["expense"]
        assert expense["budget"] == sum((r["budget"] for r in built), Decimal(0))
        assert expense["actual"] == sum((r["actual"] for r in built), Decimal(0))
        assert expense["left"] == sum((r["left"] for r in built), Decimal(0))
        assert all(v == core.cents(v) for r in built for v in (r["budget"], r["actual"], r["left"]))
        parent = judged("expenses", Decimal("1000.005"), Decimal("10.005"), False)
        rest = service._line_row(parent, rows, [], top_most=True, parent=None)["everything_else"]
        assert rest["budget"] == parent.budget - sum((j.budget for j in rows), Decimal(0))
        assert rest["actual"] == parent.actual - sum((j.actual for j in rows), Decimal(0))


class TestScheduledRemaining:
    """Section D: the bills still to come, as the forecast counts them."""

    def _schedule(self, client: TestClient, category: str, amount: str, rrule: str) -> None:
        resp = client.post(
            "/schedules",
            json={
                "name": f"Synthetic {category}",
                "account": "assets.checking",
                "rrule": rrule,
                "amount_type": "fixed",
                "amount": amount,
                "category": category,
            },
        )
        assert resp.status_code == 201, resp.text
        assert client.post("/schedules/materialize").is_success

    def test_overdue_settled_income_and_a_yearly_lines_year(
        self, admin_client: TestClient, pinned_clock: PinnedClock, migrated_engine: Engine
    ) -> None:
        _pin(pinned_clock, date(2026, 11, 8))
        client = _setup(admin_client)
        self._schedule(client, "expenses.utilities", "-80.00", "FREQ=MONTHLY;BYMONTHDAY=10")
        self._schedule(client, "income.salary", "2500.00", "FREQ=MONTHLY;BYMONTHDAY=25")
        self._schedule(client, "expenses.travel", "-50.00", "FREQ=MONTHLY;BYMONTHDAY=20")
        budget = _create(
            client,
            [
                {"category": "expenses.utilities", "amount": "100"},
                {"category": "income.salary", "amount": "2500"},
                {"category": "expenses.travel", "period": "yearly", "amount": "1000"},
            ],
        )
        pinned_clock.set(NOV_18)
        status = _status(client, budget)
        # The November 10 instance is overdue: still to come, as the forecast lands it today.
        assert _row(status, "expenses.utilities")["scheduled_remaining"] == "80.00"
        assert _row(status, "expenses.utilities")["state"] == "on_track"
        assert _row(status, "income.salary")["scheduled_remaining"] == "2500.00"
        # A yearly line pacing on the year: November 20 and December 20.
        travel = _row(status, "expenses.travel", "yearly_lines")
        assert travel["scheduled_remaining"] == "100.00"
        assert travel["days_remaining"] == 44

        # Paid at the bank and proposed as its match: settled pending
        # confirmation, so nothing is still to come.
        with migrated_engine.begin() as conn:
            expected_id = conn.execute(
                text(
                    "SELECT t.id FROM transactions t JOIN schedules s ON s.id = t.schedule_id "
                    "WHERE t.status = 'expected' AND s.category_path = 'expenses.utilities' "
                    "AND t.date = '2026-11-10'"
                )
            ).scalar_one()
        posted_id = _import_row(
            migrated_engine,
            account_path="assets.checking",
            amount="-80.00",
            on=date(2026, 11, 11),
            payee="Synthetic Power Co",
            description="SYNTHETIC POWER CO",
        )
        _propose(migrated_engine, str(expected_id), posted_id)
        settled = _row(_status(client, budget), "expenses.utilities")
        assert settled["scheduled_remaining"] == "0.00"


class TestCalendarEdges:
    """Section D: January and a leap year with the clock set explicitly."""

    def test_january_starts_a_fresh_year_to_date(
        self, admin_client: TestClient, pinned_clock: PinnedClock
    ) -> None:
        _pin(pinned_clock, date(2026, 12, 10))
        client = _setup(admin_client)
        _post(client, "expenses.groceries", "-300.00", date(2026, 12, 9))
        budget = _create(
            client,
            [
                {"category": "expenses.groceries", "amount": "400", "effective_from": "2026-12-01"},
                {"category": "expenses.travel", "period": "yearly", "amount": "1200"},
            ],
            starts_on="2026-12-01",
        )
        _pin(pinned_clock, date(2027, 1, 3))
        _post(client, "expenses.groceries", "-50.00", date(2027, 1, 2))
        status = _status(client, budget)
        assert status["period"] == "2027-01"
        groceries = _row(status, "expenses.groceries")
        assert groceries["ytd"]["budget"] == "400.00" and groceries["ytd"]["actual"] == "50.00"
        assert groceries["days_remaining"] == 29
        travel = _row(status, "expenses.travel", "yearly_lines")
        assert travel["budget"] == "1200.00" and travel["actual"] == "0.00"
        assert travel["expected_to_date"] == "9.86"  # 1200 x 3 / 365
        december = _row(_status(client, budget, period="2026-12"), "expenses.groceries")
        assert december["actual"] == "300.00" and december["scheduled_remaining"] is None

    def test_a_leap_year(self, admin_client: TestClient, pinned_clock: PinnedClock) -> None:
        _pin(pinned_clock, date(2028, 2, 29))
        client = _setup(admin_client)
        budget = _create(
            client,
            [
                {"category": "expenses.travel", "period": "yearly", "amount": "3660"},
                {"category": "expenses.groceries", "amount": "290"},
            ],
            starts_on="2028-01-01",
        )
        status = _status(client, budget)
        travel = _row(status, "expenses.travel", "yearly_lines")
        assert travel["expected_to_date"] == "600.00"  # 60 of 366 days
        groceries = _row(status, "expenses.groceries")
        assert groceries["days_remaining"] == 1 and groceries["per_day"] == "290.00"
        leap_day = _status(client, budget, start="2028-02-29", end="2028-02-29")
        assert _row(leap_day, "expenses.travel")["budget"] == "10.00"
        assert _row(leap_day, "expenses.groceries")["budget"] == "10.00"


def test_the_events_use_the_carve_out_and_coverage_rules(
    nov: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daily check judges through the same rules: a monthly home line is
    not over because of the yearly insurance carved out of it, and spending
    before a line began does not push it over."""
    monkeypatch.setattr(service, "LATE_POSTING_DAYS", 0)
    _post(nov, "expenses.home", "-1000.00", date(2026, 11, 3))
    _post(nov, "expenses.home.insurance", "-1200.00", date(2026, 11, 10))
    budget = _create(
        nov,
        [
            {"category": "expenses.home", "amount": "2000", "effective_from": "2026-01-01"},
            {"category": "expenses.home.insurance", "period": "yearly", "amount": "1000"},
        ],
        activate=True,
    )
    assert budget["is_active"] is True
    assert service.emit_thresholds(db_session) == 1
    db_session.commit()
    rows = [
        e.payload
        for e in db_session.execute(select(Event).where(Event.type == service.THRESHOLD_EVENT))
        .scalars()
        .all()
    ]
    assert [(p["category"], p["period"], p["level"]) for p in rows] == [
        ("expenses.home.insurance", "2026", "over")
    ]


def test_suggestions_skip_a_partial_first_month(nov: TestClient) -> None:
    """Item 8: history starting on August 20 makes August partial."""
    _post(nov, "expenses.groceries", "-50.00", date(2026, 8, 20))
    for month in (9, 10):
        _post(nov, "expenses.groceries", "-300.00", date(2026, month, 4))
    body = nov.get("/budgets/suggest", params={"lookback_months": 6}).json()
    assert body["months"] == 2 and body["start"] == "2026-09-01" and body["note"] is None
    row = next(r for r in body["rows"] if r["category"] == "expenses.groceries")
    assert row["suggested"] == {"period": "monthly", "amount": "300.00", "basis": "median_month"}
    assert row["trailing_months"] == 2


def test_no_complete_month_is_said_plainly(nov: TestClient) -> None:
    _post(nov, "expenses.groceries", "-50.00", date(2026, 11, 2))
    body = nov.get("/budgets/suggest").json()
    assert body["months"] == 0 and body["rows"] == []
    assert body["note"].startswith("no complete month of history yet")
