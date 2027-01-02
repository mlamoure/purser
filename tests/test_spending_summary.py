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
from sqlalchemy import Engine

from tests.conftest import today
from tests.test_matching import _imported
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


CARD = "liabilities.card"
BROKER = "assets.brokerage"
CHECKING = "assets.checking"
COFFEE = "expenses.dining.coffee"
ADJUSTMENTS = "expenses.reconciliation_adjustments"


def _post(
    client: TestClient, account: str, category: str, amount: str, day: date, payee: str
) -> str:
    response = client.post(
        "/transactions",
        json={
            "account": account,
            "category": category,
            "amount": amount,
            "date": day.isoformat(),
            "payee": payee,
            "status": "posted",
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


@pytest.fixture
def account_ids(ledger: TestClient) -> dict[str, str]:
    for path, kind, name in [(CARD, "credit_card", "Card"), (BROKER, "brokerage", "Brokerage")]:
        response = ledger.post("/accounts", json={"name": name, "type": kind, "path": path})
        assert response.status_code == 201, response.text
    return {a["path"]: a["id"] for a in ledger.get("/accounts").json()}


def test_account_filters_precede_grouping_limit_and_transaction_drill(
    ledger: TestClient, account_ids: dict[str, str]
) -> None:
    day = _month_start(1).replace(day=8)
    _post(ledger, CARD, "expenses.groceries", "-75", day, "Example Market")
    refund = _post(ledger, CARD, COFFEE, "15", day, "Example Cafe")
    for name, path in [
        ("Balance adjustments", ADJUSTMENTS),
        ("Brokerage fees", "expenses.brokerage_fees"),
    ]:
        category = ledger.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert category.status_code == 201, category.text
    _post(ledger, BROKER, "expenses.brokerage_fees", "-500", day, "Example Desk")
    _post(ledger, CHECKING, ADJUSTMENTS, "-7", day, "Checking Adjustment")
    _post(ledger, CARD, ADJUSTMENTS, "-9", day, "Card Adjustment")
    transfer = ledger.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": BROKER,
            "amount": "80",
            "date": day.isoformat(),
            "status": "posted",
        },
    )
    assert transfer.status_code == 201, transfer.text

    all_rows = _summary(ledger)
    assert Decimal(all_rows["grand_total"]) == SPENDING + 560
    assert all_rows == _summary(ledger, include_accounts=list(account_ids.values()))
    scoped = _summary(ledger, exclude_account_types="brokerage", limit=1)
    assert Decimal(scoped["grand_total"]) == SPENDING + 60
    assert scoped["group_count"] == all_rows["group_count"] - 1 and scoped["truncated"]
    assert [g["key"] for g in scoped["groups"]] == ["expenses.groceries"]

    # Each inclusion is a constraint. Excluding a match takes precedence.
    scope = {
        "include_accounts": [account_ids[CARD], account_ids[BROKER]],
        "include_account_types": ["checking", "credit_card", "brokerage"],
        "exclude_account_types": "brokerage",
        "exclude_accounts": account_ids[CHECKING],
    }
    card = _summary(ledger, **scope)
    assert Decimal(card["grand_total"]) == 60
    assert card["balance_adjustments"]["transaction_count"] == 1
    assert Decimal(card["balance_adjustments"]["total"]) == 9
    drill = _summary(ledger, category="expenses.dining", rollup=True, **scope)
    assert [g["key"] for g in drill["groups"]] == [COFFEE]
    assert Decimal(drill["grand_total"]) == -15
    start, end = _window()
    rows = ledger.get(
        "/transactions", params={"category": COFFEE, "start": start, "end": end, **scope}
    )
    assert rows.status_code == 200, rows.text
    assert [row["id"] for row in rows.json()["items"]] == [refund]
    assert rows.json()["total"] == 1

    for empty in (
        {"include_accounts": ""},
        {"include_account_types": ""},
        {"include_accounts": account_ids[CARD], "exclude_accounts": account_ids[CARD]},
        {"include_accounts": account_ids[CARD], "include_account_types": "checking"},
    ):
        nothing = _summary(ledger, **empty)
        assert not nothing["groups"] and not nothing["group_count"]
        assert Decimal(nothing["grand_total"]) == 0 and not nothing["truncated"]
        assert nothing["balance_adjustments"]["transaction_count"] == 0


@pytest.mark.parametrize(
    "filters", [{"include_accounts": "bad-uuid"}, {"include_account_types": "equity"}]
)
def test_invalid_account_filters_are_rejected(ledger: TestClient, filters: dict[str, str]) -> None:
    response = ledger.get("/spending/summary", params=filters)
    assert response.status_code == 422, response.text


def test_split_categories_stay_on_the_paycheck_account_after_settlement(
    ledger: TestClient, account_ids: dict[str, str], migrated_engine: Engine
) -> None:
    day = _month_start(1).replace(day=18)
    paycheck = _post(ledger, CHECKING, "income.salary", "700", day, "Example Payroll")
    split = ledger.put(
        f"/transactions/{paycheck}/split",
        json={
            "lines": [
                {"category": "income.salary", "amount": "1200"},
                {"category": COFFEE, "amount": "-200"},
                {"category": f"[{BROKER}]", "amount": "-300"},
            ]
        },
    )
    assert split.status_code == 200, split.text

    def totals() -> tuple[Decimal, Decimal, Decimal]:
        owner = {"include_accounts": account_ids[CHECKING]}
        destination = {"include_account_types": "brokerage"}
        return (
            Decimal(_summary(ledger, **owner)["grand_total"]),
            Decimal(_summary(ledger, category="income", **owner)["grand_total"]),
            Decimal(_summary(ledger, **destination)["grand_total"]),
        )

    expected = (SPENDING + 200, Decimal("-5200"), Decimal(0))
    assert totals() == expected
    row = _imported(ledger, migrated_engine, BROKER, "300", day + timedelta(days=1))
    merged = ledger.post(
        "/merges",
        json={"entries": [{"transaction_id": split.json()["transaction_id"]}], "row_ids": [row]},
    )
    assert merged.status_code == 200, merged.text
    assert totals() == expected


def test_mcp_filters_apply_to_classic_current_and_baseline(
    ledger: TestClient, account_ids: dict[str, str], live_server: LiveServer
) -> None:
    current, earlier = (_month_start(months).replace(day=5) for months in (1, 2))
    _post(ledger, CARD, COFFEE, "-90", current, "Example Cafe")
    _post(ledger, CARD, COFFEE, "-60", earlier, "Example Cafe")
    _post(ledger, BROKER, COFFEE, "-900", current, "Example Desk")
    _post(ledger, BROKER, COFFEE, "-300", earlier, "Example Desk")
    start, end = _window()
    scope = {
        "include_accounts": [account_ids[CARD], account_ids[BROKER]],
        "exclude_account_types": ["brokerage"],
    }
    window = {"start": start.isoformat(), "end": end.isoformat()}
    baseline = {
        "period": current.isoformat()[:7],
        "baseline": "avg_3mo",
        "category": "expenses.dining",
    }
    classic, comparison, drill, empty = _mcp_call(
        live_server.url,
        _token(ledger, ["read"]),
        [
            ("spending_summary", {**window, **scope}),
            ("spending_summary", {**baseline, **scope}),
            ("spending_summary", {**baseline, **scope, "group_by": "payee"}),
            ("spending_summary", {**baseline, "include_account_types": []}),
        ],
    )
    assert (
        Decimal(classic["grand_total"]) == Decimal(_summary(ledger, **scope)["grand_total"]) == 150
    )
    assert comparison["filter"] == {**scope, "category": "expenses.dining"}
    for report in (comparison, drill):
        assert report["grand_total"] == "90.00" and report["baseline_total"] == "20.00"
    assert comparison["rows"][0]["top_payee_mover"]["payee"] == "Example Cafe"
    assert [row["key"] for row in drill["rows"]] == ["Example Cafe"]
    assert empty["rows"] == [] and empty["grand_total"] == empty["baseline_total"] == "0.00"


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


def _previous() -> dict[str, str]:
    """The query for last month against the month before it."""
    return {
        "start": _month_start(1).isoformat(),
        "end": (_month_start(0) - timedelta(days=1)).isoformat(),
        "previous_start": _month_start(2).isoformat(),
        "previous_end": (_month_start(1) - timedelta(days=1)).isoformat(),
    }


def _figures(group: dict[str, Any]) -> tuple[int | None, Decimal | None, Decimal | None]:
    previous, change = group["previous"], group["change"]
    return (
        group["share_pct"],
        None if previous is None else Decimal(previous),
        None if change is None else Decimal(change),
    )


def test_payees_carry_their_share_and_change(ledger: TestClient) -> None:
    """#1691: the later month spent 194.25, the one before 221.50."""
    answer = _summary(ledger, group_by="payee", **_previous())
    assert Decimal(answer["grand_total"]) == Decimal("194.25")
    assert {g["key"]: _figures(g) for g in answer["groups"]} == {
        "Larkspur Market": (46, Decimal("120.00"), Decimal("-30.00")),
        "Ostrich Bistro": (31, Decimal(0), Decimal("60.00")),  # new this month
        "Petrel Fuel": (15, Decimal("55.00"), Decimal("-25.00")),
        "(none)": (5, Decimal(0), Decimal("10.00")),
        "Corvid Cafe": (2, Decimal("46.50"), Decimal("-42.25")),
    }
    # A limit on the listed payees does not cut the earlier period's list.
    first = _summary(ledger, group_by="payee", limit=1, **_previous())
    assert first["truncated"] and first["groups"] == answer["groups"][:1]
    # Without an earlier period the share stands alone.
    alone = _summary(ledger, group_by="payee", start=_month_start(1).isoformat())
    assert [_figures(g) for g in alone["groups"]] == [
        (_figures(g)[0], None, None) for g in answer["groups"]
    ]


def test_an_earlier_list_cut_short_leaves_a_change_unknown(
    ledger: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The largest payee of the earlier month is known; every other one is
    unknown, not zero. The chart read's categories follow the same rule."""
    monkeypatch.setattr("purser.ledger.reporting.SPENDING_GROUPS_MAX", 1)
    payees = _summary(ledger, group_by="payee", **_previous())["groups"]
    assert {g["key"]: g["change"] is None for g in payees} == {
        "Larkspur Market": False,
        "Ostrich Bistro": True,
        "Petrel Fuel": True,
        "(none)": True,
        "Corvid Cafe": True,
    }
    assert all(g["previous"] is None for g in payees if g["change"] is None)
    chart = ledger.get("/charts/spending", params=_previous()).json()
    assert [b["key"] for b in chart["bars"] if b["change"] is not None] == ["expenses.groceries"]


def test_categories_and_the_chart_read_give_the_same_share_and_change(
    ledger: TestClient,
) -> None:
    groups = _summary(ledger, rollup=True, **_previous())["groups"]
    chart = ledger.get("/charts/spending", params=_previous()).json()
    assert {g["key"]: _figures(g) for g in groups} == {b["key"]: _figures(b) for b in chart["bars"]}
    assert _figures(groups[0]) == (51, Decimal("120.00"), Decimal("-20.00"))


def test_share_and_change_of_refunds_income_and_months(ledger: TestClient) -> None:
    day = _month_start(1).replace(day=20)
    _post(ledger, CHECKING, "expenses.groceries", "25.00", day, "Refund Desk")
    refund = _summary(ledger, group_by="payee", **_previous())["groups"][-1]
    assert (refund["key"], _figures(refund)) == ("Refund Desk", (0, Decimal(0), Decimal("-25.00")))
    # Income reads negative, so it has no share; its change still does.
    (salary,) = _summary(ledger, group_by="payee", category="income", **_previous())["groups"]
    assert _figures(salary) == (None, Decimal("-2000.00"), Decimal(0))
    (month,) = _summary(ledger, group_by="month", **_previous())["groups"]
    assert _figures(month) == (100, None, None)


def test_previous_period_refusals(ledger: TestClient) -> None:
    whole = _previous()
    for params in (
        {"previous_start": whole["previous_start"]},
        {"previous_end": whole["previous_end"]},
        {"previous_start": whole["previous_end"], "previous_end": whole["previous_start"]},
    ):
        assert ledger.get("/spending/summary", params=params).status_code == 422


def test_refund_month_and_period_total_keep_their_signs(ledger: TestClient) -> None:
    day = _month_start(1).replace(day=20)
    _post(ledger, CHECKING, "expenses.groceries", "225.00", day, "Refund Desk")
    view = _summary(ledger, group_by="month", category="expenses")
    earlier, later = view["groups"]
    assert Decimal(earlier["total"]) == Decimal("221.50")
    assert later["key"] == day.isoformat()[:7]
    assert Decimal(later["total"]) == Decimal("-30.75")
    assert Decimal(view["grand_total"]) == SPENDING - Decimal("225.00")

    chart = ledger.get("/charts/spending", params={"start": view["start"], "end": view["end"]})
    assert chart.status_code == 200, chart.text
    assert chart.json()["tiles"]["spending"] == view["grand_total"]
