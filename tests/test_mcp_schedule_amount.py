# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""How much a schedule plans, chosen through MCP (#1900): the two choices
create_schedule and update_schedule take, the preview, and the refusal of the
arguments they replaced."""

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.conftest import today
from tests.test_mcp import (  # noqa: F401 (fixture re-export)
    LiveServer,
    _mcp_call,
    live_server,
    seeded_tokens,
)


@pytest.fixture
def call(seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient) -> Any:
    client.post(
        "/accounts",
        json={"name": "Example Card", "type": "credit_card", "path": "liabilities.card"},
    )
    client.post(
        "/transactions",
        json={
            "account": "liabilities.card",
            "category": "expenses.groceries",
            "amount": "-212.00",
            "date": (today() - timedelta(days=1)).isoformat(),
            "status": "posted",
        },
    )
    return lambda *calls: _mcp_call(live_server.url, seeded_tokens["agent"], list(calls))


CARD = {
    "account": "assets.checking",
    "counterparty_account": "liabilities.card",
    "rrule": "FREQ=WEEKLY",
}
BILL = {"payee": "Example Utility", "account": "assets.checking", "rrule": "FREQ=WEEKLY"}


def test_the_choices_are_saved_and_listed(call: Any) -> None:
    start = {"dtstart": (today() + timedelta(days=2)).isoformat()}
    card, bill, fixed = call(
        ("create_schedule", {**CARD, **start, "amount_from": "current_balance"}),
        (
            "create_schedule",
            {
                **BILL,
                **start,
                "amount": "-90.00",
                "amount_from": "estimate",
                "estimate_from": "average",
                "estimate_count": 8,
            },
        ),
        ("create_schedule", {**BILL, "payee": "Example Rent", **start, "amount": "-5.00"}),
    )
    listed = {row["id"]: row for row in call(("list_schedules", {}))[0]["result"]}
    keys = ("amount_from", "estimate_from", "estimate_count", "amount")
    assert [[listed[r["id"]].get(k) for k in keys] for r in (card, bill, fixed)] == [
        ["current_balance", "average", 6, None],
        ["estimate", "average", 8, "-90.0000"],
        ["fixed", None, None, "-5.0000"],
    ]
    assert not {"amount_type", "estimate_basis"} & set(listed[card["id"]])

    # One part at a time; the rest stays.
    ref = {"schedule_id": bill["id"]}
    changed, typed, unrelated = call(
        ("update_schedule", {**ref, "estimate_count": 2}),
        ("update_schedule", {**ref, "estimate_from": "typed", "amount": "-95.00"}),
        ("update_schedule", {**ref, "memo": "House"}),
    )
    assert (changed["amount_from"], changed["estimate_count"]) == ("estimate", 2)
    for row in (typed, unrelated):
        assert (row["amount_from"], row["estimate_from"]) == ("estimate", "typed")


def test_the_closing_day_and_an_empty_minimum(call: Any, client: TestClient) -> None:
    [saved] = call(
        (
            "create_schedule",
            {**CARD, "amount_from": "minimum_due", "amount": "35.00", "statement_close_day": 9},
        )
    )
    accounts = {a["path"]: a for a in client.get("/accounts").json()}
    assert accounts["liabilities.card"]["statement_close_day"] == 9
    ref = {"schedule_id": saved["id"]}
    [emptied, refused] = call(
        ("update_schedule", {**ref, "amount": ""}),
        ("update_schedule", {**ref, "statement_close_day": 3, "propose": True}),
    )
    assert (emptied["amount_from"], emptied["estimate_from"]) == ("minimum_due", "average")
    assert client.get(f"/schedules/{saved['id']}").json()["amount"] is None
    assert "the card's own setting" in refused["error"]


@pytest.mark.parametrize("tool", ["create_schedule", "update_schedule"])
def test_an_old_argument_names_the_new_ones(call: Any, tool: str) -> None:
    [answer] = call((tool, {**BILL, "amount_type": "estimated", "estimate_basis": "last"}))
    assert "amount_type, estimate_basis: no longer an argument" in answer["error"]
    assert "amount_from" in answer["error"] and "estimate_from" in answer["error"]


def test_the_preview_saves_nothing(call: Any, client: TestClient) -> None:
    start = {"dtstart": (today() + timedelta(days=2)).isoformat()}
    [new] = call(
        (
            "preview_schedule_payments",
            {
                **CARD,
                **start,
                "amount_from": "current_balance",
                "estimate_from": "typed",
                "amount": "80.00",
                "count": 2,
            },
        )
    )
    first, second = new["payments"]
    assert (first["amount"], first["amount_source"]) == ("-212.0000", "212.00 owed today")
    assert (second["amount"], second["amount_source"]) == ("-80.0000", "An amount you typed")
    assert first["amount_estimated"] and second["amount_estimated"]
    assert client.get("/schedules").json() == []

    [saved] = call(("create_schedule", {**BILL, **start, "amount": "-5.00"}))
    ref = {"schedule_id": saved["id"]}
    as_it_is, changed, missing = call(
        ("preview_schedule_payments", ref),
        (
            "preview_schedule_payments",
            {**ref, "amount_from": "estimate", "estimate_from": "typed", "amount": "-7.00"},
        ),
        ("preview_schedule_payments", {"amount": "-7.00"}),
    )
    assert {p["amount"] for p in as_it_is["payments"]} == {"-5.0000"}
    assert {p["amount"] for p in changed["payments"]} == {"-7.0000"}
    assert client.get(f"/schedules/{saved['id']}").json()["amount"] == "-5.0000"
    assert "schedule_id, or account and rrule" in missing["error"]


def test_the_preview_withholds_amounts(call: Any) -> None:
    [answer] = call(
        (
            "preview_schedule_payments",
            {**CARD, "amount_from": "current_balance", "withhold": ["amount"]},
        )
    )
    assert "212" not in str(answer)
