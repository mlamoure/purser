# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""What an agent reads and writes by tag (issue #1728, decision 516).

Synthetic data only, dated from the pinned clock; money as Decimal strings.
"""

import json
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from purser import db, rules
from purser.mcp import tools_analytics
from tests import test_mcp
from tests.conftest import today
from tests.test_attention import _connect
from tests.test_mcp import live_server  # noqa: F401
from tests.test_memos import CHECKING, DINING, GROCERIES, _ok, _row, _token, seeded  # noqa: F401
from tests.test_review import _feed_row
from tests.test_spending_tags import SALARY, Month, _spent, _window, month  # noqa: F401
from tests.test_tags import _line, _put, _tag


@pytest.fixture
def agent(seeded: TestClient, live_server: test_mcp.LiveServer) -> Any:
    token = _token(seeded, ["read", "write"])

    def call(tool: str, **args: Any) -> Any:
        (answer,) = test_mcp._mcp_call(live_server.url, token, [(tool, args)])
        return answer

    return call


def _rows(answer: dict[str, Any]) -> dict[str, tuple[str, int]]:
    return {r["key"]: (r["total"], r["transactions"]) for r in answer["rows"]}


class TestSpendingSummary:
    def test_what_one_tag_cost(self, month: Month, agent: Any) -> None:
        """Screen 10: the total, the income and the categories of one tag,
        over all dates when none are given."""
        answer = agent("spending_summary", tag="maine")
        assert answer["filter"]["tag"] == "Maine"
        assert (answer["grand_total"], answer["transactions"]) == ("135.00", 4)
        assert (answer["income"], answer["left_over"]) == ("1000.00", "865.00")
        assert _rows(answer) == {GROCERIES: ("90.00", 2), DINING: ("45.00", 2)}
        assert "no_tag" not in answer and "overlap" not in answer

    def test_the_tags_side_by_side(self, month: Month, agent: Any) -> None:
        answer = agent("spending_summary", group_by="tag", **_window())
        assert _rows(answer) == {"Maine": ("135.00", 4), "Work expense": ("75.00", 2)}
        assert answer["no_tag"]["total"] == "225.00"
        assert answer["overlap"] == {"transactions": 1, "most_tags": 2, "total": "40.00"}
        assert answer["grand_total"] == "395.00"  # 135 + 75 + 225 - 40

    def test_this_year_against_last(self, seeded: TestClient, agent: Any) -> None:
        """Screen 10: the same dates a year earlier, by category, with what
        was spent only then."""
        client = seeded
        _ok(
            client.post(
                "/categories", json={"name": "Salary", "type": "category_income", "path": SALARY}
            )
        )
        _tag(client, "Lake house")
        now = today()
        before = now.replace(year=now.year - 1, day=min(now.day, 28))
        for amount, category, day in (
            ("-30.00", GROCERIES, now),
            ("400.00", SALARY, now),
            ("-20.00", GROCERIES, before),
            ("-15.00", DINING, before),
            ("300.00", SALARY, before),
        ):
            _spent(client, amount, category, "Lake house", date=day.isoformat())
        _spent(client, "-500.00", GROCERIES, date=now.isoformat())

        answer = agent(
            "spending_summary", tag="Lake house", period="this-year", baseline="last_year"
        )
        assert answer["filter"]["start"] == f"{now.year}-01-01"
        assert answer["filter"]["end"] == now.isoformat()
        assert (answer["grand_total"], answer["income"], answer["left_over"]) == (
            "30.00",
            "400.00",
            "370.00",
        )
        was = answer["previous"]
        assert was["start"] == f"{now.year - 1}-01-01"
        assert (was["grand_total"], was["income"], was["left_over"]) == (
            "35.00",
            "300.00",
            "265.00",
        )
        changes = {r["key"]: (r["total"], r["previous"], r["change"]) for r in answer["rows"]}
        assert changes == {
            GROCERIES: ("30.00", "20.00", "10.00"),
            DINING: ("0.00", "15.00", "-15.00"),
        }

    def test_a_month_against_its_usual(self, month: Month, agent: Any) -> None:
        """The usual-month comparison is one tag's too."""
        period = _window()["start"][:7]
        answer = agent("spending_summary", tag="Maine", period=period, baseline="avg_3mo")
        assert answer["grand_total"] == "135.00"
        assert answer["filter"]["tag"] == "Maine"

    def test_a_period_is_honoured(self, month: Month, agent: Any) -> None:
        window = _window()
        by_dates = agent("spending_summary", **window)
        by_month = agent("spending_summary", period=window["start"][:7])
        assert by_month["rows"] == by_dates["rows"]
        assert by_month["grand_total"] == by_dates["grand_total"]

    @pytest.mark.parametrize(
        ("args", "said"),
        [
            ({"tag": "Mane"}, "There is no tag named “Mane”. The nearest: “Maine”."),
            ({"period": "2026-07", "start": "2026-07-01"}, "not both"),
            ({"period": "lately"}, "period is YYYY-MM, YYYY or this-month"),
            ({"period": "2026-13"}, "period is YYYY-MM"),
            ({"baseline": "last_year"}, "needs period"),
            ({"baseline": "last_year", "period": "2026", "group_by": "month"}, "nothing to"),
            ({"baseline": "avg_3mo", "period": "2026-07", "group_by": "tag"}, "last_year"),
        ],
    )
    def test_refusals(self, month: Month, agent: Any, args: dict[str, str], said: str) -> None:
        assert said in agent("spending_summary", **args)["error"]

    def test_many_tags_stay_inside_the_bound(self, seeded: TestClient, agent: Any) -> None:
        for n in range(25):
            name = f"A reimbursable project with a rather long name {n}"
            _tag(seeded, name)
            _spent(seeded, f"-{n + 1}.00", GROCERIES, name)
        answer = agent("spending_summary", group_by="tag", **_window())
        assert len(json.dumps(answer)) <= 1900
        assert answer["truncated"] is True
        assert answer["rows"][0]["total"] == "25.00"
        assert answer["grand_total"] == "325.00"


def test_periods_and_the_year_before() -> None:
    from purser.ledger import report_period, year_before

    day = date(2028, 2, 29)
    assert report_period("this-month", day) == (date(2028, 2, 1), day)
    assert report_period("last-month", date(2028, 1, 5)) == (date(2027, 12, 1), date(2027, 12, 31))
    assert report_period("this-quarter", date(2028, 5, 9)) == (date(2028, 4, 1), date(2028, 5, 9))
    assert report_period("this-year", day) == (date(2028, 1, 1), day)
    assert report_period("last-12-months", day) == (date(2027, 3, 1), day)
    assert report_period("2027", day) == (date(2027, 1, 1), date(2027, 12, 31))
    assert report_period("2028-02", day) == (date(2028, 2, 1), day)
    assert year_before(date(2028, 1, 1), day) == (date(2027, 1, 1), date(2027, 2, 28))
    # A whole February stays whole in a leap year.
    assert year_before(date(2029, 2, 1), date(2029, 2, 28)) == (date(2028, 2, 1), day)
    assert year_before(date(2029, 3, 3), date(2029, 3, 9)) == (date(2028, 3, 3), date(2028, 3, 9))


class TestAgainstLastYear:
    @pytest.mark.parametrize("by", ["category", "payee"])
    def test_last_years_largest_is_listed(self, seeded: TestClient, agent: Any, by: str) -> None:
        """What was the largest last year and is nothing this year is the
        largest change, however many groups this year has."""
        _tag(seeded, "Lake house")
        before = today().replace(year=today().year - 1, day=min(today().day, 28))
        small = {"category": GROCERIES, "tags": ["Lake house"]}
        for n in range(22):
            extra: dict[str, Any] = {"payee": f"Example {n:02}"}
            if by == "category":
                extra = {"category": f"expenses.small_item_{n:02}"}
                named = {"name": f"Small {n}", "type": "category_expense"}
                _ok(seeded.post("/categories", json={**named, "path": extra["category"]}))
            amount = f"-{n + 1}.00"
            _row(seeded, **{**small, **extra}, amount=amount, date=today().isoformat())
        roof = {"category": DINING, "payee": "Example Roofer", "tags": ["Lake house"]}
        _row(seeded, **roof, amount="-8000.00", date=before.isoformat())
        got = agent(
            "spending_summary",
            group_by=by,
            tag="Lake house",
            period="this-year",
            baseline="last_year",
        )
        assert got["previous"]["grand_total"] == "8000.00" and got["truncated"] is True
        assert len(got["rows"]) <= 20  # of 23 groups
        assert got["rows"][0] == {
            "key": DINING if by == "category" else "Example Roofer",
            "total": "0.00",
            "share_pct": 0,
            "transactions": 0,
            "previous": "8000.00",
            "change": "-8000.00",
        }
        # Then this year's, the largest first.
        assert [r["total"] for r in got["rows"][1:4]] == ["22.00", "21.00", "20.00"]


class TestTransactionsCarryTheirTags:
    def test_search_and_detail(self, month: Month, agent: Any) -> None:
        _client, rows = month
        listed = agent("search_transactions", tag="work EXPENSE")
        found = {i["id"]: (i.get("tags"), i.get("line_tags")) for i in listed["items"]}
        assert found == {
            rows["both"]: (["Maine", "Work expense"], None),
            rows["split"]: (None, ["Work expense"]),
        }
        assert listed["total"] == 2

        split = agent("get_transaction", transaction_id=rows["split"])
        assert "tags" not in split
        assert [line.get("tags") for line in split["split"]["lines"]] == [["Work expense"], None]
        both = agent("get_transaction", transaction_id=rows["both"])
        assert both["tags"] == ["Maine", "Work expense"]

        plain = agent("search_transactions", q="amount:200")["items"]
        assert [i["id"] for i in plain] == [rows["untagged"]]
        assert not {"tags", "line_tags"} & set(plain[0])

    def test_by_search_words(self, month: Month, agent: Any) -> None:
        """Screen 10: `tag:"work expense" amount:>100`, as written."""
        client, rows = month
        big = _spent(client, "-150.00", GROCERIES, "Work expense")
        found = agent("search_transactions", q='tag:"work expense" amount:>100')["items"]
        assert [i["id"] for i in found] == [big]
        without = agent("search_transactions", q="-tag:maine -tag:work-expense")["items"]
        assert rows["untagged"] in {i["id"] for i in without}
        assert not {rows["both"], rows["split"], big} & {i["id"] for i in without}

    def test_what_waits_for_a_decision(self, seeded: TestClient, agent: Any) -> None:
        _tag(seeded, "Maine")
        _ok(
            seeded.post(
                "/categories",
                json={
                    "name": "Uncategorized",
                    "type": "category_expense",
                    "path": "expenses.uncategorized",
                },
            )
        )
        with db.get_sessionmaker()() as session:
            row = _feed_row(session, amount="-42.10", account=CHECKING, payee="Example Shop")
            session.commit()
        bank = str(row)
        late = _row(
            seeded, "expected", amount="-42.10", date=(today() - timedelta(days=3)).isoformat()
        )
        for tx in (bank, late):
            _ok(_put(seeded, tx, "Maine"))

        def tags_of(found: list[dict[str, Any]], tx: str, key: str = "transaction_id") -> Any:
            return next(r.get("tags") for r in found if r[key] == tx)

        assert tags_of(agent("review_batch")["rows"], bank, "id") == ["Maine"]
        assert tags_of(agent("list_unmatched")["result"], late) == ["Maine"]
        assert tags_of(agent("list_unmatched", direction="posted")["result"], bank) == ["Maine"]
        near = agent("payment_candidates", transaction_id=late)["rows"]
        assert tags_of(near, bank) == ["Maine"]
        # An entry recorded after its date on a bank's account, with no bank
        # transaction near it.
        _connect(CHECKING)
        entry = _row(
            seeded, "expected", amount="-99.00", date=(today() - timedelta(days=20)).isoformat()
        )
        _ok(_put(seeded, entry, "Maine"))
        groups = {g["key"]: g["items"] for g in agent("needs_attention", limit=10)["groups"]}
        assert tags_of(groups["uncategorized"], bank, "id") == ["Maine"]
        assert tags_of(groups["unmatched_entries"], entry, "id") == ["Maine"]

    def test_no_setting_withholds_them(self, month: Month, agent: Any) -> None:
        client, rows = month
        _ok(client.put(f"/transactions/{rows['both']}/memo", json={"memo": "A private note"}))
        everything = ["payee", "description", "amount", "external_ids"]
        item = agent("search_transactions", q="tag:work-expense tag:maine", withhold=everything)[
            "items"
        ][0]
        assert item["tags"] == ["Maine", "Work expense"] and "memo" not in item
        _tag(client, "Car", description="The blue one")
        listed = agent("list_tags")["result"]
        assert {"name": "Car", "description": "The blue one"}.items() <= listed[-2].items()


class TestListAndCreate:
    def test_the_list(self, month: Month, agent: Any) -> None:
        listed = agent("list_tags")["result"]
        # The groceries, both, refund, pending, income and transfer rows.
        assert [(t["name"], t["transactions"]) for t in listed] == [
            ("Maine", 6),
            ("Work expense", 2),
            ("Unused", 0),
        ]
        assert set(listed[0]) == {"name", "color", "transactions"}

    def test_a_new_tag(self, month: Month, agent: Any) -> None:
        made = agent("create_tag", name=" Lake  house ", description="Rent and repairs")
        assert made == {"name": "Lake house", "description": "Rent and repairs", "color": "green"}
        again = agent("create_tag", name="lake house")
        assert "There is already a tag named “Lake house”." in again["error"]
        assert "is not a tag color" in agent("create_tag", name="Other", color="red")["error"]

    def test_reading_does_not_let_an_agent_write(
        self, month: Month, live_server: test_mcp.LiveServer
    ) -> None:
        client, rows = month
        token = _token(client, ["read"])
        refused = test_mcp._mcp_call(
            live_server.url,
            token,
            [
                ("create_tag", {"name": "Other"}),
                ("set_tags", {"transaction_ids": [rows["both"]], "remove": ["Maine"]}),
            ],
        )
        assert all("write" in answer["error"] for answer in refused)


class TestPuttingTagsOn:
    def test_many_at_once(self, month: Month, agent: Any) -> None:
        """Screen 10: tag what a search found; the transactions keep their
        other tags, and a repeat changes nothing."""
        client, rows = month
        wanted = [rows["untagged"], rows["both"], rows["split"]]
        done = agent("set_tags", transaction_ids=wanted, add=["unused"], remove=["Work expense"])
        assert done == {
            "transactions": 3,
            "changed": 3,
            "added": ["Unused"],
            "removed": ["Work expense"],
        }
        detail = {tx: _ok(client.get(f"/transactions/{tx}")) for tx in wanted}
        names = {tx: [t["name"] for t in d["tags"]] for tx, d in detail.items()}
        assert names == {
            rows["untagged"]: ["Unused"],
            rows["both"]: ["Maine", "Unused"],
            rows["split"]: ["Unused"],
        }
        assert detail[rows["split"]]["line_tags"] == []
        again = agent("set_tags", transaction_ids=wanted, add=["Unused"])
        assert (again["transactions"], again["changed"]) == (3, 0)
        change = _ok(client.get(f"/transactions/{rows['both']}/history"))["changes"][0]
        assert (change["label"], change["channel"]) == ("Tags changed", "mcp")

    def test_a_wrong_name_changes_nothing(self, month: Month, agent: Any) -> None:
        client, rows = month
        refused = agent("set_tags", transaction_ids=[rows["untagged"]], add=["Maine", "Work exp"])
        assert "There is no tag named “Work exp”. The nearest: “Work expense”." in refused["error"]
        assert _ok(client.get(f"/transactions/{rows['untagged']}"))["tags"] == []
        assert len(_ok(client.get("/tags"))) == 3

    def test_refusals(self, month: Month, agent: Any) -> None:
        _client, rows = month
        gone = "00000000-0000-4000-8000-000000000000"
        for args, said in (
            ({"transaction_ids": [], "add": ["Maine"]}, "at least one transaction"),
            ({"transaction_ids": [rows["both"]]}, "give add or remove"),
            ({"transaction_ids": [rows["both"], gone], "remove": ["Maine"]}, f"{gone} not found"),
            ({"transaction_ids": [gone] * 501, "add": ["Maine"]}, "at most 500"),
        ):
            assert said in agent("set_tags", **args)["error"]
        assert agent("get_transaction", transaction_id=rows["both"])["tags"][0] == "Maine"

    def test_a_row_voided_while_pending_is_skipped(self, month: Month, agent: Any) -> None:
        client, rows = month
        _ok(client.post(f"/transactions/{rows['pending']}/void", json={}))
        done = agent("set_tags", transaction_ids=[rows["pending"], rows["untagged"]], add=["Maine"])
        assert (done["transactions"], done["changed"]) == (1, 1)
        assert done["not_live"] == [rows["pending"]]

    def test_on_a_new_transaction(self, month: Month, agent: Any) -> None:
        client, _rows = month
        new = {
            "account": CHECKING,
            "category": DINING,
            "amount": "-9.00",
            "date_": today().isoformat(),
        }
        made = agent("create_transaction", **new, tags=["maine"])
        assert agent("get_transaction", transaction_id=made["id"])["tags"] == ["Maine"]
        before = _ok(client.get("/transactions"))["total"]
        assert "no tag named" in agent("create_transaction", **new, tags=["Mane"])["error"]
        assert _ok(client.get("/transactions"))["total"] == before

    def test_on_the_lines_of_a_split(self, month: Month, agent: Any) -> None:
        _client, rows = month
        tx = rows["untagged"]
        lines = [
            _line(GROCERIES, "-150.00", tags=["Maine"]),
            _line(DINING, "-50.00", tags=["Work expense", "maine"]),
        ]
        preview = agent("split_transaction", transaction_id=tx, lines=lines, dry_run=True)
        assert preview["lines"][1]["tags"] == ["Maine", "Work expense"]
        done = agent("split_transaction", transaction_id=tx, lines=lines)
        assert [line["tags"] for line in done["lines"]] == [["Maine"], ["Maine", "Work expense"]]
        # Left out, a line keeps its tags; an empty list removes them.
        kept = agent(
            "split_transaction",
            transaction_id=tx,
            lines=[_line(GROCERIES, "-140.00"), _line(DINING, "-60.00", tags=[])],
        )
        assert [line.get("tags") for line in kept["lines"]] == [["Maine"], None]
        wrong = [_line(GROCERIES, "-140.00", tags=["Mane"]), _line(DINING, "-60.00")]
        refused = agent("split_transaction", transaction_id=tx, lines=wrong)
        assert "There is no tag named “Mane”" in refused["error"]
        text = [_line(GROCERIES, "-140.00", tags="Maine"), _line(DINING, "-60.00")]
        refused = agent("split_transaction", transaction_id=tx, lines=text)
        assert "tags is a list" in refused["error"]


def test_only_the_largest_rows_reach_the_size_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fit measures the whole answer for each row it drops, so it gets 20
    rows at most, however many groups two years have."""
    monkeypatch.setattr(tools_analytics, "_SPENDING_REPORT_CHARS", 10**9)
    now = [
        {"key": f"Example {n}", "total": Decimal(n), "share_pct": 0, "transaction_count": 1}
        | {"previous": Decimal(0), "change": Decimal(n)}
        for n in range(1, 31)
    ]
    roof = {"key": "Example Roofer", "total": Decimal(8000)}
    answer = tools_analytics._spending_report(
        {
            "groups": now,
            "previous": {"groups": [roof], "grand_total": Decimal(8000)},
            "grand_total": Decimal(465),
            "transaction_count": None,
            "truncated": False,
            "no_tag": None,
            "overlap": None,
            "balance_adjustments": None,
        },
        group_by="payee",
        filters={"start": "2026-01-01", "end": "2026-12-31", "category": None},
        name=None,
        income=None,
        income_before=None,
        earlier=(date(2025, 1, 1), date(2025, 12, 31)),
    ).structuredContent
    assert answer is not None and answer["truncated"] is True
    assert [r["key"] for r in answer["rows"]] == [
        "Example Roofer",
        *(f"Example {n}" for n in range(30, 11, -1)),
    ]


class TestSchedulesAndRules:
    """Tags on what is still to come (issue #1728)."""

    @pytest.fixture
    def maine(self, seeded: TestClient) -> TestClient:
        for name in ("Maine", "Work expense"):
            _tag(seeded, name)
        return seeded

    def _bill(self, agent: Any, **extra: Any) -> Any:
        bill = {
            "account": CHECKING,
            "amount": "-60.00",
            "amount_from": "fixed",
            "rrule": "FREQ=MONTHLY",
            "dtstart": today().isoformat(),
            "payee": "Example Gym",
            **({} if "lines" in extra else {"category": GROCERIES}),
        }
        return agent("create_schedule", **bill, **extra)

    def test_a_schedule_and_its_lines(self, maine: TestClient, agent: Any) -> None:
        made = self._bill(
            agent,
            tags=["maine"],
            lines=[
                {"category": GROCERIES, "amount": "-40.00", "tags": ["Work expense"]},
                {"category": DINING, "amount": "-20.00"},
            ],
        )
        assert made["tags"] == ["Maine"]
        (read,) = agent("list_schedules")["result"]
        assert read["tags"] == ["Maine"]
        assert [line.get("tags") for line in read["lines"]] == [["Work expense"], None]
        sid = made["id"]
        changed = agent("update_schedule", schedule_id=sid, tags=["Work expense"])
        assert changed["tags"] == ["Work expense"]
        agent("update_schedule", schedule_id=sid, memo="Family plan")
        assert agent("list_schedules")["result"][0]["tags"] == ["Work expense"]
        agent("update_schedule", schedule_id=sid, tags=[])
        assert "tags" not in agent("list_schedules")["result"][0]
        refused = self._bill(agent, tags=["Mane"])
        assert "There is no tag named “Mane”" in str(refused)

    def test_a_proposed_schedule_and_a_proposed_change(self, maine: TestClient, agent: Any) -> None:
        self._bill(agent, tags=["Maine"], propose=True)
        (card,) = _ok(maine.get("/suggestions"))
        assert card["draft"]["tags"] == ["Maine"]
        accept = {"decision": "accept"}
        edited = {"decision": "edit_then_accept", "edits": {"tags": ["maine", "Work expense"]}}
        made = _ok(maine.post(f"/suggestions/{card['id']}/decide", json=edited))["schedule"]
        assert [t["name"] for t in made["tags"]] == ["Maine", "Work expense"]
        agent("update_schedule", schedule_id=made["id"], tags=["Work expense"], propose=True)
        (card,) = _ok(maine.get("/suggestions"))
        assert [t["name"] for t in _ok(maine.get(f"/schedules/{made['id']}"))["tags"]] == [
            "Maine",
            "Work expense",
        ]
        _ok(maine.post(f"/suggestions/{card['id']}/decide", json=accept))
        after = _ok(maine.get(f"/schedules/{made['id']}"))
        assert [t["name"] for t in after["tags"]] == ["Work expense"]
        assert {t["name"] for i in after["instances"][1:] for t in i["tags"]} == {"Work expense"}

    def test_a_proposed_change_of_the_lines_has_their_tags(
        self, maine: TestClient, agent: Any
    ) -> None:
        lines = [
            {"category": GROCERIES, "amount": "-40.00", "tags": ["maine"]},
            {"category": DINING, "amount": "-20.00"},
        ]
        sid = self._bill(agent, lines=lines)["id"]
        lines[1]["tags"] = ["Work expense"]
        agent("update_schedule", schedule_id=sid, lines=lines, memo="Shared", propose=True)
        (card,) = _ok(maine.get("/suggestions"))
        before = _ok(maine.get(f"/schedules/{sid}"))["lines"]
        assert [[t["name"] for t in x["tags"]] for x in before] == [["Maine"], []]
        _ok(maine.post(f"/suggestions/{card['id']}/decide", json={"decision": "accept"}))
        after = _ok(maine.get(f"/schedules/{sid}"))["lines"]
        assert [[t["name"] for t in x["tags"]] for x in after] == [["Maine"], ["Work expense"]]

    def test_a_rule_that_tags(self, maine: TestClient, agent: Any) -> None:
        for _ in range(2):
            _row(maine, payee="Example Lodge")
        match = {"match_field": "payee", "match_mode": "contains", "match_text": "example lodge"}
        drafted = agent("propose_rule", type="rename", tags=["maine"], **match)
        assert drafted["past_transactions"] == 2 and drafted["state"] == "draft"
        named = agent(
            "propose_rule", type="rename", payee_name="The Lodge", tags=["Maine"], **match
        )
        rules = {r["id"]: r for r in agent("list_rules")["rules"]}
        assert rules[drafted["id"]]["tags"] == ["Maine"]
        assert rules[named["id"]]["tags"] == ["Maine"]
        listed = {t["name"]: t for t in agent("list_tags")["result"]}
        assert listed["Maine"]["rules"] == 2 and "rules" not in listed["Work expense"]
        refused = agent("propose_rule", type="rename", tags=["Mane"], **match)
        assert "There is no tag named “Mane”" in str(refused)

    def test_a_rules_count_stops(
        self, maine: TestClient, agent: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for _ in range(3):
            _row(maine, payee="Example Lodge")
        monkeypatch.setattr(rules, "_HISTORY_BATCH", 1)
        for cap, count in ((2, "at least 2"), (3, 3)):
            monkeypatch.setattr(rules, "_SCAN_CAP", cap)
            made = agent("propose_rule", type="rename", tags=["Maine"])
            assert made["past_transactions"] == count
        assert len(agent("list_rules")["rules"]) == 2


SNAPSHOT = Path(__file__).parent / "fixtures/mcp_tools_snapshot.json"
SHOWN = 1200  # what OpenClaw gives its model of a tool's description (#1957)


@pytest.mark.parametrize(
    ("tool", "said"),
    [
        ("search_transactions", ["tag:maine amount:>100", "Totals by tag come from"]),
        ("list_tags", ["spending_summary(tag=...)", "group_by='tag'"]),
        ("create_schedule", ["list_tags", "takes tags of its own", "stays off"]),
        ("update_schedule", ["list_tags", "[] clears it", "already entered do not"]),
        ("propose_rule", ["list_tags", "past_transactions", "5,000", "set_tags"]),
    ],
)
def test_what_a_tool_says_about_tags_is_where_an_agent_sees_it(tool: str, said: list[str]) -> None:
    """In the tags argument's own description, or near the top of the tool's."""
    described = {t["name"]: t for t in json.loads(SNAPSHOT.read_text())}[tool]
    text, arguments = described["description"], described["inputSchema"]["properties"]
    seen = " ".join((text[:SHOWN] + " " + arguments.get("tags", {}).get("description", "")).split())
    for words in said:
        assert words in seen
    assert not re.search(r"\btags?\b", text[SHOWN:])


def test_write_only_rule(seeded: TestClient, live_server: test_mcp.LiveServer) -> None:
    _tag(seeded, "Trip")
    _row(seeded)
    args = {"type": "rename", "tags": ["Trip"]}
    (answer,) = test_mcp._mcp_call(
        live_server.url, _token(seeded, ["write"]), [("propose_rule", args)]
    )
    assert answer["state"] == "draft"
    assert "past_transactions" not in answer
    assert _ok(seeded.get("/tags"))[0]["rules"] == 1


def test_tag_name_limit(agent: Any) -> None:
    assert (
        "a tag's name is longer than 500 characters" in agent("create_tag", name="x" * 501)["error"]
    )
