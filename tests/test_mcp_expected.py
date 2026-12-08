"""Late bills over MCP (issue #1188, decision 231): `needs_attention` names
each item's calls, and the four tools behind them act through the same
guard as the web app (`purser.expected`): find the payment and match it,
record what was paid where no bank feeds the account, move one payment's
date, and ask to be reminded tomorrow. A row that is no longer open is
refused in words that say what settled it.

Synthetic data only; dates from the pinned clock (#533).
"""

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import PinnedClock, today
from tests.test_expected_actions import (  # noqa: F401 (fixture re-export)
    CHECKING,
    WALLET,
    _monthly,
    _ok,
    _once,
    _row,
    seeded,
)
from tests.test_matching import _imported
from tests.test_mcp import LiveServer, _mcp_call, live_server  # noqa: F401 (fixture re-export)


@pytest.fixture
def tokens(seeded: TestClient) -> dict[str, str]:  # noqa: F811
    out = {}
    for name, scopes in (("my-reader", ["read"]), ("my-agent", ["read", "write"])):
        out[name] = _ok(seeded.post("/tokens", json={"name": name, "scopes": scopes}), 201)["token"]
    return out


def _late_items(url: str, token: str, kind: str = "late_bills") -> list[dict[str, Any]]:
    (answer,) = _mcp_call(url, token, [("needs_attention", {"kind": kind})])
    (group,) = answer["groups"]
    items: list[dict[str, Any]] = group["items"]
    return items


def test_an_agent_finds_the_payment_and_matches_it(
    seeded: TestClient,  # noqa: F811
    tokens: dict[str, str],
    live_server: LiveServer,  # noqa: F811
    migrated_engine: Engine,
    pinned_clock: PinnedClock,
) -> None:
    schedule = _monthly(seeded, pinned_clock, late_days=40)
    bank = _imported(
        seeded,
        migrated_engine,
        CHECKING,
        "-91.50",
        schedule["due"] + timedelta(days=25),
        payee="CTY PWR 0042",
    )
    agent = tokens["my-agent"]
    item = next(i for i in _late_items(live_server.url, agent) if i["id"] == schedule["late"])
    find, change, skip, remind = item["actions"]
    assert (find["label"], find["tool"], find["needs"]) == ("Find payment", "match", ["posted_id"])
    assert (change["label"], change["tool"]) == ("Change expected date", "reschedule_expected")
    assert (skip["label"], skip["tool"]) == ("Skip this payment", "skip_instance")
    assert (remind["label"], remind["tool"]) == ("Remind me tomorrow", "remind_tomorrow")

    first, wider = _mcp_call(
        live_server.url,
        tokens["my-reader"],
        [
            ("payment_candidates", {"transaction_id": schedule["late"]}),
            ("payment_candidates", {"transaction_id": schedule["late"], "days": 30}),
        ],
    )
    # Nothing inside the dates Purser checks on its own; the answer names
    # the wider search.
    assert (first["rows"], first["automatic_days"], first["wider_days"]) == ([], 3, 30)
    (row,) = wider["rows"]
    assert (row["transaction_id"], row["days_apart"]) == (bank, 25)
    assert Decimal(row["amount_difference"]) == Decimal("-11.50")
    assert row["outside_automatic_window"] is True

    (matched,) = _mcp_call(
        live_server.url, agent, [(find["tool"], {**find["arguments"], "posted_id": bank})]
    )
    assert matched["state"] == "confirmed"
    assert _row(schedule["late"]).status == "void"

    # The same calls again: nothing is open, and the refusal says why.
    again_find, again_move = _mcp_call(
        live_server.url,
        agent,
        [
            ("payment_candidates", {"transaction_id": schedule["late"]}),
            (
                "reschedule_expected",
                {"transaction_id": schedule["late"], "date": today().isoformat()},
            ),
        ],
    )
    for refused in (again_find, again_move):
        assert "no longer open" in refused["error"]
        assert "matched by a person or an agent" in refused["error"]


def test_mark_paid_move_and_remind_on_an_account_with_no_feed(
    seeded: TestClient,  # noqa: F811
    tokens: dict[str, str],
    live_server: LiveServer,  # noqa: F811
    pinned_clock: PinnedClock,
) -> None:
    agent = tokens["my-agent"]
    paid = _once(seeded, account=WALLET, amount="-55.00")
    moved = _once(seeded, account=WALLET, amount="-12.00")
    quiet = _once(seeded, account=WALLET, amount="-9.00")
    items = {i["id"]: i for i in _late_items(live_server.url, agent)}
    settle = items[paid]["actions"][0]
    assert (settle["label"], settle["tool"], settle["needs"]) == (
        "Mark paid",
        "settle_expected",
        ["amount", "date"],
    )
    assert items[paid]["actions"][2]["label"] == "Cancel planned payment"

    yesterday = (today() - timedelta(days=1)).isoformat()
    next_week = (today() + timedelta(days=7)).isoformat()
    settled, rescheduled, reminded = _mcp_call(
        live_server.url,
        agent,
        [
            (settle["tool"], {**settle["arguments"], "amount": "-57.25", "date": yesterday}),
            ("reschedule_expected", {"transaction_id": moved, "date": next_week}),
            ("remind_tomorrow", {"transaction_id": quiet}),
        ],
    )
    assert settled == {"transaction_id": paid, "status": "posted", "date": yesterday}
    assert rescheduled == {"transaction_id": moved, "date": next_week, "pinned": True}
    assert reminded == {
        "transaction_id": quiet,
        "remind_on": (today() + timedelta(days=1)).isoformat(),
    }
    # All three left the list; the report still carries the reminded one.
    (answer, report) = _mcp_call(
        live_server.url,
        agent,
        [("needs_attention", {}), ("list_unmatched", {"direction": "expected"})],
    )
    assert [g["key"] for g in answer["groups"]] == []
    by_id = {r["transaction_id"]: r for r in report["result"]}
    assert by_id[quiet]["remind_on"] == reminded["remind_on"]
    assert "attention" not in by_id[quiet]

    # A second "Mark paid" settles nothing more.
    (again,) = _mcp_call(
        live_server.url,
        agent,
        [("settle_expected", {"transaction_id": paid, "amount": "-57.25", "date": yesterday})],
    )
    assert "no longer open" in again["error"] and "recorded as posted" in again["error"]


def test_a_read_only_token_cannot_act(
    seeded: TestClient,  # noqa: F811
    tokens: dict[str, str],
    live_server: LiveServer,  # noqa: F811
) -> None:
    late = _once(seeded, account=WALLET)
    refused = _mcp_call(
        live_server.url,
        tokens["my-reader"],
        [
            ("settle_expected", {"transaction_id": late}),
            ("reschedule_expected", {"transaction_id": late, "date": today().isoformat()}),
            ("remind_tomorrow", {"transaction_id": late}),
        ],
    )
    assert all("error" in r for r in refused)
    assert _row(late).status == "expected"
