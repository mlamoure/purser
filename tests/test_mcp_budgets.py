"""Budget tools through the real MCP transport (issue #706, decision 143):
list_budgets, budget_status (three tiers, the budget widget), suggest_budget
and save_budget; scopes, audit rows, atomic batches, activation, the
response budget at 100+ lines and the purser:// tables behind read_series.
Synthetic data only, dates from the pinned clock."""

import json
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from purser.audit import oldest_first
from purser.core import budgets as core
from purser.db import get_sessionmaker
from purser.models import AuditLog
from tests.conftest import today
from tests.test_mcp import LiveServer, _mcp_call, _mcp_raw

# The fitted payloads' budget (tools_budgets.BUDGET_CHARS) and the
# guardrail-6 target the contract tests measure (len / 4 < 500 tokens).
BUDGET = 1900
# budget_status lists its rows up to this ceiling (tools_budgets.STATUS_CHARS,
# #738); its row detail still fits BUDGET.
STATUS = 3400

CATEGORIES = [
    ("Expenses", "category_expense", "expenses"),
    ("Dining", "category_expense", "expenses.dining"),
    ("Coffee", "category_expense", "expenses.dining.coffee"),
    ("Groceries", "category_expense", "expenses.groceries"),
    ("Travel", "category_expense", "expenses.travel"),
    ("Income", "category_income", "income"),
    ("Salary", "category_income", "income.salary"),
]


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def _post(client: TestClient, category: str, amount: str, on: Any) -> None:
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
def world(admin_client: TestClient) -> dict[str, Any]:
    """Checking, a small category tree, spending this month and the two
    before it, and a reader and an agent token."""
    c = admin_client
    assert c.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    ).is_success
    for name, type_, path in CATEGORIES:
        resp = c.post("/categories", json={"name": name, "type": type_, "path": path})
        assert resp.status_code == 201, resp.text
    first = core.month_start(today())
    for back in (2, 1):
        month = core.add_months(first, -back)
        _post(c, "expenses.dining", "-200.00", month)
        _post(c, "expenses.groceries", "-300.00", month + timedelta(days=5))
        _post(c, "income.salary", "2500.00", month + timedelta(days=1))
    _post(c, "expenses.dining", "-520.00", first)
    _post(c, "expenses.groceries", "-90.00", first)
    _post(c, "expenses.travel", "-40.00", today())
    _post(c, "income.salary", "2500.00", first)
    tokens = {}
    for name, scopes in (("reader", ["read"]), ("agent", ["read", "write"])):
        tokens[name] = c.post("/tokens", json={"name": name, "scopes": scopes}).json()["token"]
    return {"client": c, **tokens}


LINES = [
    {"category": "expenses.dining", "amount": "450.00"},
    {"category": "expenses.groceries", "amount": "600.00"},
    {"category": "income.salary", "amount": "2500.00"},
]


def _save(url: str, token: str, **args: Any) -> dict[str, Any]:
    (out,) = _mcp_call(url, token, [("save_budget", args)])
    assert "error" not in out, out
    return dict(out)


def _change_rows(budget_id: str) -> list[str]:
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
                # Rows one transaction writes share ``at``; ``seq`` is the
                # order they were written in (#800).
                .order_by(*oldest_first())
            ).scalars()
        ]


def _size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload))


def _categories(client: TestClient, *paths: str) -> None:
    for path in paths:
        resp = client.post(
            "/categories",
            json={"name": path.rsplit(".", 1)[-1], "type": "category_expense", "path": path},
        )
        assert resp.status_code == 201, resp.text


def _month(day: Any) -> str:
    return f"{day.year:04d}-{day.month:02d}"


# A typical household's twenty lines (#706 polish round): salary and nineteen
# spending categories, dining and groceries from the world fixture.
HOUSEHOLD = [
    "housing",
    "groceries",
    "utilities",
    "dining",
    "transport",
    "fuel",
    "health",
    "kids",
    "pets",
    "shopping",
    "subscriptions",
    "gifts",
    "personal_care",
    "entertainment",
    "education",
    "phone",
    "internet",
    "clothing",
    "charity",
]


class TestSaveAndList:
    def test_a_new_budget_is_a_scenario_until_activated(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        saved = _save(
            live_server.url, world["agent"], name="Household", notes="first try", lines=LINES
        )
        assert saved["state"] == "scenario" and saved["is_active"] is False
        assert saved["line_count"] == 3 and saved["lines_changed"] == 3
        assert saved["monthly_equivalent"] == {
            "income": "2500.00",
            "expense": "1050.00",
            "net": "1450.00",
        }
        assert saved["notes"] == "first try"
        assert f"save_budget(budget='{saved['id']}', activate=true)" in saved["note"]
        (listing,) = _mcp_call(live_server.url, world["reader"], [("list_budgets", {})])
        assert listing["active"] is None and listing["count"] == 1
        assert listing["budgets"][0]["name"] == "Household"
        assert listing["truncated"] is False

    def test_activation_replaces_the_previous_active_budget(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        first = _save(live_server.url, world["agent"], name="Plan A", lines=LINES, activate=True)
        assert first["state"] == "active"
        second = _save(
            live_server.url, world["agent"], name="Plan B", copy_from="Plan A", activate=True
        )
        assert second["copied_from_id"] == first["id"] and second["line_count"] == 3
        (listing,) = _mcp_call(live_server.url, world["reader"], [("list_budgets", {})])
        assert listing["active"] == second["id"]
        by_name = {b["name"]: b for b in listing["budgets"]}
        assert by_name["Plan A"]["is_active"] is False
        assert listing["budgets"][0]["name"] == "Plan B"  # the active budget first
        assert _change_rows(first["id"]) == [
            "budget.create",
            "budget.lines",
            "budget.activate",
            "budget.deactivate",
        ]
        assert _change_rows(second["id"]) == ["budget.create", "budget.activate"]
        # Re-activating the first by exact name swaps them back.
        again = _save(live_server.url, world["agent"], budget="plan a", activate=True)
        assert again["is_active"] is True

    def test_edit_rename_notes_archive_and_restore(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        saved = _save(live_server.url, world["agent"], name="Household", lines=LINES, activate=True)
        ident = saved["id"]
        renamed = _save(live_server.url, world["agent"], budget=ident, name="Home", notes="")
        assert renamed["name"] == "Home" and "notes" not in renamed
        archived = _save(live_server.url, world["agent"], budget=ident, archive=True)
        assert archived["state"] == "archived" and archived["is_active"] is False
        (listing,) = _mcp_call(live_server.url, world["reader"], [("list_budgets", {})])
        assert listing["count"] == 0 and listing["active"] is None
        (everything,) = _mcp_call(
            live_server.url, world["reader"], [("list_budgets", {"include_archived": True})]
        )
        assert everything["budgets"][0]["archived"] is True
        restored = _save(live_server.url, world["agent"], budget="Home", archive=False)
        assert restored["state"] == "scenario"
        assert "budget.archive" in _change_rows(ident)

    def test_an_edit_applies_from_the_current_month(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        start = core.add_months(core.month_start(today()), -2)
        saved = _save(
            live_server.url,
            world["agent"],
            name="Household",
            starts_on=start.isoformat(),
            lines=[{**line, "effective_from": start.isoformat()} for line in LINES],
            activate=True,
        )
        _save(
            live_server.url,
            world["agent"],
            budget=saved["id"],
            lines=[{"category": "expenses.dining", "amount": "500.00"}],
        )
        last = core.add_months(core.month_start(today()), -1)
        before, now = _mcp_call(
            live_server.url,
            world["reader"],
            [
                ("budget_status", {"period": f"{last.year:04d}-{last.month:02d}"}),
                ("budget_status", {}),
            ],
        )
        dining = {r["category"]: r for r in before["lines"]}["expenses.dining"]
        assert dining["budget"] == "450.00"
        assert {r["category"]: r for r in now["lines"]}["expenses.dining"]["budget"] == "500.00"

    def test_refusals(self, world: dict[str, Any], live_server: LiveServer) -> None:
        saved = _save(live_server.url, world["agent"], name="Household", lines=LINES)
        ident = saved["id"]
        calls: list[tuple[dict[str, Any], str]] = [
            ({}, "name is required"),
            ({"name": "X", "archive": True}, "archive applies to an existing budget"),
            ({"budget": ident, "starts_on": "2026-01-01"}, "starts_on is set when"),
            ({"budget": ident, "copy_from": ident}, "copy_from applies when creating"),
            ({"budget": ident, "activate": True, "archive": True}, "never active"),
            ({"budget": ident}, "nothing to change"),
            # Item 13: the refusal says how to edit the existing one.
            ({"name": "household"}, "to edit it, pass budget='household'"),
            ({"budget": "no such budget", "name": "Y"}, "no budget is named"),
            (
                {"budget": ident, "lines": [{"category": "expenses.dining", "amount": "-5"}]},
                "line 1 (expenses.dining): amount is never negative",
            ),
            (
                {"budget": ident, "lines": [{"category": "expenses.dining", "amount": "abc"}]},
                "line 1 (expenses.dining): amount must be a decimal string",
            ),
            (
                {"budget": ident, "lines": [{"category": "expenses.dining", "colour": "red"}]},
                "colour",
            ),
            (
                {"budget": ident, "lines": [{"category": "expenses..dining", "amount": "5"}]},
                "segment 2 is empty",
            ),
        ]
        results = _mcp_call(
            live_server.url, world["agent"], [("save_budget", args) for args, _ in calls]
        )
        for (args, fragment), result in zip(calls, results, strict=True):
            assert "error" in result, (args, result)
            assert fragment in result["error"], (args, result["error"])
            assert "[SQL" not in result["error"]

    def test_seasonal_amounts_stay_unless_month_amounts_is_passed(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """Item 9: an amount-only edit keeps December's 900; an explicit
        null clears the seasonal amounts."""
        seasonal: list[str | None] = [None] * 11 + ["900"]
        saved = _save(
            live_server.url,
            world["agent"],
            name="Household",
            lines=[{"category": "expenses.groceries", "amount": "100", "month_amounts": seasonal}],
        )
        c = world["client"]
        _save(
            live_server.url,
            world["agent"],
            budget=saved["id"],
            lines=[{"category": "expenses.groceries", "amount": "120"}],
        )
        (line,) = c.get(f"/budgets/{saved['id']}").json()["lines"]
        assert line["amount"] == "120.00" and line["month_amounts"][11] == "900.00"
        _save(
            live_server.url,
            world["agent"],
            budget=saved["id"],
            lines=[{"category": "expenses.groceries", "amount": "120", "month_amounts": None}],
        )
        (line,) = c.get(f"/budgets/{saved['id']}").json()["lines"]
        assert line["month_amounts"] is None

    def test_warnings_are_capped_with_their_count(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """Item 12: five over-allocated parents; the answer lists three and
        counts five, the status table lists all five."""
        c = world["client"]
        lines = []
        for i in range(5):
            parent = f"expenses.group_{i}"
            for path in (parent, f"{parent}.part"):
                resp = c.post(
                    "/categories",
                    json={"name": path, "type": "category_expense", "path": path},
                )
                assert resp.status_code == 201, resp.text
            lines += [
                {"category": parent, "amount": "10.00"},
                {"category": f"{parent}.part", "amount": "20.00"},
            ]
        saved = _save(live_server.url, world["agent"], name="Crowded", lines=lines)
        assert len(saved["warnings"]) == 3 and saved["warning_count"] == 5
        (status,) = _mcp_call(
            live_server.url, world["reader"], [("budget_status", {"budget": saved["id"]})]
        )
        assert len(status["warnings"]) == 3 and status["warning_count"] == 5
        (full,) = _mcp_call(
            live_server.url, world["reader"], [("read_series", {"uri": status["status_uri"]})]
        )
        assert len(full["warnings"]) == 5

    def test_a_batch_is_atomic_and_names_the_bad_line(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        saved = _save(live_server.url, world["agent"], name="Household", lines=LINES)
        (refused,) = _mcp_call(
            live_server.url,
            world["agent"],
            [
                (
                    "save_budget",
                    {
                        "budget": saved["id"],
                        "lines": [
                            {"category": "expenses.travel", "amount": "100.00"},
                            {"category": "expenses.nowhere", "amount": "10.00"},
                        ],
                    },
                )
            ],
        )
        assert "line 2 (expenses.nowhere)" in refused["error"]
        detail = world["client"].get(f"/budgets/{saved['id']}").json()
        assert {line["category"] for line in detail["lines"]} == {
            "expenses.dining",
            "expenses.groceries",
            "income.salary",
        }
        # A create whose batch is refused leaves no budget behind.
        (create_refused,) = _mcp_call(
            live_server.url,
            world["agent"],
            [
                (
                    "save_budget",
                    {"name": "Other", "lines": [*LINES, {"category": "assets.checking"}]},
                )
            ],
        )
        assert "line 4 (assets.checking)" in create_refused["error"]
        assert [b["name"] for b in world["client"].get("/budgets").json()] == ["Household"]

    def test_a_read_only_token_is_refused_and_every_call_is_audited(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        (denied,) = _mcp_call(
            live_server.url, world["reader"], [("save_budget", {"name": "Sneaky"})]
        )
        assert "requires scope: write" in denied["error"]
        assert world["client"].get("/budgets").json() == []
        saved = _save(live_server.url, world["agent"], name="Household", lines=LINES)
        assert _change_rows(saved["id"]) == ["budget.create", "budget.lines"]
        with get_sessionmaker()() as session:
            rows = list(
                session.execute(
                    select(AuditLog)
                    .where(AuditLog.action == "mcp.save_budget")
                    .order_by(AuditLog.at)
                ).scalars()
            )
        assert [r.detail["ok"] for r in rows] == [False, True]
        assert rows[0].outcome == "denied"
        assert rows[1].kind == "write" and rows[1].entity_type == "budget"
        assert rows[1].detail["args"]["name"] == "Household"

    def test_a_copy_starts_with_its_source_and_compares_on_past_months(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """#706 polish round: a copy takes its source's starts_on unless one
        is given, so the scenario compares with its source on last month."""
        start = core.add_months(core.month_start(today()), -2)
        source = _save(
            live_server.url,
            world["agent"],
            name="Household",
            starts_on=start.isoformat(),
            lines=LINES,
            activate=True,
        )
        copy = _save(
            live_server.url,
            world["agent"],
            name="Dining cut",
            copy_from="active",
            lines=[{"category": "expenses.dining", "amount": "300.00"}],
        )
        assert copy["starts_on"] == source["starts_on"] == start.isoformat()
        last = _month(core.add_months(core.month_start(today()), -1))
        real, scenario = _mcp_call(
            live_server.url,
            world["reader"],
            [
                ("budget_status", {"period": last}),
                ("budget_status", {"budget": "Dining cut", "period": last}),
            ],
        )
        assert real["totals"]["expense"]["budget"] == "1050.00"
        assert scenario["totals"]["expense"]["budget"] == "900.00"
        dining = {r["category"]: r for r in scenario["lines"]}["expenses.dining"]
        assert dining["budget"] == "300.00" and dining["actual"] == "200.00"
        # An explicit start still wins.
        later = _save(
            live_server.url,
            world["agent"],
            name="From now",
            copy_from="active",
            starts_on=core.month_start(today()).isoformat(),
        )
        assert later["starts_on"] == core.month_start(today()).isoformat()

    def test_a_dated_edit_is_confirmed_in_the_answer(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """#706 polish round: changes says what each line now is and from
        when, so "dining is 110.00 from next month" needs no second call."""
        this_month = core.month_start(today())
        saved = _save(
            live_server.url,
            world["agent"],
            name="Household",
            lines=[*LINES, {"category": "expenses.dining.coffee", "amount": "10.00"}],
            activate=True,
        )
        assert [c["action"] for c in saved["changes"]] == ["added"] * 4
        nxt = core.add_months(this_month, 1).isoformat()
        edited = _save(
            live_server.url,
            world["agent"],
            budget="active",
            lines=[
                {"category": "expenses.dining", "amount": "110", "effective_from": nxt},
                {"category": "expenses.dining.coffee", "remove": True},
            ],
        )
        assert edited["lines_changed"] == 2
        assert edited["changes"] == [
            {
                "category": "expenses.dining",
                "period": "monthly",
                "amount": "110.00",
                "effective_from": nxt,
                "action": "changed",
            },
            {
                "category": "expenses.dining.coffee",
                "period": "monthly",
                "effective_from": this_month.isoformat(),
                "action": "removed",
            },
        ]
        assert "changes_omitted" not in edited
        (withheld,) = _mcp_call(
            live_server.url,
            world["agent"],
            [
                (
                    "save_budget",
                    {
                        "budget": "active",
                        "lines": [{"category": "expenses.groceries", "amount": "610"}],
                        "withhold": ["amount"],
                    },
                )
            ],
        )
        assert "amount" not in withheld["changes"][0]
        assert withheld["changes"][0]["action"] == "changed"

    def test_restoring_into_a_taken_name_is_refused_until_renamed(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """#706 polish round: names are unique among unarchived budgets, so
        an archived budget's name may be reused; restoring it then is
        refused, naming the name, until it is renamed (in the same call)."""
        old = _save(live_server.url, world["agent"], name="Home", lines=LINES)
        _save(live_server.url, world["agent"], budget=old["id"], archive=True)
        reused = _save(live_server.url, world["agent"], name="Home", lines=LINES)
        assert reused["id"] != old["id"]
        (refused,) = _mcp_call(
            live_server.url,
            world["agent"],
            [("save_budget", {"budget": old["id"], "archive": False})],
        )
        assert "cannot restore: the name 'Home' is taken" in refused["error"]
        assert "rename this one first" in refused["error"]
        restored = _save(
            live_server.url, world["agent"], budget=old["id"], archive=False, name="Home 2025"
        )
        assert restored["state"] == "scenario" and restored["name"] == "Home 2025"
        (listing,) = _mcp_call(live_server.url, world["reader"], [("list_budgets", {})])
        assert sorted(b["name"] for b in listing["budgets"]) == ["Home", "Home 2025"]

    def test_unknown_names_and_categories_say_what_exists(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _save(live_server.url, world["agent"], name="Household budget", lines=LINES)
        _save(live_server.url, world["agent"], name="Demo budget")
        bad_line = [{"category": "expenses.insurance.renters", "amount": "5.00"}]
        calls: list[tuple[str, dict[str, Any]]] = [
            ("save_budget", {"budget": "Household", "activate": True}),
            ("budget_status", {"budget": "Household"}),
            ("save_budget", {"budget": "Household budget", "lines": bad_line}),
            ("budget_status", {"budget": "Household", "withhold": ["description"]}),
        ]
        named, status, category, quiet = _mcp_call(live_server.url, world["agent"], calls)
        listed = "no budget is named 'Household'; the budgets are 'Demo budget', 'Household budget'"
        assert listed in named["error"] and listed in status["error"]
        assert (
            "line 1 (expenses.insurance.renters): 'expenses.insurance.renters' is not a "
            "category: list_categories"
        ) in category["error"]
        assert "account path" not in category["error"]
        # A budget's name is the user's text: withheld, the names stay out.
        assert "list_budgets lists them" in quiet["error"]
        assert "Demo budget" not in quiet["error"]


class TestStatus:
    def test_three_tiers_with_the_budget_widget(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        saved = _save(live_server.url, world["agent"], name="Household", lines=LINES, activate=True)
        raw = _mcp_raw(live_server.url, world["reader"], "budget_status", {})
        assert not raw.is_error
        headline = raw.content[0].text
        label = today().strftime("%Y-%m")
        # dining 520.00 (over 450.00) + groceries 90.00 of 1050.00.
        assert headline.startswith(f"{label}: 610.00 of 1050.00 spent"), headline
        assert "1 line over" in headline
        assert raw.meta == {"ui": {"resourceUri": "ui://purser/budget"}}
        data = raw.structured_content
        assert data["budget"] == {"id": saved["id"], "name": "Household", "is_active": True}
        assert data["view"] == "month" and data["paced"] is True
        assert data["lines"][0]["category"] == "expenses.dining"  # over first
        assert data["lines"][0]["state"] == "over"
        assert data["totals"]["expense"]["budget"] == "1050.00"
        assert data["totals"]["net"] == {"budget": "1450.00", "actual": "1890.00"}
        income = {r["category"]: r for r in data["lines"]}["income.salary"]
        assert income["kind"] == "income" and income["actual"] == "2500.00"
        assert data["unbudgeted"]["total"] == "40.00"  # travel has no line
        assert data["status_uri"] == f"purser://budget-status/{saved['id']}/{label}"
        assert data["history_uri"] == f"purser://budget-history/{saved['id']}/12m"
        assert data["truncated"] is False
        assert _size(data) < BUDGET
        # Compact rows (#706 polish round): the over line carries its pace
        # and year to date, an on-track line only how it is doing.
        assert {"vs_expected", "ytd_variance"} <= set(data["lines"][0])
        groceries = {r["category"]: r for r in data["lines"]}["expenses.groceries"]
        assert set(groceries) == {"category", "budget", "actual", "left", "state"}
        assert "warnings" not in data and "warning_count" not in data  # none to report

    def test_the_walkthrough_budget_answers_every_line_inline(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """#706 polish round: the walkthrough's seven lines (salary, five
        spending lines with a coffee sub-allocation, a yearly insurance
        line) all fit inline; before, the answer showed two of six."""
        c = world["client"]
        _categories(c, "expenses.housing", "expenses.utilities", "expenses.insurance")
        lines = [
            {"category": "income.salary", "amount": "4800.00"},
            {"category": "expenses.housing", "amount": "1850.00"},
            {"category": "expenses.groceries", "amount": "350.00"},
            {"category": "expenses.utilities", "amount": "120.00"},
            {"category": "expenses.dining", "amount": "90.00"},
            {"category": "expenses.dining.coffee", "amount": "10.00"},
            {"category": "expenses.insurance", "amount": "1200.00", "period": "yearly"},
        ]
        saved = _save(
            live_server.url,
            world["agent"],
            name="Household budget",
            starts_on=core.add_months(core.month_start(today()), -2).isoformat(),
            lines=lines,
            activate=True,
        )
        last = _month(core.add_months(core.month_start(today()), -1))
        now, before = _mcp_call(
            live_server.url,
            world["reader"],
            [("budget_status", {}), ("budget_status", {"period": last})],
        )
        for data in (now, before):
            assert data["truncated"] is False, data
            assert len(data["lines"]) == 6 and len(data["yearly_lines"]) == 1
            assert _size(data) <= BUDGET
            rows = {r["category"]: r for r in data["lines"]}
            assert rows["expenses.dining.coffee"]["parent"] == "expenses.dining"
            assert rows["income.salary"]["kind"] == "income"
        # A view the budget starts inside says so once (budget.starts_on);
        # lines that cover everything since carry no span of their own.
        starts = core.add_months(core.month_start(today()), -2)
        (ranged,) = _mcp_call(
            live_server.url,
            world["reader"],
            [
                (
                    "budget_status",
                    {
                        "start": core.add_months(starts, -1).isoformat(),
                        "end": today().isoformat(),
                    },
                )
            ],
        )
        assert ranged["budget"]["starts_on"] == starts.isoformat()
        # The range view's longer rows pass the shared 1900 with seven lines;
        # the rows' own ceiling (#738) keeps every one inline.
        assert ranged["truncated"] is False
        assert len(ranged["lines"]) + len(ranged["yearly_lines"]) == 7
        assert _size(ranged) <= STATUS
        assert not any("covered_from" in r for r in ranged["lines"])
        assert now["budget"].get("starts_on") is None  # the month view starts after it
        # Over first; its detail rides along only while the cap allows, and
        # seven compact lines leave no room for it here (status_uri has it).
        assert now["lines"][0]["category"] == "expenses.dining"
        assert now["lines"][0]["state"] == "over"
        rest = c.get(f"/budgets/{saved['id']}/status").json()
        for side in ("income", "expense"):
            for key in ("budget", "actual"):
                assert now["totals"][side][key] == rest["totals"][side][key]
        assert now["yearly_totals"] == {
            "expense": {
                "budget": "1200.00",
                "actual": "0.00",
                "left": "1200.00",
                "days_remaining": rest["yearly_totals"]["expense"]["days_remaining"],
            }
        }

    def test_twenty_lines_are_whole_in_one_answer(
        self, world: dict[str, Any], live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#738. A typical twenty-line budget in compact rows measures about
        3200 characters, and budget_status lists its rows up to STATUS_CHARS:
        every line is inline and the totals are the sums of the rows. The
        detail an over row can carry is still added within the shared 1900
        (guardrail 6's target), so it stays behind status_uri here. Fitted
        to the shared cap instead, the answer lists the over lines first and
        as many more as fit, says it truncated, and its totals and counts
        stay whole."""
        from purser.mcp import tools_budgets

        assert tools_budgets.STATUS_CHARS == STATUS
        c = world["client"]
        first = core.month_start(today())
        lines = [{"category": "income.salary", "amount": "4800.00"}]
        for i, name in enumerate(HOUSEHOLD):
            path = f"expenses.{name}"
            if name not in ("groceries", "dining"):
                _categories(c, path)
            _post(c, path, f"-{40 + i}.15", first)
            lines.append({"category": path, "amount": f"{100 + 10 * i}.00"})
        saved = _save(live_server.url, world["agent"], name="Twenty", lines=lines, activate=True)
        assert saved["line_count"] == 20
        rest = c.get(f"/budgets/{saved['id']}/status").json()
        (whole,) = _mcp_call(live_server.url, world["reader"], [("budget_status", {})])
        assert whole["truncated"] is False and len(whole["lines"]) == 20
        assert 3000 < _size(whole) <= STATUS
        assert whole["counts"] == {"lines": 20, "over": 2, "projected_over": 0, "above_plan": 0}
        assert [r["state"] for r in whole["lines"][:2]] == ["over", "over"]
        # The rows took the room: no over row gained its detail past 1900.
        assert not any({"vs_expected", "ytd_variance"} & set(r) for r in whole["lines"])
        for key in ("budget", "actual"):
            assert whole["totals"]["expense"][key] == rest["totals"]["expense"][key]
        expense = [r for r in whole["lines"] if "kind" not in r]
        assert sum((Decimal(r["budget"]) for r in expense), Decimal(0)) == Decimal(
            whole["totals"]["expense"]["budget"]
        )
        assert sum((Decimal(r["actual"]) for r in expense), Decimal(0)) == Decimal(
            whole["totals"]["expense"]["actual"]
        )

        monkeypatch.setattr(tools_budgets, "STATUS_CHARS", BUDGET)
        (capped,) = _mcp_call(live_server.url, world["reader"], [("budget_status", {})])
        assert _size(capped) <= BUDGET and capped["truncated"] is True
        assert 6 <= len(capped["lines"]) < 20
        assert capped["counts"] == whole["counts"]
        assert [r["state"] for r in capped["lines"][:2]] == ["over", "over"]
        assert capped["totals"] == whole["totals"]

    def test_budget_by_name_and_views(self, world: dict[str, Any], live_server: LiveServer) -> None:
        _save(live_server.url, world["agent"], name="Household", lines=LINES)
        start = core.month_start(today())
        year, ranged, named, missing = _mcp_call(
            live_server.url,
            world["reader"],
            [
                ("budget_status", {"budget": "Household", "period": str(today().year)}),
                (
                    "budget_status",
                    {
                        "budget": "household",
                        "start": start.isoformat(),
                        "end": today().isoformat(),
                        "category": "expenses",
                    },
                ),
                ("budget_status", {"budget": "Household", "period": "2026-13"}),
                ("budget_status", {}),
            ],
        )
        assert year["view"] == "year" and all("period" in r for r in year["lines"])
        assert ranged["view"] == "range" and ranged["prorated"] is True
        assert ranged["paced"] is False and ranged["category"] == "expenses"
        assert {r["category"] for r in ranged["lines"]} == {
            "expenses.dining",
            "expenses.groceries",
        }
        assert ranged["status_uri"].endswith(f"/{start.isoformat()}_{today().isoformat()}/expenses")
        assert "period must look like" in named["error"]
        assert "no budget is active" in missing["error"]

    def test_a_hundred_lines_stay_inside_the_response_budget(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        c = world["client"]
        first = core.month_start(today())
        lines = []
        for i in range(120):
            path = f"expenses.bulk_{i:03d}"
            resp = c.post(
                "/categories",
                json={"name": f"Bulk {i}", "type": "category_expense", "path": path},
            )
            assert resp.status_code == 201, resp.text
            _post(c, path, f"-{10 + i}.00", first)
            _post(c, path, f"-{20 + i}.00", core.add_months(first, -1))
            # Every seventh line is over its target.
            lines.append({"category": path, "amount": f"{5 if i % 7 == 0 else 200 + i}.00"})
        saved = _save(
            live_server.url, world["agent"], name="Big", lines=lines + LINES, activate=True
        )
        assert saved["line_count"] == 123
        (status,) = _mcp_call(
            live_server.url,
            world["reader"],
            [("budget_status", {})],
        )
        assert _size(status) <= STATUS  # the rows' ceiling (#738), however long the budget
        assert status["truncated"] is True
        assert status["counts"] == {"lines": 123, "over": 19, "projected_over": 0, "above_plan": 0}
        shown = status["lines"]
        states = [r["state"] for r in shown]
        assert len(shown) > 8 and states[0] == "over"
        # Over lines first: none follows a line that is not over.
        assert states == sorted(states, key=lambda state: state != "over")
        full = c.get(f"/budgets/{saved['id']}/status").json()
        assert status["totals"]["expense"]["budget"] == full["totals"]["expense"]["budget"]
        assert status["totals"]["expense"]["actual"] == full["totals"]["expense"]["actual"]
        expected = sum(
            (Decimal(r["budget"]) for r in full["lines"] if r["kind"] == "expense"), Decimal(0)
        )
        assert Decimal(status["totals"]["expense"]["budget"]) == expected
        # The largest overage leads.
        overages = sorted(
            (Decimal(r["actual"]) - Decimal(r["budget"]) for r in full["lines"]), reverse=True
        )
        lead = shown[0]
        assert Decimal(lead["actual"]) - Decimal(lead["budget"]) == overages[0]

        (suggest,) = _mcp_call(
            live_server.url, world["reader"], [("suggest_budget", {"lookback_months": 3})]
        )
        assert _size(suggest) <= BUDGET and suggest["truncated"] is True
        assert suggest["count"] > 120 and suggest["rows"]
        assert suggest["omitted"] > 0
        assert len(suggest["rows"]) + suggest["omitted"] <= suggest["count"]
        (table,) = _mcp_call(
            live_server.url, world["reader"], [("read_series", {"uri": suggest["table_uri"]})]
        )
        total_of = {r["category"]: Decimal(r["total"]) for r in table["rows"]}
        totals = [total_of[r["category"]] for r in suggest["rows"]]
        assert totals == sorted(totals, reverse=True)  # all spending here: largest first

        # The create's change echo is capped too, with a count.
        assert len(saved["changes"]) + saved["changes_omitted"] == 123
        assert _size(saved) <= BUDGET

        (listing,) = _mcp_call(live_server.url, world["reader"], [("list_budgets", {})])
        assert listing["budgets"][0]["line_count"] == 123


class TestSuggest:
    def test_facts_and_suggestions(self, world: dict[str, Any], live_server: LiveServer) -> None:
        (out,) = _mcp_call(
            live_server.url, world["reader"], [("suggest_budget", {"lookback_months": 3})]
        )
        assert out["months"] == 2
        rows = {r["category"]: r for r in out["rows"]}
        groceries = rows["expenses.groceries"]
        assert groceries["median"] == "300.00" and groceries["months_active"] == 2
        assert groceries["suggested"] == {
            "period": "monthly",
            "amount": "300.00",
            "basis": "median_month",
        }
        assert rows["expenses"]["rollup"] is True
        assert rows["income.salary"]["kind"] == "income"
        assert out["table_uri"] == "purser://budget-suggestions/3m"
        assert out["truncated"] is False
        (refused,) = _mcp_call(
            live_server.url, world["reader"], [("suggest_budget", {"lookback_months": 2})]
        )
        assert "lookback_months must be 3..36" in refused["error"]

    def test_inline_rows_list_spending_first_without_a_rollup_equal_to_its_child(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """#706 polish round: income (salary its only source) is not listed
        beside income.salary; spending comes before income, largest first;
        omitted counts what was left out for space."""
        (out,) = _mcp_call(
            live_server.url, world["reader"], [("suggest_budget", {"lookback_months": 3})]
        )
        listed = [r["category"] for r in out["rows"]]
        assert listed == ["expenses", "expenses.groceries", "expenses.dining", "income.salary"]
        assert out["count"] == 5 and out["omitted"] == 0 and out["truncated"] is False
        assert set(out["rows"][1]) == {"category", "months_active", "median", "suggested"}
        (table,) = _mcp_call(
            live_server.url, world["reader"], [("read_series", {"uri": out["table_uri"]})]
        )
        assert "income" in {r["category"] for r in table["rows"]}


class TestResources:
    def test_the_tables_are_readable_through_read_series(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        saved = _save(live_server.url, world["agent"], name="Household", lines=LINES, activate=True)
        status, suggest = _mcp_call(
            live_server.url,
            world["reader"],
            [("budget_status", {}), ("suggest_budget", {"category": "expenses"})],
        )
        assert suggest["table_uri"] == "purser://budget-suggestions/12m/expenses"
        bodies = _mcp_call(
            live_server.url,
            world["reader"],
            [
                ("read_series", {"uri": status["status_uri"]}),
                ("read_series", {"uri": status["history_uri"]}),
                ("read_series", {"uri": suggest["table_uri"]}),
            ],
        )
        full_status, history, table = bodies
        rest = world["client"].get(f"/budgets/{saved['id']}/status").json()
        assert full_status["totals"] == rest["totals"]
        assert [r["category"] for r in full_status["lines"]] == [
            r["category"] for r in rest["lines"]
        ]
        assert full_status["lines"][0]["ytd"] is not None  # the complete row
        assert len(history["months"]) == 12 and history["months"][-1]["partial"] is True
        assert table["category"] == "expenses"
        assert all(r["category"].startswith("expenses") for r in table["rows"])

        (bad,) = _mcp_call(
            live_server.url,
            world["reader"],
            [("read_series", {"uri": f"purser://budget-history/{saved['id']}/0m"})],
        )
        assert "months must be 1..60" in bad["error"]

    def test_withholding_keeps_actuals_and_totals(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        _save(
            live_server.url,
            world["agent"],
            name="Household",
            notes="synthetic note",
            lines=LINES,
            activate=True,
        )
        status, listing = _mcp_call(
            live_server.url,
            world["reader"],
            [
                ("budget_status", {"withhold": ["amount", "description"]}),
                ("list_budgets", {"withhold": ["description"]}),
            ],
        )
        assert status["withheld"] == ["amount", "description"]
        assert "name" not in status["budget"]
        for row in status["lines"]:
            assert "budget" not in row and "left" not in row and "actual" in row
        assert status["totals"]["expense"]["budget"] == "1050.00"
        assert listing["withheld"] == ["description"]
        assert "name" not in listing["budgets"][0] and "notes" not in listing["budgets"][0]
        body = json.loads(
            _mcp_raw(
                live_server.url,
                world["reader"],
                "read_series",
                {"uri": status["status_uri"], "withhold": ["amount"]},
            )
            .content[0]
            .text
        )
        assert all("budget" not in r and "actual" in r for r in body["lines"])
        assert body["totals"]["expense"]["budget"] == "1050.00"
