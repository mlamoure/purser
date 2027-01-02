# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Spending by tag and one tag's report (issue #1728, decision 515).

Synthetic data only, dated from the pinned clock; money as Decimal strings.
"""

import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import today
from tests.test_memos import CHECKING, DINING, GROCERIES, SAVINGS, _ok, _row, seeded  # noqa: F401
from tests.test_tags import _line, _put, _split, _tag

SALARY = "income.salary"


def _day() -> date:
    """The 15th of the month before this one: inside a complete month."""
    return (today().replace(day=1) - timedelta(days=1)).replace(day=15)


def _window() -> dict[str, str]:
    day = _day()
    return {
        "start": day.replace(day=1).isoformat(),
        "end": (today().replace(day=1) - timedelta(days=1)).isoformat(),
    }


def _spent(client: TestClient, amount: str, category: str, *tags: str, **extra: Any) -> str:
    body = {"amount": amount, "category": category, "date": _day().isoformat()}
    return _row(client, tags=list(tags), **{**body, **extra})


def _cents(answer: Any) -> Any:
    """The answer with each amount in cents: 135.0000 as 135.00."""
    if isinstance(answer, dict):
        return {key: _cents(value) for key, value in answer.items()}
    if isinstance(answer, list):
        return [_cents(value) for value in answer]
    if isinstance(answer, str) and re.fullmatch(r"-?\d+\.\d{4}", answer):
        return answer[:-2]
    return answer


def _summary(client: TestClient, **params: Any) -> dict[str, Any]:
    answer = _cents(_ok(client.get("/spending/summary", params={**_window(), **params})))
    return dict(answer)


def _by_tag(client: TestClient, **params: Any) -> dict[str, Any]:
    return _summary(client, group_by="tag", **params)


def _figures(answer: dict[str, Any]) -> dict[str, tuple[str, int]]:
    return {g["name"]: (g["total"], g["transaction_count"]) for g in answer["groups"]}


def _listed(client: TestClient, **params: Any) -> set[str]:
    page = _ok(client.get("/transactions", params={**_window(), "limit": 200, **params}))
    return {item["id"] for item in page["items"]}


def _adds_up(answer: dict[str, Any]) -> None:
    groups = sum((Decimal(g["total"]) for g in answer["groups"]), Decimal(0))
    rest = Decimal(answer["no_tag"]["total"]) if answer["no_tag"] else Decimal(0)
    again = Decimal(answer["overlap"]["total"]) if answer["overlap"] else Decimal(0)
    assert groups + rest - again == Decimal(answer["grand_total"])


@pytest.fixture
def month(seeded: TestClient) -> tuple[TestClient, dict[str, str]]:
    """One month with each case a tag meets."""
    client = seeded
    _ok(
        client.post(
            "/categories", json={"name": "Salary", "type": "category_income", "path": SALARY}
        )
    )
    for name in ("Maine", "Work expense", "Unused"):
        _tag(client, name)
    rows = {
        "groceries": _spent(client, "-100.00", GROCERIES, "Maine"),
        "both": _spent(client, "-40.00", DINING, "Maine", "Work expense"),
        "split": _spent(client, "-60.00", GROCERIES),
        "refund": _spent(client, "10.00", GROCERIES, "Maine"),
        "voided": _spent(client, "-77.00", GROCERIES, "Maine"),
        "pending": _spent(client, "-5.00", DINING, "Maine", status="pending"),
        "untagged": _spent(client, "-200.00", GROCERIES),
        "income": _spent(client, "1000.00", SALARY, "Maine"),
    }
    rows["split"] = _ok(
        _split(
            client,
            rows["split"],
            _line(GROCERIES, "-35.00", tags=["Work expense"]),
            _line(DINING, "-25.00"),
        )
    )["transaction_id"]
    rows["transfer"] = _ok(
        client.post(
            "/transactions/transfer",
            json={
                "from_account": CHECKING,
                "to_account": SAVINGS,
                "amount": "500.00",
                "date": _day().isoformat(),
                "status": "posted",
                "tags": ["Maine"],
            },
        )
    )["id"]
    _ok(client.post(f"/transactions/{rows['voided']}/void", json={}))
    return client, rows


Month = tuple[TestClient, dict[str, str]]


class TestCompareTags:
    def test_each_tag_has_its_total_and_no_tag_is_the_rest(self, month: Month) -> None:
        client, _ = month
        answer = _by_tag(client)
        # The refund nets, the pending row counts; the transfer, the voided
        # row and the income add nothing; a line's tag covers the line.
        assert _figures(answer) == {"Maine": ("135.00", 4), "Work expense": ("75.00", 2)}
        assert answer["grand_total"] == "395.00" == _summary(client)["grand_total"]
        assert answer["no_tag"]["total"] == "225.00"
        assert [g["share_pct"] for g in answer["groups"]] == [34, 19]
        assert answer["no_tag"]["share_pct"] == 57
        assert (answer["group_count"], answer["truncated"]) == (2, False)
        first = answer["groups"][0]
        assert first["key"] == first["tag"]["id"] and first["tag"]["name"] == "Maine"
        assert first["path"] is None and first["has_children"] is False
        _adds_up(answer)

    def test_it_says_how_many_count_under_two(self, month: Month) -> None:
        client, rows = month
        # A split with a tag on each line has no amount under two tags.
        overlap = {"transaction_count": 1, "most_tags": 2, "total": "40.00"}
        assert _by_tag(client)["overlap"] == overlap
        _ok(_put(client, rows["both"], "Maine", "Work expense", "Unused"))
        answer = _by_tag(client)
        assert answer["overlap"] == {**overlap, "most_tags": 3, "total": "80.00"}
        _adds_up(answer)
        _ok(_put(client, rows["both"], "Maine"))
        assert _by_tag(client)["overlap"] is None

    def test_a_tag_on_the_transaction_and_on_a_line_counts_once(self, month: Month) -> None:
        client, rows = month
        _ok(_put(client, rows["split"], "Work expense"))
        answer = _by_tag(client)
        assert _figures(answer)["Work expense"] == ("100.00", 2)
        assert answer["overlap"]["transaction_count"] == 1
        _adds_up(answer)

    def test_a_corrected_split_counts_once_by_the_lines_it_has_now(self, month: Month) -> None:
        client, rows = month
        lines = (_line(GROCERIES, "-30.00"), _line(DINING, "-30.00"))
        moved = _ok(_split(client, rows["split"], *lines))["transaction_id"]
        assert _figures(_by_tag(client))["Work expense"] == ("70.00", 2)
        assert _summary(client, tag="work expense")["grand_total"] == "70.00"
        bare = ({**line, "tags": []} for line in lines)
        _ok(_split(client, moved, *bare))
        answer = _by_tag(client)
        assert _figures(answer)["Work expense"] == ("40.00", 1)
        _adds_up(answer)

    def test_a_cut_list_keeps_the_totals(self, month: Month) -> None:
        client, _ = month
        answer = _by_tag(client, limit=1)
        assert len(answer["groups"]) == 1 and answer["truncated"] and answer["group_count"] == 2
        assert (answer["no_tag"]["total"], answer["overlap"]["total"]) == ("225.00", "40.00")

    def test_the_change_from_the_period_before(self, month: Month) -> None:
        client, _ = month
        earlier = _day() - timedelta(days=31)
        _spent(client, "-30.00", DINING, "Maine", date=earlier.isoformat())
        _spent(client, "-8.00", DINING, date=earlier.isoformat())
        before = {
            "previous_start": earlier.isoformat(),
            "previous_end": earlier.isoformat(),
        }
        maine, work = _by_tag(client, **before)["groups"]
        assert (maine["previous"], maine["change"]) == ("30.00", "105.00")
        assert (work["previous"], work["change"]) == ("0", "75.00")
        rest = _by_tag(client, **before)["no_tag"]
        assert (rest["previous"], rest["change"]) == ("8.00", "217.00")

    def test_other_groupings_have_no_tag_figures(self, month: Month) -> None:
        answer = _summary(month[0])
        assert (answer["no_tag"], answer["overlap"], answer["tag"]) == (None, None, None)
        assert all(g["tag"] is None for g in answer["groups"])

    def test_money_received_by_tag(self, month: Month) -> None:
        answer = _by_tag(month[0], category="income")
        assert _figures(answer) == {"Maine": ("-1000.00", 1)}
        assert answer["no_tag"]["total"] == "0.00"


class TestOneTag:
    def test_every_read_of_the_page_is_the_tags(self, month: Month) -> None:
        client, _ = month
        maine = _by_tag(client)["groups"][0]["key"]
        chart = _cents(_ok(client.get("/charts/spending", params={**_window(), "tag": maine})))
        assert chart["tag"]["name"] == "Maine"
        tiles = chart["tiles"]
        assert (tiles["income"], tiles["spending"], tiles["left_over"]) == (
            "1000.00",
            "135.00",
            "865.00",
        )
        assert {b["key"]: b["total"] for b in chart["bars"]} == {
            GROCERIES: "90.00",
            DINING: "45.00",
        }
        for group_by in ("category", "payee", "month"):
            answer = _summary(client, tag=maine, group_by=group_by)
            assert answer["grand_total"] == "135.00" and answer["tag"]["id"] == maine
            assert sum(Decimal(g["total"]) for g in answer["groups"]) == 135
            assert answer["no_tag"] is None

    def test_its_categories_are_named_by_id_or_name(self, month: Month) -> None:
        client, _ = month
        work = _summary(client, tag="WORK  EXPENSE", rollup=True)
        assert {g["key"]: g["total"] for g in work["groups"]} == {
            DINING: "40.00",
            GROCERIES: "35.00",
        }

    def test_an_unknown_tag_is_refused_with_the_nearest(self, month: Month) -> None:
        client, _ = month
        said = "There is no tag named “Mane”. The nearest: “Maine”."
        for path in ("/spending/summary", "/charts/spending"):
            refused = client.get(path, params={**_window(), "tag": "Mane"})
            assert (refused.status_code, refused.json()["detail"]) == (422, said)

    def test_the_tags_beside_it(self, month: Month) -> None:
        answer = _by_tag(month[0], tag="Maine")
        assert _figures(answer) == {"Maine": ("135.00", 4), "Work expense": ("40.00", 1)}
        assert answer["no_tag"] is None and answer["overlap"]["total"] == "40.00"
        _adds_up(answer)

    def test_its_balance_adjustments(self, month: Month) -> None:
        client, _ = month
        adjusted = "expenses.reconciliation_adjustments"
        named = {"name": "Adjustments", "type": "category_expense", "path": adjusted}
        _ok(client.post("/categories", json=named))
        _spent(client, "-3.00", adjusted)
        _spent(client, "-4.00", adjusted, "Maine")
        assert _summary(client)["balance_adjustments"]["total"] == "7.00"
        assert _summary(client, tag="Maine")["balance_adjustments"]["total"] == "4.00"
        assert _by_tag(client)["grand_total"] == "395.00"

    def test_the_account_filters_apply(self, month: Month) -> None:
        client, _ = month
        ids = {a["path"]: a["id"] for a in _ok(client.get("/accounts"))}
        here = _by_tag(client, include_accounts=ids[CHECKING])
        assert here["groups"] == _by_tag(client)["groups"]
        assert _by_tag(client, include_accounts=ids[SAVINGS])["groups"] == []


class TestTheTransactionsBehindAFigure:
    def test_a_category_of_a_tag_lists_what_it_covers(self, month: Month) -> None:
        client, rows = month
        # The tag is on the split's Groceries line, not on its Dining line.
        work = {"tag": "Work expense"}
        assert _listed(client, **work) == {rows["both"], rows["split"]}
        assert _listed(client, **work, category="expenses") == {rows["both"], rows["split"]}
        assert _listed(client, **work, category=DINING) == {rows["both"]}
        assert _listed(client, **work, category=GROCERIES) == {rows["split"]}
        everywhere = {"include_account_types": ["checking", "savings"]}
        assert _listed(client, **work, **everywhere, category=DINING) == {rows["both"]}

    def test_no_tag_lists_the_rest(self, month: Month) -> None:
        client, rows = month
        plain = _spent(client, "1.00", SALARY)
        assert _listed(client, untagged=True) == {rows["split"], rows["untagged"], plain}
        rest = {rows["split"], rows["untagged"]}
        assert _listed(client, untagged=True, category="expenses") == rest
        assert _listed(client, untagged=True, include_account_types="checking") == rest
        assert _listed(client, untagged=True, category=GROCERIES) == {rows["untagged"]}
        totals = _ok(
            client.post(
                "/transactions/selection/totals",
                params={**_window(), "untagged": True, "category": GROCERIES},
                json={},
            )
        )
        assert totals["count"] == 1

    @pytest.mark.parametrize("category", [None, GROCERIES])
    @pytest.mark.parametrize("accounts", ["all", "one", "but brokerage"])
    def test_the_no_tag_list_is_its_figure(
        self, month: Month, accounts: str, category: str | None
    ) -> None:
        """What the list's rows hold that no tag covers adds up to ``no_tag``:
        with the report's category, or expenses, its dates and its filters."""
        client, _ = month
        adjusted = "expenses.reconciliation_adjustments"
        named = {"name": "Adjustments", "type": "category_expense", "path": adjusted}
        _ok(client.post("/categories", json=named))
        last_month = _day().replace(day=1) - timedelta(days=1)
        # None of these is in the figure; the savings one is, without a filter.
        _spent(client, "-3.00", adjusted)
        _spent(client, "70.00", SALARY)
        _spent(client, "-9.00", GROCERIES, date=last_month.isoformat())
        _spent(client, "-11.00", GROCERIES, account=SAVINGS)
        move = {"from_account": CHECKING, "to_account": SAVINGS, "amount": "50.00"}
        _ok(
            client.post(
                "/transactions/transfer",
                json={**move, "date": _day().isoformat(), "status": "posted"},
            )
        )
        ids = {a["path"]: a["id"] for a in _ok(client.get("/accounts"))}
        scope: dict[str, Any] = {
            "all": {},
            "one": {"include_accounts": ids[CHECKING]},
            "but brokerage": {"exclude_account_types": "brokerage"},
        }[accounts]
        figure = _by_tag(client, **scope, **({"category": category} if category else {}))
        within = category or "expenses"
        listed = _listed(client, untagged=True, category=within, **scope)
        total = Decimal(0)
        for tx in listed:
            row = _ok(client.get(f"/transactions/{tx}"))
            whole = [
                {"amount": row["amount"], "tags": row["tags"], "target": p["account_path"]}
                for p in row["postings"]
            ]
            lines = row["split"]["lines"] if row["split"] else whole
            total -= sum(
                Decimal(line["amount"])
                for line in lines
                if not line["tags"] and line["target"].startswith(within)
            )
        assert total == Decimal(figure["no_tag"]["total"]) > 0
