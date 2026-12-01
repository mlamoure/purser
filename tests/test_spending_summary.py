"""REST ``GET /spending/summary`` (#819): the MCP ``spending_summary`` tool's
classic mode for the Purser UI. Same calculation, so the same arguments give
the same groups, grand total and truncation; the route adds category names,
a drill (``rollup``), ``group_count``, and the REST ``withhold`` convention.
Synthetic data, dates taken from the pinned clock."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_mcp import live_server as live_server

CATEGORIES = [
    ("Dining", "category_expense", "expenses.dining"),
    ("Coffee", "category_expense", "expenses.dining.coffee"),
    ("Groceries", "category_expense", "expenses.groceries"),
    ("Auto", "category_expense", "expenses.auto"),
    ("Fuel", "category_expense", "expenses.auto.fuel"),
    ("Salary", "category_income", "income.salary"),
]


def _month_start(months_back: int) -> date:
    first = today().replace(day=1)
    for _ in range(months_back):
        first = (first - timedelta(days=1)).replace(day=1)
    return first


def _window() -> tuple[date, date]:
    """The two complete months before this one."""
    return _month_start(2), _month_start(0) - timedelta(days=1)


# (months back, day, category, amount, payee or None)
ROWS = [
    (2, 3, "expenses.dining", "-40.00", "Corvid Cafe"),
    (2, 4, "expenses.dining.coffee", "-6.50", "Corvid Cafe"),
    (2, 8, "expenses.groceries", "-120.00", "Larkspur Market"),
    (2, 12, "expenses.auto.fuel", "-55.00", "Petrel Fuel"),
    (2, 15, "income.salary", "2000.00", "Halyard Works"),
    (1, 3, "expenses.dining", "-60.00", "Ostrich Bistro"),
    (1, 5, "expenses.dining.coffee", "-4.25", "Corvid Cafe"),
    (1, 9, "expenses.groceries", "-90.00", "Larkspur Market"),
    (1, 11, "expenses.auto", "-30.00", "Petrel Fuel"),
    (1, 14, "expenses.groceries", "-10.00", None),
    (1, 15, "income.salary", "2000.00", "Halyard Works"),
]
SPENDING = Decimal("415.75")  # every expense row above, positive for spending


@pytest.fixture
def ledger(admin_client: TestClient) -> TestClient:
    c = admin_client
    r = c.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    assert r.status_code == 201, r.text
    for name, kind, path in CATEGORIES:
        r = c.post("/categories", json={"name": name, "type": kind, "path": path})
        assert r.status_code == 201, r.text
    for months_back, day, category, amount, payee in ROWS:
        r = c.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": category,
                "amount": amount,
                "date": _month_start(months_back).replace(day=day).isoformat(),
                "status": "posted",
                **({"payee": payee} if payee else {}),
            },
        )
        assert r.status_code == 201, r.text
    # Outside the window: never counted.
    r = c.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "amount": "-999.00",
            "date": (_month_start(2) - timedelta(days=1)).isoformat(),
            "status": "posted",
        },
    )
    assert r.status_code == 201, r.text
    return c


def _summary(client: TestClient, **params: Any) -> dict[str, Any]:
    start, end = _window()
    r = client.get(
        "/spending/summary", params={"start": start.isoformat(), "end": end.isoformat(), **params}
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


def _token(client: TestClient, scopes: list[str]) -> str:
    r = client.post("/tokens", json={"name": "reader", "scopes": scopes})
    assert r.status_code == 201, r.text
    return str(r.json()["token"])


class TestSameAnswerAsMcp:
    def test_groups_and_totals_equal_the_tool(
        self,
        ledger: TestClient,
        live_server: LiveServer,
    ) -> None:
        start, end = _window()
        cases: list[dict[str, str]] = [
            {"group_by": "category"},
            {"group_by": "payee"},
            {"group_by": "month"},
            {"group_by": "category", "category": "expenses.dining"},
            {"group_by": "payee", "category": "expenses.auto"},
            {"group_by": "month", "category": "income"},
        ]
        window = {"start": start.isoformat(), "end": end.isoformat()}
        answers = _mcp_call(
            live_server.url,
            _token(ledger, ["read"]),
            [("spending_summary", {**case, **window}) for case in cases],
        )
        for case, tool in zip(cases, answers, strict=True):
            assert "error" not in tool, (case, tool)
            route = _summary(ledger, **case)
            # Strings compared as sent: both serialize the same Decimal.
            assert route["grand_total"] == tool["grand_total"], case
            assert route["truncated"] == tool["truncated"], case
            assert [(g["key"], g["total"], g["transaction_count"]) for g in route["groups"]] == [
                (r["key"], r["total"], r["transactions"]) for r in tool["rows"]
            ], case
            assert route["group_count"] == len(route["groups"]), case

    def test_spending_total_is_every_expense_row(self, ledger: TestClient) -> None:
        body = _summary(ledger)
        assert Decimal(body["grand_total"]) == SPENDING
        assert body["group_by"] == "category" and body["rollup"] is False
        assert body["start"] == _window()[0].isoformat()


class TestCategoryGroups:
    def test_groups_carry_path_and_name(self, ledger: TestClient) -> None:
        groups = {g["key"]: g for g in _summary(ledger)["groups"]}
        coffee = groups["expenses.dining.coffee"]
        assert coffee["path"] == "expenses.dining.coffee"
        assert coffee["name"] == "Coffee"
        assert coffee["has_children"] is False
        assert groups["expenses.dining"]["has_children"] is True
        assert Decimal(coffee["total"]) == Decimal("10.75")
        assert coffee["transaction_count"] == 2

    def test_rollup_groups_by_children_and_drills(self, ledger: TestClient) -> None:
        top = _summary(ledger, rollup="true")
        assert [(g["key"], g["name"], Decimal(g["total"])) for g in top["groups"]] == [
            ("expenses.groceries", "Groceries", Decimal("220.00")),
            ("expenses.dining", "Dining", Decimal("110.75")),
            ("expenses.auto", "Auto", Decimal("85.00")),
        ]
        assert [g["has_children"] for g in top["groups"]] == [False, True, True]
        assert Decimal(top["grand_total"]) == SPENDING
        assert top["group_count"] == 3

        drill = _summary(ledger, rollup="true", category="expenses.auto")
        assert [(g["key"], g["name"], Decimal(g["total"])) for g in drill["groups"]] == [
            ("expenses.auto.fuel", "Fuel", Decimal("55.00")),
            # A posting on the subtree's own root is a group of its own,
            # with nothing further to drill into.
            ("expenses.auto", "Auto", Decimal("30.00")),
        ]
        assert [g["has_children"] for g in drill["groups"]] == [False, False]
        assert Decimal(drill["grand_total"]) == Decimal("85.00")

    def test_income_is_the_income_subtree(self, ledger: TestClient) -> None:
        income = _summary(ledger, category="income", group_by="month")
        # Income legs read negative for money received, as on MCP.
        assert Decimal(income["grand_total"]) == Decimal("-4000.00")
        assert [(g["key"], Decimal(g["total"])) for g in income["groups"]] == [
            (_month_start(2).strftime("%Y-%m"), Decimal("-2000.00")),
            (_month_start(1).strftime("%Y-%m"), Decimal("-2000.00")),
        ]
        assert all(g["path"] is None and g["name"] == g["key"] for g in income["groups"])


class TestEdges:
    def test_empty_period(self, ledger: TestClient) -> None:
        later = today() + timedelta(days=400)
        r = ledger.get(
            "/spending/summary",
            params={"start": later.isoformat(), "end": (later + timedelta(days=30)).isoformat()},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["groups"] == []
        assert Decimal(body["grand_total"]) == 0
        assert body["group_count"] == 0 and body["truncated"] is False

    def test_truncated_list_keeps_the_full_grand_total(self, ledger: TestClient) -> None:
        body = _summary(ledger, limit=2)
        assert len(body["groups"]) == 2
        assert body["truncated"] is True
        assert body["group_count"] == 5  # dining, coffee, groceries, auto, fuel
        assert Decimal(body["grand_total"]) == SPENDING
        assert [g["key"] for g in body["groups"]] == ["expenses.groceries", "expenses.dining"]

    @pytest.mark.parametrize(
        "params",
        [{"group_by": "account"}, {"category": "expenses..dining"}, {"limit": "0"}],
    )
    def test_bad_arguments_are_422(self, ledger: TestClient, params: dict[str, str]) -> None:
        assert ledger.get("/spending/summary", params=params).status_code == 422

    def test_needs_a_token(self, client: TestClient, clean_db: None) -> None:
        assert client.get("/spending/summary").status_code == 401


class TestPayeeDisclosure:
    def test_withhold_payee_replaces_names_with_references(self, ledger: TestClient) -> None:
        headers = {"Authorization": f"Bearer {_token(ledger, ['read'])}"}
        start, end = _window()
        params = {"group_by": "payee", "start": start.isoformat(), "end": end.isoformat()}
        full = ledger.get("/spending/summary", params=params, headers=headers)
        assert full.status_code == 200, full.text
        assert "Larkspur Market" in full.text
        private = ledger.get(
            "/spending/summary", params={**params, "withhold": "payee"}, headers=headers
        )
        assert private.status_code == 200, private.text
        for name in ("Corvid Cafe", "Larkspur Market", "Ostrich Bistro", "Petrel Fuel"):
            assert name not in private.text
        body = private.json()
        assert body["withheld"] == ["payee"]
        named = [g for g in body["groups"] if g["key"] != "(none)"]
        assert named and all(g["key"].startswith("py_") for g in named)
        # Totals are aggregates and stay exact.
        assert body["grand_total"] == full.json()["grand_total"]
