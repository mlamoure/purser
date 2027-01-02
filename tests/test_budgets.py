"""Budgets service and REST (issue #706): lines, versions, status, history,
suggestions, activation, scopes, audit and the category "in use" check.
Synthetic data only, dates from the pinned clock."""

import threading
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from purser import budgets as service
from purser import crypto
from purser import ledger as ledger_service
from purser import schedules as schedules_service
from purser.core import budgets as core
from purser.db import get_sessionmaker
from purser.models import AuditLog, Budget
from tests.conftest import today

CATEGORIES = [
    ("Expenses", "category_expense", "expenses"),
    ("Dining", "category_expense", "expenses.dining"),
    ("Coffee", "category_expense", "expenses.dining.coffee"),
    ("Groceries", "category_expense", "expenses.groceries"),
    ("Travel", "category_expense", "expenses.travel"),
    ("Utilities", "category_expense", "expenses.utilities"),
    ("Income", "category_income", "income"),
    ("Salary", "category_income", "income.salary"),
]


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


@pytest.fixture
def world(admin_client: TestClient) -> TestClient:
    """Checking, a small category tree, and spending this month and the two
    months before it."""
    for name, type_, path in [("Checking", "checking", "assets.checking")]:
        assert admin_client.post(
            "/accounts", json={"name": name, "type": type_, "path": path}
        ).is_success
    for name, type_, path in CATEGORIES:
        resp = admin_client.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    first = core.month_start(today())
    for back in (2, 1):
        month = core.add_months(first, -back)
        _post(admin_client, "expenses.dining", "-200.00", month)
        _post(admin_client, "expenses.dining.coffee", "-40.00", month + timedelta(days=3))
        _post(admin_client, "expenses.groceries", "-300.00", month + timedelta(days=5))
        _post(admin_client, "income.salary", "2500.00", month + timedelta(days=1))
    _post(admin_client, "expenses.dining", "-120.00", first)
    _post(admin_client, "expenses.dining.coffee", "-30.00", today())
    _post(admin_client, "expenses.groceries", "-90.00", first)
    _post(admin_client, "expenses.travel", "-400.00", today())
    _post(admin_client, "income.salary", "2500.00", first)
    # A refund reduces its category.
    _post(admin_client, "expenses.dining", "15.00", today())
    return admin_client


def _create(client: TestClient, **body: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": "Household", **body}
    resp = client.post("/budgets", json=payload)
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def _start() -> date:
    """A budget start two months back, so earlier months have history."""
    return core.add_months(core.month_start(today()), -2)


def _status(client: TestClient, ref: str, **params: str) -> dict[str, Any]:
    resp = client.get(f"/budgets/{ref}/status", params=params)
    assert resp.status_code == 200, resp.text
    return dict(resp.json())


def _line(status: dict[str, Any], category: str, key: str = "lines") -> dict[str, Any]:
    return next(row for row in status[key] if row["category"] == category)


def _audit(budget_id: str) -> list[str]:
    with get_sessionmaker()() as session:
        return [
            row.action
            for row in session.execute(
                select(AuditLog)
                .where(
                    AuditLog.entity_type == "budget",
                    AuditLog.entity_id == uuid.UUID(budget_id),
                    AuditLog.kind == "change",
                )
                .order_by(AuditLog.at)
            ).scalars()
        ]


def _audit_steps(budget_id: str) -> list[set[str]]:
    """The budget's audit actions grouped by write: rows one transaction
    writes share its ``at`` (``now()``), so their order inside a group is
    not defined, while the groups follow one another in time."""
    steps: list[set[str]] = []
    last_at = None
    with get_sessionmaker()() as session:
        for row in session.execute(
            select(AuditLog)
            .where(
                AuditLog.entity_type == "budget",
                AuditLog.entity_id == uuid.UUID(budget_id),
                AuditLog.kind == "change",
            )
            .order_by(AuditLog.at)
        ).scalars():
            if not steps or row.at != last_at:
                steps.append(set())
            steps[-1].add(row.action)
            last_at = row.at
    return steps


def _label(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


class TestCrud:
    def test_create_list_get_and_activate(self, world: TestClient) -> None:
        assert world.get("/budgets/active").status_code == 404
        created = _create(
            world,
            starts_on=_start().isoformat(),
            notes="Our plan",
            lines=[
                {
                    "category": "expenses.dining",
                    "amount": "300.00",
                    "effective_from": _start().isoformat(),
                },
                {"category": "expenses.travel", "period": "yearly", "amount": "2400.00"},
                {
                    "category": "income.salary",
                    "amount": "2500.00",
                    "effective_from": _start().isoformat(),
                },
            ],
        )
        assert created["is_active"] is False
        assert created["line_count"] == 3
        assert created["monthly_equivalent"] == {
            "income": "2500.00",
            "expense": "500.00",
            "net": "2000.00",
        }
        travel = next(line for line in created["lines"] if line["category"] == "expenses.travel")
        # January 1 of the year the budget starts in: last year's in January
        # and February, when a start two months back falls there.
        assert travel["effective_from"] == date(_start().year, 1, 1).isoformat()
        assert travel["kind"] == "expense" and travel["period"] == "yearly"

        listed = world.get("/budgets").json()
        assert [b["name"] for b in listed] == ["Household"]
        resp = world.patch(f"/budgets/{created['id']}", json={"active": True})
        assert resp.status_code == 200, resp.text
        assert world.get("/budgets/active").json()["id"] == created["id"]
        detail = world.get(f"/budgets/{created['id']}", params={"history": "true"}).json()
        assert all(line["versions"] for line in detail["lines"])

    def test_names_are_unique_among_unarchived_budgets(self, world: TestClient) -> None:
        first = _create(world, name="Lean")
        resp = world.post("/budgets", json={"name": "  lean "})
        assert resp.status_code == 409, resp.text
        assert world.patch(f"/budgets/{first['id']}", json={"archived": True}).status_code == 200
        assert world.post("/budgets", json={"name": "Lean"}).status_code == 201
        # Restoring the archived one would clash with the new one: refused,
        # naming the name and how to get past it (#706 polish round).
        clash = world.patch(f"/budgets/{first['id']}", json={"archived": False})
        assert clash.status_code == 409
        assert "'Lean' is taken" in clash.json()["detail"]
        assert "rename this one first" in clash.json()["detail"]
        # A rename in the same call restores it under the new name.
        both = world.patch(f"/budgets/{first['id']}", json={"archived": False, "name": "Lean 2025"})
        assert both.status_code == 200, both.text
        assert both.json()["name"] == "Lean 2025" and both.json()["archived_at"] is None
        names = sorted(row["name"] for row in world.get("/budgets").json())
        assert names == ["Lean", "Lean 2025"]
        # Renaming first, then restoring, works too; a rename into a taken
        # name is refused as before.
        world.patch(f"/budgets/{first['id']}", json={"archived": True})
        assert world.patch(f"/budgets/{first['id']}", json={"name": "lean"}).status_code == 200
        assert world.patch(f"/budgets/{first['id']}", json={"archived": False}).status_code == 409
        assert world.patch(f"/budgets/{first['id']}", json={"name": "Old lean"}).status_code == 200
        assert world.patch(f"/budgets/{first['id']}", json={"archived": False}).status_code == 200

    def test_activating_replaces_the_active_budget(self, world: TestClient) -> None:
        a = _create(world, name="A", activate=True)
        b = _create(world, name="B")
        assert world.patch(f"/budgets/{b['id']}", json={"active": True}).status_code == 200
        listed = {row["name"]: row["is_active"] for row in world.get("/budgets").json()}
        assert listed == {"A": False, "B": True}
        assert _audit(a["id"])[-1] == "budget.deactivate"

    def test_archiving_the_active_budget_leaves_none_active(self, world: TestClient) -> None:
        a = _create(world, activate=True)
        resp = world.patch(f"/budgets/{a['id']}", json={"archived": True})
        assert resp.status_code == 200, resp.text
        assert resp.json()["is_active"] is False and resp.json()["archived_at"] is not None
        assert world.get("/budgets/active").status_code == 404
        assert world.get("/budgets").json() == []
        assert len(world.get("/budgets", params={"include_archived": "true"}).json()) == 1
        refused = world.patch(f"/budgets/{a['id']}", json={"active": True})
        assert refused.status_code == 422 and "archived" in refused.text

    def test_delete_is_refused_while_active(self, world: TestClient) -> None:
        a = _create(world, activate=True)
        refused = world.delete(f"/budgets/{a['id']}")
        assert refused.status_code == 422 and "active" in refused.text
        assert world.patch(f"/budgets/{a['id']}", json={"active": False}).status_code == 200
        assert world.delete(f"/budgets/{a['id']}").status_code == 204
        assert world.get(f"/budgets/{a['id']}").status_code == 404

    def test_copy_keeps_the_lines_in_effect_at_the_new_start(self, world: TestClient) -> None:
        source = _create(
            world,
            name="Base",
            starts_on=_start().isoformat(),
            lines=[
                {
                    "category": "expenses.dining",
                    "amount": "300.00",
                    "effective_from": _start().isoformat(),
                },
                {
                    "category": "expenses.groceries",
                    "amount": "250.00",
                    "effective_from": _start().isoformat(),
                },
            ],
        )
        # A copy starts when its source does (#706 polish round), so the two
        # compare on the same months.
        copy = _create(world, name="Lean", copy_from="Base")
        assert copy["copied_from_id"] == source["id"]
        assert copy["starts_on"] == _start().isoformat()
        lines = {line["category"]: line for line in copy["lines"]}
        assert lines["expenses.dining"]["amount"] == "300.00"
        assert lines["expenses.dining"]["effective_from"] == _start().isoformat()
        last = _label(core.add_months(core.month_start(today()), -1))
        assert (
            _status(world, copy["id"], period=last)["totals"]
            == _status(world, source["id"], period=last)["totals"]
        )
        # Given a start, it starts there with the lines in effect then.
        later = _create(
            world,
            name="Later",
            copy_from="Base",
            starts_on=core.month_start(today()).isoformat(),
        )
        lines = {line["category"]: line for line in later["lines"]}
        assert lines["expenses.dining"]["effective_from"] == core.month_start(today()).isoformat()
        assert world.delete(f"/budgets/{source['id']}").status_code == 204
        assert world.get(f"/budgets/{copy['id']}").json()["copied_from_id"] is None

    def test_read_routes_take_an_id_or_active_only(self, world: TestClient) -> None:
        _create(world, name="Plan")
        assert world.get("/budgets/Plan").status_code == 422
        assert world.get("/budgets/active/status").status_code == 404


class TestLines:
    def test_a_batch_is_atomic_and_names_the_bad_line(self, world: TestClient) -> None:
        budget = _create(world)
        resp = world.put(
            f"/budgets/{budget['id']}/lines",
            json={
                "lines": [
                    {"category": "expenses.dining", "amount": "300.00"},
                    {"category": "assets.checking", "amount": "10.00"},
                ]
            },
        )
        assert resp.status_code == 422, resp.text
        assert "line 2 (assets.checking)" in resp.json()["detail"]
        assert world.get(f"/budgets/{budget['id']}").json()["lines"] == []

    @pytest.mark.parametrize(
        ("line", "fragment"),
        [
            (
                {
                    "category": "expenses.dining",
                    "period": "yearly",
                    "amount": "1",
                    "effective_from": "2026-03-01",
                },
                "January 1",
            ),
            (
                {"category": "expenses.dining", "amount": "1", "effective_from": "2026-03-15"},
                "first of a month",
            ),
            (
                {
                    "category": "expenses.dining",
                    "period": "yearly",
                    "amount": "1",
                    "month_amounts": ["1"] * 12,
                },
                "monthly lines only",
            ),
            ({"category": "expenses.dining"}, "amount is required"),
            (
                {"category": "expenses.nowhere", "amount": "1"},
                "'expenses.nowhere' is not a category: list_categories",
            ),
            ({"category": "expenses.dining", "remove": True}, "no line"),
        ],
    )
    def test_invalid_lines_are_refused(
        self, world: TestClient, line: dict[str, Any], fragment: str
    ) -> None:
        budget = _create(world, starts_on="2026-01-01")
        resp = world.put(f"/budgets/{budget['id']}/lines", json={"lines": [line]})
        assert resp.status_code == 422, resp.text
        assert fragment in resp.text

    def test_a_negative_amount_is_refused_at_the_boundary(self, world: TestClient) -> None:
        budget = _create(world)
        resp = world.put(
            f"/budgets/{budget['id']}/lines",
            json={"lines": [{"category": "expenses.dining", "amount": "-5"}]},
        )
        assert resp.status_code == 422

    def test_a_system_account_is_refused(self, world: TestClient, db_session: Session) -> None:
        ledger_service.securities_account(db_session)
        db_session.commit()
        budget = _create(world)
        resp = world.put(
            f"/budgets/{budget['id']}/lines",
            json={"lines": [{"category": "equity.securities", "amount": "5"}]},
        )
        assert resp.status_code == 422 and "system account" in resp.text

    def test_a_period_change_mid_year_is_refused(self, world: TestClient) -> None:
        year = today().year
        budget = _create(world, starts_on=f"{year}-01-01")
        put = f"/budgets/{budget['id']}/lines"
        assert world.put(
            put,
            json={"lines": [{"category": "expenses.travel", "period": "yearly", "amount": "1200"}]},
        ).is_success
        resp = world.put(
            put,
            json={
                "lines": [
                    {
                        "category": "expenses.travel",
                        "period": "monthly",
                        "amount": "100",
                        "effective_from": f"{year}-07-01",
                    }
                ]
            },
        )
        assert resp.status_code == 422 and "January 1" in resp.text
        assert world.put(
            put,
            json={
                "lines": [
                    {
                        "category": "expenses.travel",
                        "period": "monthly",
                        "amount": "100",
                        "effective_from": f"{year + 1}-01-01",
                    }
                ]
            },
        ).is_success

    def test_an_edit_this_month_leaves_earlier_months_unchanged(self, world: TestClient) -> None:
        start = _start()
        budget = _create(
            world,
            starts_on=start.isoformat(),
            lines=[
                {
                    "category": "expenses.dining",
                    "amount": "300.00",
                    "effective_from": start.isoformat(),
                }
            ],
        )
        earlier = [core.add_months(start, i) for i in range(2)]
        before = {
            m: _line(_status(world, budget["id"], period=_label(m)), "expenses.dining")
            for m in earlier
        }
        resp = world.put(
            f"/budgets/{budget['id']}/lines",
            json={"lines": [{"category": "expenses.dining", "amount": "500.00"}]},
        )
        assert resp.status_code == 200, resp.text
        line = next(x for x in resp.json()["lines"] if x["category"] == "expenses.dining")
        assert line["effective_from"] == core.month_start(today()).isoformat()
        # The answer confirms what changed and from when (#706 polish round).
        assert resp.json()["changes"] == [
            {
                "category": "expenses.dining",
                "period": "monthly",
                "amount": "500.00",
                "seasonal": False,
                "effective_from": core.month_start(today()).isoformat(),
                "action": "changed",
            }
        ]
        for month in earlier:
            after = _line(_status(world, budget["id"], period=_label(month)), "expenses.dining")
            assert after["budget"] == before[month]["budget"] == "300.00"
            assert after["ytd"] == before[month]["ytd"]
        now = _line(_status(world, budget["id"]), "expenses.dining")
        assert now["budget"] == "500.00"

    def test_remove_ends_a_line_and_a_line_removed_at_its_start_is_gone(
        self, world: TestClient
    ) -> None:
        start = _start()
        budget = _create(
            world,
            starts_on=start.isoformat(),
            lines=[
                {
                    "category": "expenses.dining",
                    "amount": "300",
                    "effective_from": start.isoformat(),
                },
                {
                    "category": "expenses.groceries",
                    "amount": "250",
                    "effective_from": core.month_start(today()).isoformat(),
                },
            ],
        )
        resp = world.put(
            f"/budgets/{budget['id']}/lines",
            json={
                "lines": [
                    {"category": "expenses.dining", "remove": True},
                    {"category": "expenses.groceries", "remove": True},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["lines"] == []
        actions = {c["category"]: (c["action"], c["amount"]) for c in resp.json()["changes"]}
        assert actions == {
            "expenses.dining": ("ended", None),
            "expenses.groceries": ("removed", None),
        }
        history = world.get(f"/budgets/{budget['id']}", params={"history": "true"}).json()
        assert [line["category"] for line in history["lines"]] == ["expenses.dining"]
        assert history["lines"][0]["ended"] is True
        earlier = _status(world, budget["id"], period=_label(start))
        assert _line(earlier, "expenses.dining")["budget"] == "300.00"

    def test_seasonal_amounts(self, world: TestClient) -> None:
        year = today().year
        budget = _create(world, starts_on=f"{year}-01-01")
        seasonal = [None] * 12
        seasonal[today().month - 1] = "999.00"
        resp = world.put(
            f"/budgets/{budget['id']}/lines",
            json={
                "lines": [
                    {
                        "category": "expenses.groceries",
                        "amount": "100",
                        "month_amounts": seasonal,
                        "effective_from": f"{year}-01-01",
                    }
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        assert _line(_status(world, budget["id"]), "expenses.groceries")["budget"] == "999.00"
        year_status = _status(world, budget["id"], period=str(year))
        assert _line(year_status, "expenses.groceries")["budget"] == "2099.00"


class TestStatus:
    def _budget(self, client: TestClient) -> dict[str, Any]:
        start = _start()
        return _create(
            client,
            starts_on=start.isoformat(),
            lines=[
                {
                    "category": "expenses.dining",
                    "amount": "300.00",
                    "effective_from": start.isoformat(),
                },
                {
                    "category": "expenses.dining.coffee",
                    "amount": "100.00",
                    "effective_from": start.isoformat(),
                },
                {"category": "expenses.travel", "period": "yearly", "amount": "1200.00"},
                {
                    "category": "income.salary",
                    "amount": "2400.00",
                    "effective_from": start.isoformat(),
                },
            ],
        )

    def test_actual_equals_spending_summary(self, world: TestClient, db_session: Session) -> None:
        budget = self._budget(world)
        first = core.month_start(today())
        last = core.month_end(first)
        status = _status(world, budget["id"])
        for category in ("expenses.dining", "expenses.dining.coffee"):
            summary = ledger_service.spending_summary(
                db_session, group_by="category", category_subtree=category, start=first, end=last
            )
            assert Decimal(_line(status, category)["actual"]) == core.cents(summary["grand_total"])
        income = ledger_service.spending_summary(
            db_session, group_by="category", category_subtree="income.salary", start=first, end=last
        )
        assert Decimal(_line(status, "income.salary")["actual"]) == -income["grand_total"]
        assert _line(status, "income.salary")["actual"] == "2500.00"
        # Dining: 120 + 30 coffee - 15 refund.
        assert _line(status, "expenses.dining")["actual"] == "135.00"

        start = core.add_months(first, -2) + timedelta(days=10)
        ranged = _status(world, budget["id"], start=start.isoformat(), end=today().isoformat())
        assert ranged["prorated"] is True and ranged["paced"] is False
        summary = ledger_service.spending_summary(
            db_session,
            group_by="category",
            category_subtree="expenses.dining",
            start=start,
            end=today(),
        )
        assert Decimal(_line(ranged, "expenses.dining")["actual"]) == core.cents(
            summary["grand_total"]
        )

    def test_per_day_is_for_spending_only(self, world: TestClient) -> None:
        """What is left per day is money to spend: an income line below its
        target has something left to receive, never a daily figure."""
        start = _start()
        budget = _create(
            world,
            starts_on=start.isoformat(),
            lines=[
                {
                    "category": "expenses.dining",
                    "amount": "100000.00",
                    "effective_from": start.isoformat(),
                },
                {
                    "category": "income.salary",
                    "amount": "100000.00",
                    "effective_from": start.isoformat(),
                },
            ],
        )
        status = _status(world, budget["id"])
        salary = _line(status, "income.salary")
        assert Decimal(salary["left"]) > 0
        assert salary["per_day"] is None
        assert _line(status, "expenses.dining")["per_day"] is not None

    def test_hierarchy_totals_and_everything_else(self, world: TestClient) -> None:
        budget = self._budget(world)
        status = _status(world, budget["id"])
        dining = _line(status, "expenses.dining")
        coffee = _line(status, "expenses.dining.coffee")
        assert coffee["parent"] == "expenses.dining" and coffee["top_most"] is False
        assert dining["everything_else"] == {
            "budget": "200.00",
            "actual": str(Decimal(dining["actual"]) - Decimal(coffee["actual"])),
            "variance": str(
                Decimal("200.00") - (Decimal(dining["actual"]) - Decimal(coffee["actual"]))
            ),
        }
        # Totals count top-most monthly lines only: coffee is inside dining.
        assert status["totals"]["expense"]["budget"] == "300.00"
        assert status["totals"]["income"]["budget"] == "2400.00"
        assert status["totals"]["net"]["budget"] == "2100.00"
        travel = _line(status, "expenses.travel", "yearly_lines")
        assert travel["budget"] == "1200.00" and travel["period"] == "yearly"
        assert status["yearly_totals"]["expense"]["budget"] == "1200.00"
        # Groceries has no line: unbudgeted.
        assert status["unbudgeted"]["categories"][0]["category"] == "expenses.groceries"
        assert status["unbudgeted"]["total"] == "90.00"
        assert status["totals"]["expense"]["actual_with_unbudgeted"] == str(
            Decimal(status["totals"]["expense"]["actual"]) + Decimal("90.00")
        )
        assert status["paced"] is True
        assert dining["expected_to_date"] is not None and dining["days_remaining"] >= 1
        assert status["headline"].startswith(f"{_label(today())}: 135.00 of 300.00 spent")

    def test_over_allocation_is_a_warning(self, world: TestClient) -> None:
        budget = self._budget(world)
        resp = world.put(
            f"/budgets/{budget['id']}/lines",
            json={"lines": [{"category": "expenses.dining.coffee", "amount": "400.00"}]},
        )
        assert resp.status_code == 200, resp.text
        assert [w["category"] for w in resp.json()["warnings"]] == ["expenses.dining"]
        status = _status(world, budget["id"])
        assert status["warnings"][0]["code"] == "over_allocated"
        assert status["warnings"][0]["allocated"] == "400.00"

    def test_states_and_year_view(self, world: TestClient) -> None:
        budget = self._budget(world)
        world.put(
            f"/budgets/{budget['id']}/lines",
            json={"lines": [{"category": "expenses.dining.coffee", "amount": "10.00"}]},
        )
        status = _status(world, budget["id"])
        assert _line(status, "expenses.dining.coffee")["state"] == "over"
        assert status["counts"]["over"] >= 1
        year = _status(world, budget["id"], period=str(today().year))
        assert year["view"] == "year" and year["yearly_lines"] == []
        assert _line(year, "expenses.travel")["budget"] == "1200.00"
        assert year["yearly_totals"] is None

    def test_a_past_month_has_no_pacing(self, world: TestClient) -> None:
        budget = self._budget(world)
        past = _status(world, budget["id"], period=_label(_start()))
        assert past["paced"] is False
        dining = _line(past, "expenses.dining")
        assert dining["scheduled_remaining"] is None and dining["per_day"] is None
        assert dining["actual"] == "240.00"
        assert dining["ytd"] is not None

    def test_bad_periods_are_refused(self, world: TestClient) -> None:
        budget = self._budget(world)
        for params in ({"period": "2026-13"}, {"period": "26"}, {"start": "2026-01-01"}):
            resp = world.get(f"/budgets/{budget['id']}/status", params=params)
            assert resp.status_code == 422, (params, resp.text)

    def test_history_has_one_row_per_month(self, world: TestClient) -> None:
        budget = self._budget(world)
        resp = world.get(f"/budgets/{budget['id']}/history", params={"months": 3})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [m["month"] for m in body["months"]] == [
            _label(core.add_months(today(), -i)) for i in (2, 1, 0)
        ]
        assert body["months"][-1]["partial"] is True
        assert body["months"][0]["expense"]["actual"] == "240.00"  # dining with coffee
        dining = next(line for line in body["lines"] if line["category"] == "expenses.dining")
        assert [p["budget"] for p in dining["series"]] == ["300.00"] * 3


class TestScheduledRemaining:
    def test_it_matches_what_the_forecast_counts(
        self, world: TestClient, db_session: Session
    ) -> None:
        resp = world.post(
            "/schedules",
            json={
                "name": "Power",
                "account": "assets.checking",
                "rrule": "FREQ=DAILY",
                "amount_type": "fixed",
                "amount": "-5.00",
                "category": "expenses.utilities",
            },
        )
        assert resp.status_code == 201, resp.text
        # A transfer schedule never counts.
        assert world.post(
            "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
        ).is_success
        budget = _create(world, lines=[{"category": "expenses.utilities", "amount": "200.00"}])
        status = _status(world, budget["id"])
        line = _line(status, "expenses.utilities")
        month_end = core.month_end(today())
        horizon = max((month_end - today()).days, 1)
        forecast = schedules_service.forecast_account(
            db_session, account_ref="assets.checking", horizon_days=horizon
        )["forecast"]
        counted = sum(
            (-e.amount for d in forecast.days if d.date <= month_end for e in d.events),
            Decimal(0),
        )
        assert Decimal(line["scheduled_remaining"]) == counted
        assert Decimal(line["actual"]) == Decimal("5.00")
        assert counted == Decimal("5.00") * (month_end - today()).days
        expected_left = Decimal("200.00") - Decimal(line["actual"]) - counted
        assert Decimal(line["left"]) == expected_left
        assert status["totals"]["expense"]["scheduled_remaining"] == line["scheduled_remaining"]

    def test_a_transfer_schedule_is_not_a_category_occurrence(self, world: TestClient) -> None:
        assert world.post(
            "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
        ).is_success
        resp = world.post(
            "/schedules",
            json={
                "account": "assets.checking",
                "counterparty_account": "assets.savings",
                "rrule": "FREQ=DAILY",
                "amount_type": "fixed",
                "amount": "-25.00",
            },
        )
        assert resp.status_code == 201, resp.text
        budget = _create(world, lines=[{"category": "expenses", "amount": "5000.00"}])
        line = _line(_status(world, budget["id"]), "expenses")
        assert line["scheduled_remaining"] == "0.00"


class TestSuggest:
    def test_facts_and_suggestions(self, world: TestClient) -> None:
        resp = world.get("/budgets/suggest", params={"lookback_months": 3})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["months"] == 2  # history starts two months back; this month excluded
        rows = {row["category"]: row for row in body["rows"]}
        groceries = rows["expenses.groceries"]
        assert groceries["months_active"] == 2 and groceries["median"] == "300.00"
        assert groceries["suggested"] == {
            "period": "monthly",
            "amount": "300.00",
            "basis": "median_month",
        }
        assert rows["expenses.dining"]["rollup"] is True
        assert rows["expenses.dining"]["total"] == "480.00"
        assert rows["income.salary"]["kind"] == "income"
        assert rows["income.salary"]["suggested"]["amount"] == "2500.00"
        # Travel happened only this month: not in complete-month history.
        assert "expenses.travel" not in rows
        assert world.get("/budgets/suggest", params={"lookback_months": 2}).status_code == 422

    def test_a_schedule_sets_a_floor(self, world: TestClient) -> None:
        assert world.post(
            "/schedules",
            json={
                "name": "Water",
                "account": "assets.checking",
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
                "amount_type": "fixed",
                "amount": "-80.00",
                "category": "expenses.utilities",
            },
        ).is_success
        rows = {
            r["category"]: r
            for r in world.get(
                "/budgets/suggest", params={"category": "expenses.utilities"}
            ).json()["rows"]
        }
        assert rows["expenses.utilities"]["scheduled_monthly"] == "80.00"
        assert rows["expenses.utilities"]["suggested"]["basis"] == "scheduled_monthly_equivalent"


class TestGuards:
    def test_read_only_tokens_cannot_write(self, world: TestClient) -> None:
        budget = _create(world)
        raw = world.post("/tokens", json={"name": "r", "scopes": ["read"]}).json()["token"]
        headers = {"Authorization": f"Bearer {raw}"}
        calls = [
            ("post", "/budgets", {"name": "X"}),
            ("patch", f"/budgets/{budget['id']}", {"name": "Y"}),
            (
                "put",
                f"/budgets/{budget['id']}/lines",
                {"lines": [{"category": "expenses", "amount": "1"}]},
            ),
            ("delete", f"/budgets/{budget['id']}", None),
        ]
        for method, url, body in calls:
            kwargs: dict[str, Any] = {"headers": headers}
            if body is not None:
                kwargs["json"] = body
            resp = world.request(method.upper(), url, **kwargs)
            assert resp.status_code == 403, (method, url, resp.text)
        for url in (
            "/budgets",
            f"/budgets/{budget['id']}",
            f"/budgets/{budget['id']}/status",
            f"/budgets/{budget['id']}/history",
            "/budgets/suggest",
        ):
            assert world.get(url, headers=headers).status_code == 200, url

    def test_every_mutation_writes_its_audit_row(self, world: TestClient) -> None:
        a = _create(
            world, name="A", lines=[{"category": "expenses.dining", "amount": "300"}], activate=True
        )
        b = _create(world, name="B")
        world.patch(f"/budgets/{b['id']}", json={"name": "B2", "notes": "x"})
        world.put(
            f"/budgets/{b['id']}/lines", json={"lines": [{"category": "expenses", "amount": "9"}]}
        )
        world.patch(f"/budgets/{b['id']}", json={"active": True})
        world.patch(f"/budgets/{b['id']}", json={"archived": True})
        world.delete(f"/budgets/{a['id']}")
        # One request is one transaction, so its rows share an ``at``: a
        # create with lines and activate=True, and archiving the active
        # budget (deactivate + archive), each land as one step.
        assert _audit_steps(a["id"]) == [
            {"budget.create", "budget.lines", "budget.activate"},
            {"budget.deactivate"},
            {"budget.delete"},
        ]
        assert _audit_steps(b["id"]) == [
            {"budget.create"},
            {"budget.update"},
            {"budget.lines"},
            {"budget.activate"},
            {"budget.deactivate", "budget.archive"},
        ]

    def test_a_category_with_a_budget_line_cannot_be_deleted(self, world: TestClient) -> None:
        _create(world, name="Household", lines=[{"category": "expenses.utilities", "amount": "50"}])
        category = next(
            c for c in world.get("/categories").json() if c["path"] == "expenses.utilities"
        )
        resp = world.delete(f"/categories/{category['id']}")
        assert resp.status_code == 422, resp.text
        assert "'Household'" in resp.json()["detail"]


class TestConcurrentActivation:
    def test_at_most_one_budget_is_active(self, clean_db: None, migrated_engine: Engine) -> None:
        maker = get_sessionmaker()
        with maker() as session:
            ids = [
                service.create_budget(session, name=f"Scenario {i}", token=None)["id"]
                for i in range(4)
            ]
            session.commit()
        barrier = threading.Barrier(len(ids))
        errors: list[BaseException] = []

        def activate(budget_id: uuid.UUID) -> None:
            try:
                with maker() as session:
                    barrier.wait()
                    service.update_budget(
                        session, budget_id=budget_id, changes={"active": True}, token=None
                    )
                    session.commit()
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        for _ in range(3):
            threads = [threading.Thread(target=activate, args=(bid,)) for bid in ids]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert errors == []
            with maker() as session:
                active = session.execute(select(Budget).where(Budget.is_active)).scalars().all()
                assert len(active) == 1


def test_a_budgets_notes_are_stored_encrypted(world: TestClient) -> None:
    """A budget's notes are a person's words, so the database holds ciphertext
    (#1598); its name stays readable, like an account's."""
    note = "Example note: spend less on dining"
    made = _create(world, name="Home", notes=note)
    assert world.get(f"/budgets/{made['id']}").json()["notes"] == note
    with get_sessionmaker()() as session:
        stored = session.execute(
            text("SELECT to_jsonb(b) FROM budgets b WHERE id = :id"), {"id": made["id"]}
        ).scalar_one()
        assert note not in str(stored) and stored["name"] == "Home"
        ciphertext = session.execute(
            text("SELECT notes_enc FROM budgets WHERE id = :id"), {"id": made["id"]}
        ).scalar_one()
    assert crypto.decrypt(bytes(ciphertext)) == note
    assert world.patch(f"/budgets/{made['id']}", json={"notes": ""}).status_code == 200
    assert world.get(f"/budgets/{made['id']}").json()["notes"] is None
