# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Agent-requested privacy on MCP (issues #437, #613): the canary test.

Seeds distinctive synthetic payees, descriptions, schedule names, rule text
and amounts; calls every tool that emits something withholdable with
``withhold=[payee, description, amount]``; and asserts none of the seeded
values appears in any tier — the text blocks, `structuredContent`, or an
error. Then each ``withhold`` field leaves out exactly its own field, and a
call that withholds nothing gets everything. The REST side is
tests/test_privacy_rest.py.

Every amount is chosen so no aggregate an agent may legitimately see (a
category or payee total, a balance, a weekly bill total) equals a single
row's amount: each payee and category has at least two rows, and both
schedules are weekly.
"""

import asyncio
import json
import re
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from tests import bank_text, plaid_fake
from tests.conftest import MCP_HTTP_TIMEOUT, PinnedClock, now, today
from tests.test_mcp import (  # noqa: F401 (fixture re-export)
    LiveServer,
    live_server,
)

PAYEES = ["Zephyrine Bakery", "Quillon Hardware", "Marrowfield Grocer", "Orrery Utilities"]
SCHEDULE_PAYEES = ["Xylophone Streaming", "Vellichor Fitness"]
SCHEDULE_NAMES = ["Canary Subscription Xylo", "Canary Gym Plan"]
DESCRIPTIONS = [
    "CANARY-DESC-ALPHA",
    "CANARY-DESC-BRAVO",
    "CANARY-DESC-CHARLIE",
    "CANARY-DESC-DELTA",
    "CANARY-DESC-ECHO",
    "CANARY-DESC-FOXTROT",
    "CANARY-DESC-GOLF",
    "CANARY-DESC-HOTEL",
    "CANARY-DESC-ORRERY",
    "CANARY-DESC-INDIA",
    "CANARY-DESC-JULIET",
]
RULE_TEXT = "CANARYMATCHTEXT"
# A budget's name and notes are the user's text (#706): withheld with
# description.
BUDGET_NAME = "Canary Budget Quokka"
BUDGET_NOTES = "CANARY-BUDGET-NOTES"
# (payee, category, amount, description, status)
ROWS = [
    ("Zephyrine Bakery", "expenses.dining", "-317.43", "CANARY-DESC-ALPHA", "posted"),
    ("Zephyrine Bakery", "expenses.dining", "-45.67", "CANARY-DESC-BRAVO", "posted"),
    ("Quillon Hardware", "expenses.groceries", "-288.19", "CANARY-DESC-CHARLIE", "posted"),
    ("Quillon Hardware", "expenses.groceries", "-61.29", "CANARY-DESC-DELTA", "pending"),
    ("Marrowfield Grocer", "expenses.groceries", "-133.71", "CANARY-DESC-ECHO", "posted"),
    ("Marrowfield Grocer", "expenses.dining", "-7.77", "CANARY-DESC-FOXTROT", "posted"),
    # No payee: the digest labels it by its description (review finding 2).
    (None, "expenses.dining", "-93.17", "CANARY-DESC-GOLF", "posted"),
    (None, "expenses.groceries", "-3.31", "CANARY-DESC-HOTEL", "posted"),
]
# On the card, so its payment schedule has a balance to estimate from.
CARD_ROWS = [("Quillon Hardware", "-84.16"), ("Marrowfield Grocer", "-12.04")]
LATE_BILL = ("Orrery Utilities", "expenses.groceries", "-52.83", "CANARY-DESC-ORRERY")
SCHEDULE_AMOUNTS = ["-19.37", "-23.41"]
RULE_AMOUNT = "-71.93"
# The broker's own copy of a sale's cash on a hand-tracked account: a
# record_sale dry run finds it (already_recorded) and would post the same
# amount, a single transaction's amount either way.
SALE_ROW = ("418.27", "CANARY-DESC-INDIA")
# The cash in lieu a record_split pays for a fractional share (#624): one
# transaction's amount.
SPLIT_CASH = "13.57"
# The broker's own copy of a purchase's cash (#639): a record_buy dry run
# linking the captured lot finds it (already_recorded).
BUY_ROW = ("-236.41", "CANARY-DESC-JULIET")
# A broker's lot references (account identifiers, never shown) and a plan
# label (narrative, withheld with description) on the captured lots.
LOT_REFS = ["CANARY-LOTREF-B", "CANARY-LOTREF-U1", "CANARY-LOTREF-U2"]
LOT_PLAN = "Canary Plan Kestrel"
SINGLE_AMOUNTS = (
    [r[2] for r in ROWS]
    + [a for _, a in CARD_ROWS]
    + [LATE_BILL[2], *SCHEDULE_AMOUNTS, RULE_AMOUNT, SALE_ROW[0], SPLIT_CASH, BUY_ROW[0]]
)


ALL = ["payee", "description", "amount"]


def _private(
    calls: list[tuple[str, dict[str, Any]]], fields: list[str] = ALL
) -> list[tuple[str, dict[str, Any]]]:
    """The calls with ``withhold`` added wherever the tool takes it."""
    import purser.mcp.server  # noqa: F401  (registers every tool)
    from purser.mcp._registry import EMITS

    return [
        (tool, {**args, "withhold": list(fields)}) if EMITS[tool].withholdable() else (tool, args)
        for tool, args in calls
    ]


def _card_due() -> date:
    """Keep the payment open and inside the 30-day forecast on every run."""
    return today() + timedelta(days=7)


def _forms(amount: str) -> list[str]:
    # An estimate in a headline spells a negative amount with a real minus
    # sign, U+2212 (#556).
    return [amount, "\u2212" + amount.lstrip("-"), amount.lstrip("-")]


# An ISO timestamp, whose seconds and fraction can spell any canary amount
# (``…:41.170000+00:00`` holds ``41.17``; #1122).
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")


def _amount_at(text: str, amount: str) -> int:
    """Where ``text`` states ``amount`` as a number of its own (signed or
    not, any trailing zeros: ``-3.3100``), or -1. Never inside a longer
    number: a timestamp's ``13.317000`` seconds is not ``3.31``, which a
    plain substring test reported as a leak whenever the clock lined up.
    Never inside a timestamp at all: those are blanked first, keeping every
    other position where it was (#1122)."""
    text = _TIMESTAMP.sub(lambda m: "#" * len(m.group()), text)
    for form in _forms(amount):
        m = re.search(r"(?<![\d.])" + re.escape(form) + r"0*(?!\d)", text)
        if m:
            return m.start()
    return -1


def test_an_amount_is_never_found_inside_a_timestamp() -> None:
    """A timestamp whose seconds spell a canary amount is no leak (#1122); the
    amount stated on its own beside one still is."""
    stamped = '{"at": "2026-12-05T10:20:41.170000+00:00"}'
    assert _amount_at(stamped, "41.17") < 0
    assert _amount_at('{"at": "2026-12-05 10:20:41.17Z", "amount": "41.17"}', "41.17") > 0
    assert _amount_at("41.1700", "41.17") == 0


def _call_all(
    url: str, token: str, calls: list[tuple[str, dict[str, Any]]]
) -> list[dict[str, Any]]:
    """Every call's full answer: all text blocks, structuredContent, error."""

    async def run() -> list[dict[str, Any]]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        out = []
        async with (
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, timeout=MCP_HTTP_TIMEOUT
            ) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            for tool, args in calls:
                result = await session.call_tool(tool, args)
                out.append(
                    {
                        "tool": tool,
                        "error": result.is_error,
                        "text": [getattr(b, "text", "") for b in result.content],
                        "structured": result.structured_content,
                    }
                )
        return out

    return asyncio.run(run())


def _dump(answer: dict[str, Any]) -> str:
    # Unescaped: "\\u2212" would hide "52.83" behind a digit from _amount_at.
    return json.dumps(answer["structured"], ensure_ascii=False) + "\n".join(answer["text"])


@pytest.fixture
def seeded(admin_client: TestClient) -> dict[str, Any]:
    c = admin_client
    ok = {200, 201}
    for path, name, kind in (
        ("assets.checking", "Checking", "checking"),
        ("liabilities.card", "Card", "credit_card"),
    ):
        r = c.post("/accounts", json={"name": name, "type": kind, "path": path})
        assert r.status_code in ok, r.text
    loan = c.post(
        "/accounts",
        json={
            "path": "liabilities.example_loan",
            "name": "Example loan",
            "type": "loan",
        },
    )
    assert loan.is_success, loan.text
    loan_path = f"/accounts/{loan.json()['id']}"
    started = (today() - timedelta(days=20)).isoformat()
    assert c.post(
        loan_path + "/value-changes",
        json={
            "as_of": started,
            "amount": "-10000",
        },
    ).is_success
    assert c.put(
        loan_path + "/loan-terms",
        json={
            "started_on": started,
            "original_amount": "10000",
            "annual_rate": "5.25",
            "term_months": 48,
            "required_payment": "265.17",
        },
    ).is_success
    cats = {}
    for path, name in (
        ("expenses.dining", "Dining"),
        ("expenses.groceries", "Groceries"),
    ):
        r = c.post("/categories", json={"name": name, "type": "category_expense", "path": path})
        assert r.status_code in ok, r.text
        cats[path] = r.json()["id"]
    # Opening balances, older than every canary row and never checked: the
    # balance after an account's first row would otherwise equal its amount,
    # and a balance is an aggregate the agent may see.
    for account, opening in (("assets.checking", "5000.00"), ("liabilities.card", "-100.00")):
        r = c.post(
            "/transactions",
            json={
                "account": account,
                "category": "expenses.dining",
                "amount": opening,
                "date": (today() - timedelta(days=60)).isoformat(),
                "status": "posted",
            },
        )
        assert r.status_code in ok, r.text
    tx_ids = []
    for i, (payee, category, amount, description, status) in enumerate(ROWS):
        r = bank_text.post(
            c,
            "/transactions",
            json={
                "account": "assets.checking",
                "category": category,
                "amount": amount,
                # Never before the 1st: aggregates are exact by design, and a
                # group the month boundary splits to one row would report
                # that row's amount as its total (the canary failed on the
                # 10th, when the last row fell into the previous month).
                "date": max(today() - timedelta(days=3 + i), today().replace(day=1)).isoformat(),
                **({"payee": payee} if payee else {}),
                "description": description,
                "status": status,
            },
        )
        assert r.status_code in ok, r.text
        tx_ids.append(r.json()["id"])
    for i, (payee, amount) in enumerate(CARD_ROWS):
        r = c.post(
            "/transactions",
            json={
                "account": "liabilities.card",
                "category": "expenses.groceries",
                "amount": amount,
                # In this month too: they share payee groups with ROWS.
                "date": max(today() - timedelta(days=4 + i), today().replace(day=1)).isoformat(),
                "payee": payee,
                "status": "posted",
            },
        )
        assert r.status_code in ok, r.text
    payee, category, amount, description = LATE_BILL
    late_day = today() - timedelta(days=12)
    # The due bill now contributes to exact spending and budget aggregates.
    # Give its payee and category a second amount in that month so the
    # canary still isolates disclosure of the bill's individual amount.
    r = c.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": category,
            "amount": "-11.63",
            "date": late_day.isoformat(),
            "payee": payee,
            "status": "posted",
        },
    )
    assert r.status_code in ok, r.text
    r = bank_text.post(
        c,
        "/transactions",
        json={
            "account": "assets.checking",
            "category": category,
            "amount": amount,
            "date": late_day.isoformat(),
            "payee": payee,
            "description": description,
            "status": "expected",
        },
    )
    assert r.status_code in ok, r.text
    late_bill = r.json()["id"]
    schedules = []
    for name, schedule_payee, schedule_amount in zip(
        SCHEDULE_NAMES, SCHEDULE_PAYEES, SCHEDULE_AMOUNTS, strict=True
    ):
        r = c.post(
            "/schedules",
            json={
                "name": name,
                "account": "assets.checking",
                "rrule": "FREQ=WEEKLY",
                "dtstart": (today() - timedelta(days=2)).isoformat(),
                "amount": schedule_amount,
                "payee": schedule_payee,
                "category": "expenses.dining",
            },
        )
        assert r.status_code in ok, r.text
        schedules.append(r.json()["id"])
    r = c.post(
        "/schedules",
        json={
            "name": "Card payment",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY",
            "dtstart": _card_due().isoformat(),
            "amount_type": "estimated",
            "estimate_basis": "counterparty_balance",
            "counterparty_account": "liabilities.card",
        },
    )
    assert r.status_code in ok, r.text
    # A proposal: an inbox card whose headline names a payee and an
    # estimated amount (#556).
    r = c.post(
        "/schedules",
        json={
            "name": "Proposed Orrery bill",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=9",
            "amount_type": "estimated",
            "estimate_basis": "last",
            "amount": "-52.83",
            "payee": "Orrery Utilities",
            "category": "expenses.groceries",
            "propose": True,
        },
    )
    assert r.status_code in ok, r.text
    suggestion = r.json()["suggestion_id"]
    r = c.post(
        "/rules",
        json={
            "type": "categorize",
            "category_id": cats["expenses.dining"],
            "match_field": "description",
            "match_mode": "contains",
            "match_text": RULE_TEXT,
            "amount_exact": RULE_AMOUNT,
            "activate": True,
        },
    )
    assert r.status_code in ok, r.text
    instance = c.get(f"/schedules/{schedules[0]}").json()["instances"][0]["transaction_id"]
    # A hand-tracked brokerage account holding 10 CNRY, whose feed already
    # shows a sale's cash (decision 103): record_sale's answer names it.
    r = c.post("/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.broker"})
    assert r.status_code in ok, r.text
    broker = r.json()["id"]
    r = c.patch(f"/accounts/{broker}", json={"holdings_source": "manual"})
    assert r.status_code == 200, r.text
    r = c.post(
        f"/accounts/{broker}/positions",
        json={
            "symbol": "CNRY",
            "quantity": "10",
            "as_of": (today() - timedelta(days=30)).isoformat(),
        },
    )
    assert r.status_code == 201, r.text
    # And 7 CNRS, which the canary's record_split halves (cash in lieu).
    r = c.post(
        f"/accounts/{broker}/positions",
        json={
            "symbol": "CNRS",
            "quantity": "7",
            "as_of": (today() - timedelta(days=30)).isoformat(),
        },
    )
    assert r.status_code == 201, r.text
    # Income, so no spending total is the row's own amount.
    r = c.post(
        "/categories",
        json={"name": "Proceeds", "type": "category_income", "path": "income.proceeds"},
    )
    assert r.status_code in ok, r.text
    for amount, on, description in (
        ("2500.00", today() - timedelta(days=60), None),  # never a row's own balance
        (SALE_ROW[0], today() - timedelta(days=1), SALE_ROW[1]),
        (BUY_ROW[0], today() - timedelta(days=1), BUY_ROW[1]),
    ):
        r = bank_text.post(
            c,
            "/transactions",
            json={
                "account": "assets.broker",
                "category": "income.proceeds",
                "amount": amount,
                "date": on.isoformat(),
                **({"description": description} if description else {}),
                "status": "posted",
            },
        )
        assert r.status_code in ok, r.text
    _seed_purchases(c, broker)
    # A lot, for one lot's performance (its figures are amounts, #1344).
    lines = c.get("/holdings/portfolio", params={"account": broker}).json()["accounts"][0]["lines"]
    cnrb = next(line["position_id"] for line in lines if line["symbol"] == "CNRB")
    a_lot = c.get(f"/positions/{cnrb}/lots").json()["lots"][0]["id"]
    # A hand-valued asset (#566): its purchase and one later change, which
    # the canary's reverse_value_change undoes.
    r = c.post("/accounts", json={"name": "House", "type": "property", "path": "assets.house"})
    assert r.status_code in ok, r.text
    house = r.json()["id"]
    value_changes = []
    for amount, days in (("350000.00", 90), ("7000.00", 10)):
        r = c.post(
            f"/accounts/{house}/value-changes",
            json={"as_of": (today() - timedelta(days=days)).isoformat(), "amount": amount},
        )
        assert r.status_code in ok, r.text
        value_changes.append(r.json()["transaction_id"])
    # The active budget the budget tools report on (#706).
    r = c.post(
        "/budgets",
        json={
            "name": BUDGET_NAME,
            "notes": BUDGET_NOTES,
            "activate": True,
            "lines": [
                {"category": "expenses.dining", "amount": "600.00"},
                {"category": "expenses.groceries", "amount": "700.00"},
            ],
        },
    )
    assert r.status_code in ok, r.text
    agent = c.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]}).json()
    return {
        "token": agent["token"],
        "lot": a_lot,
        "value_change": value_changes[-1],
        "tx_ids": tx_ids,
        "late_bill": late_bill,
        "schedules": schedules,
        "instance": instance,
        "suggestion": suggestion,
    }


# Split backing (#627, decision 180; release review M1): an automatic attach
# that stays (Done for you lists it), one undone (a detach), and a card left
# open on a feed-holdings brokerage while the broker takes a fee, so the
# true-up posts the fee and holds the card's line back. The attach and
# detach events carry the line's amount, which is the bank row's with the
# sign turned, and the true-up's held amount is that one line's.
BACKING_PAYEES = ("Larkspur Payroll", "Larkspur Bonus", "Larkspur Plan Feed")
BACKING_TEXTS = ("CANARY-SB-PAY", "CANARY-SB-BONUS", "CANARY-SB-CONTRIB")
BACKING_KEPT, BACKING_UNDONE, BACKING_CARD = "611.17", "297.64", "433.21"
BACKING_FEE = "-27.38"
BACKING_AMOUNTS = (BACKING_KEPT, BACKING_UNDONE, BACKING_CARD, BACKING_FEE)
BACKING_HELD = ({"id": "h-1", "symbol": "CNRF", "shares": "1", "market_value": "100.00"},)


@pytest.fixture
def split_backing_seed(
    seeded: dict[str, Any], admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> dict[str, str]:
    """Through the real sync of a mock SimpleFIN bridge: two paychecks split
    with an [assets.sbplan] line each, both contributions attached
    automatically and one of them undone; then, with automatic attach off,
    a bonus split whose contribution is left as an open card while the
    broker takes a fee from cash. ``{"kept": split id, "card": card id}``."""
    import httpx

    from purser.feed import service as feed_service
    from purser.feed import simplefin
    from tests.test_feed import SETUP_TOKEN, account_of, make_transport, multi_payload_of
    from tests.test_splits_feed import _row

    c = admin_client
    monkeypatch.setattr(feed_service, "FIRST_SYNC_DAYS", simplefin.BRIDGE_PAGE_DAYS - 1)
    stamp = int(now().timestamp())
    # The bonus shares the undone pay's day: their rows never fall in a month
    # alone, where a month's figure would be one canary amount (#1040).
    pays = [
        _row("sb-p1", 6, "2600.00", BACKING_PAYEES[0]),
        _row("sb-p3", 5, "2450.00", BACKING_PAYEES[0]),
        _row("sb-p2", 5, "1900.00", BACKING_PAYEES[1]),
    ]
    for row, text_ in zip(
        pays, (BACKING_TEXTS[0], BACKING_TEXTS[0], BACKING_TEXTS[1]), strict=True
    ):
        row["description"] = text_
    payload: dict[str, Any] = {}

    def serve(rows: list[dict[str, Any]], balance: str) -> None:
        broker = account_of(rows, account_id="SB-BRK", balance=balance, balance_date=stamp)
        broker["holdings"] = list(BACKING_HELD)
        payload.clear()
        payload.update(
            multi_payload_of([account_of(pays, account_id="SB-CHK", balance="6950.00"), broker])
        )

    real_client = httpx.Client

    def patched(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = make_transport(payload)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", patched)
    serve([], "100.00")
    r = c.post("/connections", json={"setup_token": SETUP_TOKEN})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert c.post(f"/connections/{cid}/sync").status_code == 200
    r = c.post(
        "/categories", json={"name": "Pay", "type": "category_income", "path": "income.sbpay"}
    )
    assert r.status_code in (200, 201), r.text
    for external_id, path, kind in (
        ("SB-CHK", "assets.sbcheck", "checking"),
        ("SB-BRK", "assets.sbplan", "brokerage"),
    ):
        r = c.post(
            f"/connections/{cid}/map",
            json={"external_id": external_id, "create": {"name": path, "type": kind, "path": path}},
        )
        assert r.status_code == 200, r.text
    assert c.post(f"/connections/{cid}/sync").status_code == 200

    def split(payee: str, gross: str, line: str, *, last: bool = False) -> str:
        rows = c.get("/transactions", params={"account": "assets.sbcheck", "limit": 50}).json()[
            "items"
        ]
        row = sorted((r for r in rows if r["payee"] == payee), key=lambda r: r["date"])
        row = row[-1] if last else row[0]
        r = c.put(
            f"/transactions/{row['id']}/split",
            json={
                "lines": [
                    {"category": "income.sbpay", "amount": gross},
                    {"category": "[assets.sbplan]", "amount": f"-{line}"},
                ]
            },
        )
        assert r.status_code == 200, r.text
        return str(r.json()["transaction_id"])

    kept = split(BACKING_PAYEES[0], "3211.17", BACKING_KEPT)
    split(BACKING_PAYEES[0], "2747.64", BACKING_UNDONE, last=True)
    contributions = [
        _row("sb-c1", 6, BACKING_KEPT, BACKING_PAYEES[2]),
        _row("sb-c3", 5, BACKING_UNDONE, BACKING_PAYEES[2]),
    ]
    for row in contributions:
        row["description"] = BACKING_TEXTS[2]
    serve(contributions, str(Decimal("100.00") + Decimal(BACKING_KEPT) + Decimal(BACKING_UNDONE)))
    r = c.post(f"/connections/{cid}/sync")
    assert r.status_code == 200 and r.json()["split_backing_attached"] == 2, r.text
    cards = c.get("/suggestions", params={"kind": "split_backing", "status": "all"}).json()
    undone = next(
        card for card in cards if Decimal(card["draft"]["line_amount"]) == -Decimal(BACKING_UNDONE)
    )
    assert c.post(f"/suggestions/{undone['id']}/undo").status_code == 200
    split(BACKING_PAYEES[1], "2333.21", BACKING_CARD)
    # Pending: never matched on its own (#1042 A2), so its card stays open.
    # It shares the undone pay's day, so no month holds one canary row alone (#1040).
    bonus = _row("sb-c2", 5, BACKING_CARD, BACKING_PAYEES[2], pending=True)
    bonus["description"] = BACKING_TEXTS[2]
    # The broker's cash: both kept contributions, the open card's row, the
    # undone row (back on its own), less a fee no row shows.
    serve(
        [*contributions, bonus],
        str(
            Decimal("100.00")
            + Decimal(BACKING_KEPT)
            + Decimal(BACKING_UNDONE)
            + Decimal(BACKING_CARD)
            + Decimal(BACKING_FEE)
        ),
    )
    r = c.post(f"/connections/{cid}/sync")
    assert r.status_code == 200, r.text
    (open_card,) = c.get("/suggestions", params={"kind": "split_backing"}).json()
    # The true-up adjusted the fee and the undone row's double count, holding
    # the open card's line back.
    from sqlalchemy import select

    from purser import db
    from purser.models import Event

    with db.get_sessionmaker()() as session:
        adjusted = [
            e.payload
            for e in session.execute(
                select(Event).where(Event.type == "account.balance_adjusted")
            ).scalars()
        ]
    # Held: the open card's entry and the undone one, both waiting (#1042 A3).
    assert [Decimal(p["held_for_split_entries"]) for p in adjusted] == [
        Decimal(BACKING_CARD) + Decimal(BACKING_UNDONE)
    ], adjusted
    return {"kept": kept, "card": open_card["id"]}


# A budget line gone over (#706's budget.threshold; #979): the seeded active
# budget's groceries line (700.00) is overrun by one large row this month.
# The event names the line's own target and what its schedules still expect,
# which budget_status withholds per line; the actual is the category's
# spending, an aggregate. The row is one transaction's amount.
BUDGET_OVER_ROW = "-731.89"
BUDGET_LINE_TARGET = "700.00"


@pytest.fixture
def budget_over(seeded: dict[str, Any], admin_client: TestClient) -> None:
    from purser import budgets, db

    resp = admin_client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "amount": BUDGET_OVER_ROW,
            "date": today().replace(day=1).isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    with db.get_sessionmaker()() as session:
        assert budgets.emit_thresholds(session) >= 1
        session.commit()


def _capture(c: TestClient, broker: str, symbol: str, as_of: date, rows: list, **kw: Any) -> None:
    body = {
        "as_of": as_of.isoformat(),
        "captured_at": (now() - timedelta(minutes=len(rows) + as_of.toordinal() % 50)).isoformat(),
        "completeness": kw.pop("completeness", "complete"),
        "positions": [{"symbol": symbol, "lots": rows}],
    }
    r = c.post(f"/accounts/{broker}/lot-captures", json=body)
    assert r.status_code == 200, r.text
    r = c.post(
        f"/accounts/{broker}/lot-captures",
        json={**body, "dry_run": False, "expect_hash": r.json()["plan_hash"]},
    )
    assert r.status_code == 200, r.text


def _seed_purchases(c: TestClient, broker: str) -> None:
    """Purchases against captured lots (#639): CNRB's lot captured with a
    reference and a plan label, whose purchase's cash the broker row
    BUY_ROW already shows; CNRU, tracked in lots, with a sale between the
    purchase and its capture recorded as unallocated before the link."""
    _capture(
        c,
        broker,
        "CNRB",
        today() - timedelta(days=1),
        [
            {
                "external_ref": LOT_REFS[0],
                "acquired_on": (today() - timedelta(days=2)).isoformat(),
                "quantity": "1",
                "plan": LOT_PLAN,
                "acquisition": "plan_purchase",
            }
        ],
    )
    r = c.post(
        f"/accounts/{broker}/positions",
        json={
            "symbol": "CNRU",
            "quantity": "15",
            "as_of": (today() - timedelta(days=40)).isoformat(),
        },
    )
    assert r.status_code == 201, r.text
    position = r.json()["id"]
    _capture(
        c,
        broker,
        "CNRU",
        today() - timedelta(days=35),
        [
            {
                "external_ref": LOT_REFS[1],
                "acquired_on": (today() - timedelta(days=40)).isoformat(),
                "quantity": "10",
                "basis_per_share": "5",
                "plan": LOT_PLAN,
            }
        ],
        completeness="partial",
    )
    r = c.post(
        f"/positions/{position}/events",
        json={
            "kind": "set_quantity",
            "occurred_on": (today() - timedelta(days=20)).isoformat(),
            "quantity": "18",
        },
    )
    assert r.status_code == 201, r.text
    _capture(
        c,
        broker,
        "CNRU",
        today() - timedelta(days=20),
        [
            {
                "external_ref": LOT_REFS[2],
                "acquired_on": (today() - timedelta(days=25)).isoformat(),
                "quantity": "3",
                "plan": LOT_PLAN,
            }
        ],
        completeness="partial",
    )
    r = c.post(
        f"/positions/{position}/events",
        json={
            "kind": "sell",
            "occurred_on": (today() - timedelta(days=23)).isoformat(),
            "quantity": "1",
            "price": "9",
            "proceeds_to": "none",
            "lots": [{"unallocated": True, "quantity": "1"}],
        },
    )
    assert r.status_code == 201, r.text


def _buy_calls() -> list[tuple[str, dict[str, Any]]]:
    """record_buy (#639) in each answer shape: a dry run linking a captured
    lot whose cash the account already shows (cash, already_recorded, lot,
    basis_filled), a real link that names a sale before the capture
    (unallocated_before_capture), and a first buy that starts lot tracking
    (started_tracking)."""
    return [
        (
            "record_buy",
            {
                "account": "assets.broker",
                "symbol": "CNRB",
                "quantity": "1",
                "price": BUY_ROW[0].lstrip("-"),
                "trade_date": (today() - timedelta(days=2)).isoformat(),
                "funded_from": "cash",
                "lot": LOT_REFS[0],
                "note": f"{DESCRIPTIONS[0]} {PAYEES[0]}",
                "dry_run": True,
            },
        ),
        (
            "record_buy",
            {
                "account": "assets.broker",
                "symbol": "CNRU",
                "quantity": "4",
                "price": "7.13",
                "trade_date": (today() - timedelta(days=25)).isoformat(),
                "lot": LOT_REFS[2],
                "note": DESCRIPTIONS[1],
            },
        ),
        (
            "record_buy",
            {
                "account": "assets.broker",
                "symbol": "CNRT",
                "quantity": "2",
                "price": "3.17",
                "trade_date": (today() - timedelta(days=3)).isoformat(),
                "plan": LOT_PLAN,
                "lot_ref": "CANARY-LOTREF-T",
                "start_lot_tracking": True,
            },
        ),
        # The linked lot's linked_by, with plan labels and references.
        ("list_lots", {"account": "assets.broker", "symbol": "CNRU", "status": "all"}),
    ]


def _force_cash_calls() -> list[tuple[str, dict[str, Any]]]:
    """A purchase and a sale whose cash Purser posts over the broker's row of
    the same amount (force_cash, #884): BUY_ROW and SALE_ROW, which the dry
    runs above find as already_recorded. Each answer names the row it posted
    over (cash_probe_overridden) with its amount; the notes are private
    text. Run after those dry runs, which still find the rows (a forced post
    links nothing)."""
    trade_date = (today() - timedelta(days=2)).isoformat()
    return [
        (
            "record_buy",
            {
                "account": "assets.broker",
                "symbol": "CNRF",
                "quantity": "1",
                "price": BUY_ROW[0].lstrip("-"),
                "trade_date": trade_date,
                "funded_from": "cash",
                "force_cash": True,
                "note": f"{DESCRIPTIONS[2]} {PAYEES[1]}",
            },
        ),
        (
            "record_sale",
            {
                "account": "assets.broker",
                "symbol": "CNRY",
                "quantity": "1",
                "price": SALE_ROW[0],
                "trade_date": trade_date,
                "force_cash": True,
                "note": f"{DESCRIPTIONS[3]} {PAYEES[2]}",
            },
        ),
    ]


def _read_calls(seeded: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    period = today().strftime("%Y-%m")
    return [
        ("find_payees", {"q": PAYEES[0]}),
        ("describe", {}),
        ("list_accounts", {}),
        ("loan_payoff", {"account": "liabilities.example_loan", "extra": "23.45"}),
        ("search_transactions", {}),
        ("search_transactions", {"account": "assets.checking"}),
        ("get_transaction", {"transaction_id": seeded["tx_ids"][0]}),
        ("list_schedules", {}),
        ("get_schedule_history", {"schedule_id": seeded["schedules"][0]}),
        ("preview_schedule_payments", {"schedule_id": seeded["schedules"][0]}),
        ("get_schedule_occurrence", {"transaction_id": seeded["instance"]}),
        ("list_unmatched", {}),
        # The bank rows that could settle the late bill (#1188): their
        # payees, descriptions, amounts and each one's difference.
        ("payment_candidates", {"transaction_id": seeded["late_bill"], "days": 365}),
        ("list_unmatched", {"direction": "posted"}),
        ("spending_summary", {}),
        ("spending_summary", {"group_by": "payee"}),
        ("spending_summary", {"group_by": "tag", "period": "this-year", "baseline": "last_year"}),
        ("spending_summary", {"group_by": "payee", "period": period, "baseline": "avg_3mo"}),
        ("net_worth", {}),
        ("net_worth", {"period": "90d"}),
        ("balance_history", {"account": "assets.checking", "period": "30d"}),
        ("forecast_balance", {"account": "assets.checking", "days": 30}),
        ("card_statement_cycle", {"account": "liabilities.card"}),
        ("list_recurring", {}),
        ("whats_new", {}),
        ("review_batch", {}),
        ("list_rules", {}),
        (
            "preview_rule",
            {"match_field": "description", "match_mode": "contains", "match_text": "CANARY-DESC"},
        ),
        ("list_suggestions", {}),
        ("needs_attention", {"limit": 10}),
        ("attention_details", {"ids": seeded["tx_ids"][:10]}),
        ("detect_schedules", {}),
        # Lots and awards (#393): refs are external ids, plan labels narrative.
        ("list_lots", {"account": "assets.broker", "symbol": "CNRY", "status": "all"}),
        ("investment_performance", {"lot": seeded["lot"]}),
        ("list_awards", {"account": "assets.broker"}),
        # The tax picture (#1346): its tiles, the year's sales and the lots.
        ("tax_summary", {}),
        ("tax_summary", {"section": "sales"}),
        ("tax_summary", {"section": "unsold"}),
        ("tax_summary", {"section": "losses"}),
        # What if I sell (#1347): a lot piece's basis, proceeds, gain and plan.
        ("sell_estimate", {"account": "assets.broker", "symbol": "CNRB", "quantity": "1"}),
        # Budgets (#706): names and notes are narrative, a line's own
        # figures single amounts; actuals and totals are aggregates.
        ("list_budgets", {}),
        ("budget_status", {}),
        ("suggest_budget", {}),
    ]


def _write_calls(seeded: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        ("update_account", {"account": "liabilities.card", "credit_limit": "4319.37"}),
        (
            "record_value_change",
            {
                "account": "assets.house",
                "as_of": today().isoformat(),
                "amount": "2500.00",
                "note": f"{DESCRIPTIONS[0]} {PAYEES[0]}",
            },
        ),
        ("reverse_value_change", {"transaction_id": seeded["value_change"]}),
        (
            "dispose_asset",
            {"account": "assets.house", "as_of": today().isoformat(), "dry_run": True},
        ),
        (
            "update_occurrence_certainty",
            {
                "transaction_id": seeded["instance"],
                "amount": {
                    "state": "confirmed",
                    "source": "invoice",
                    "as_of": today().isoformat(),
                    "note": f"{DESCRIPTIONS[0]} {PAYEES[0]} {SCHEDULE_AMOUNTS[0]}",
                },
            },
        ),
        (
            "override_instance",
            {
                "transaction_id": seeded["instance"],
                "amount": "-19.37",
                "note": f"{DESCRIPTIONS[0]} {PAYEES[0]} {SCHEDULE_AMOUNTS[0]}",
            },
        ),
        (
            "reschedule_expected",
            {
                "transaction_id": seeded["instance"],
                "date": (today() + timedelta(days=45)).isoformat(),
                "note": f"{DESCRIPTIONS[1]} {PAYEES[0]} {SCHEDULE_AMOUNTS[0]}",
            },
        ),
        ("reset_instance", {"transaction_id": seeded["instance"]}),
        # The instance's history (#981): an amount edit and its reset.
        ("get_transaction_history", {"transaction_id": seeded["instance"]}),
        (
            "record_statement_balance",
            {
                "statement_balance": "412.18",
                "account": "liabilities.card",
                "due_date": _card_due().isoformat(),
            },
        ),
        ("match", {"expected_id": seeded["late_bill"], "posted_id": seeded["tx_ids"][5]}),
        # A memo (decision 413): the answer echoes it, withheld with descriptions.
        ("set_memo", {"transaction_id": seeded["tx_ids"][0], "memo": DESCRIPTIONS[0]}),
        # The matched bank row's history (#981): the settlement as a change.
        ("get_transaction_history", {"transaction_id": seeded["tx_ids"][5]}),
        # A manual pending row splits in place (its id stays), then un-splits
        # (#590): the result's amounts, line amounts and memos are withheld.
        (
            "split_transaction",
            {
                "transaction_id": seeded["tx_ids"][3],
                "lines": [
                    {"category": "expenses.dining", "amount": "-60.00", "memo": DESCRIPTIONS[0]},
                    {"category": "expenses.groceries", "amount": "-1.29"},
                ],
            },
        ),
        (
            "unsplit_transaction",
            {"transaction_id": seeded["tx_ids"][3], "category": "expenses.groceries"},
        ),
        (
            "decide_suggestion",
            {
                "suggestion_id": seeded["suggestion"],
                "decision": "snooze",
                "snooze_until": (today() + timedelta(days=7)).isoformat(),
            },
        ),
        (
            "propose_rule",
            {
                "type": "categorize",
                "category": "expenses.dining",
                "match_field": "payee",
                "match_mode": "equals",
                "match_text": "Quillon Hardware",
            },
        ),
        (
            "record_sale",
            {
                "account": "assets.broker",
                "symbol": "CNRY",
                "quantity": "1",
                "price": SALE_ROW[0],
                "trade_date": (today() - timedelta(days=2)).isoformat(),
                "dry_run": True,
            },
        ),
        *_buy_calls(),
        *_force_cash_calls(),
        (
            "save_budget",
            {
                "budget": BUDGET_NAME,
                "notes": f"{BUDGET_NOTES} {DESCRIPTIONS[0]}",
                "lines": [{"category": "expenses.dining", "amount": "650.00"}],
            },
        ),
        (
            "record_split",
            {
                "account": "assets.broker",
                "symbol": "CNRS",
                "ratio": "1:2",
                "effective_date": (today() - timedelta(days=10)).isoformat(),
                "cash_in_lieu": SPLIT_CASH,
            },
        ),
        # A void (#637): its dry run and the void answer ids only; the
        # voided row's detail carries the void's encrypted note and the
        # amount it took out, and the voided rows' search lists the zero
        # row: each withheld like the row's own description and amount.
        (
            "void_transaction",
            {
                "transaction_id": seeded["tx_ids"][6],
                "note": f"{DESCRIPTIONS[1]} {PAYEES[0]}",
                "dry_run": True,
            },
        ),
        (
            "void_transaction",
            {
                "transaction_id": seeded["tx_ids"][6],
                "note": f"{DESCRIPTIONS[1]} {PAYEES[0]}",
            },
        ),
        ("get_transaction", {"transaction_id": seeded["tx_ids"][6]}),
        # The voided row's history (#981): the void's note is private text.
        ("get_transaction_history", {"transaction_id": seeded["tx_ids"][6]}),
        ("search_transactions", {"account": "assets.checking", "include_voided": True}),
    ]


def _assert_clean(
    answers: list[dict[str, Any]],
    extra_texts: tuple[str, ...] = (),
    extra_amounts: tuple[str, ...] = (),
) -> None:
    leaks = []
    secrets = (
        PAYEES
        + SCHEDULE_PAYEES
        + SCHEDULE_NAMES
        + DESCRIPTIONS
        + [RULE_TEXT, BUDGET_NAME, BUDGET_NOTES, LOT_PLAN, "CANARY-LOTREF-T"]
        + LOT_REFS
        + list(extra_texts)
    )
    for answer in answers:
        dumped = _dump(answer)
        for secret in secrets:
            if secret in dumped:
                leaks.append((answer["tool"], secret))
        for amount in (*SINGLE_AMOUNTS, *extra_amounts):
            i = _amount_at(dumped, amount)
            if i >= 0:
                leaks.append((answer["tool"], amount, dumped[max(0, i - 120) : i + 20]))
    assert not leaks, leaks


# Free text that quotes its row's amount (#981): a history renders a
# memo (decision 413) and a void's note itself, so ``withhold=amount`` must
# scrub the number from them and name ``amount`` in ``withheld``.
QUOTED_AMOUNT = "-42.17"
QUOTING_DESCRIPTION = "refund of 42.17 pending"
QUOTING_NOTE = "charged 42.17 twice"


@pytest.fixture
def quoting(seeded: dict[str, Any], admin_client: TestClient) -> dict[str, str]:
    """Two rows of QUOTED_AMOUNT whose history quotes it in free text: one
    whose memo the agent token set to QUOTING_DESCRIPTION, one
    the person voided with QUOTING_NOTE. ``{"edited": the edited row's
    head, "zero": the void row}``."""
    out: dict[str, str] = {}
    for key in ("edited", "voided"):
        resp = admin_client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.groceries",
                "amount": QUOTED_AMOUNT,
                "date": (today() - timedelta(days=4)).isoformat(),
                "status": "posted",
            },
        )
        assert resp.status_code in (200, 201), resp.text
        out[key] = resp.json()["id"]
    resp = admin_client.patch(
        f"/transactions/{out['edited']}",
        json={"memo": QUOTING_DESCRIPTION},
        headers={"Authorization": f"Bearer {seeded['token']}"},
    )
    assert resp.status_code == 200, resp.text
    out["edited"] = resp.json()["id"]
    resp = admin_client.post(f"/transactions/{out.pop('voided')}/void", json={"note": QUOTING_NOTE})
    assert resp.status_code == 200, resp.text
    out["zero"] = resp.json()["voided_id"]
    return out


def assert_quoted_amount_withheld(history: dict[str, Any]) -> None:
    """A history called with ``withhold=amount``: its free text kept, the
    amount it quoted withheld, and ``amount`` named."""
    [change] = history["changes"]
    assert _amount_at(json.dumps(history), "42.17") < 0, history
    assert "[withheld]" in change["detail"], change
    assert ("refund of" in change["detail"]) or ("charged" in change["detail"]), change
    assert "amount" in history["withheld"], history


# A transaction's history whose change details quote everything a call can
# withhold (#1003): an imported row whose bank text is planted (decision 413:
# History's created.bank_text), an agent's edit of its amount and payee with a
# memo quoting the new amount as a whole number, and a person's void whose
# note quotes it too. Voided, so no aggregate holds its amounts.
HISTORY_AMOUNTS = ("-2381.47", "-13579.00")
HISTORY_WHOLE = ("13579", "13,579")
HISTORY_PAYEES = ("Brindlewood Movers", "Cobaltine Storage")
HISTORY_TEXTS = ("CANARY-HIST-LIMA", "CANARY-HIST-MIKE", "CANARY-HIST-NOTE")


@pytest.fixture
def history_row(seeded: dict[str, Any], admin_client: TestClient) -> str:
    """The head of the seeded history (HISTORY_*)."""
    from purser import db, ledger
    from purser.core import ledger as core

    with db.get_sessionmaker().begin() as session:
        row = ledger.create_flat_transaction(
            session,
            account_ref="assets.checking",
            category_ref="expenses.groceries",
            amount=Decimal(HISTORY_AMOUNTS[0]),
            date=max(today() - timedelta(days=2), today().replace(day=1)),
            payee_name=HISTORY_PAYEES[0],
            description=HISTORY_TEXTS[0],
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
        )
        first = str(row.stable_id)
    resp = admin_client.patch(
        f"/transactions/{first}",
        json={
            "amount": HISTORY_AMOUNTS[1],
            "payee": HISTORY_PAYEES[1],
            "memo": f"{HISTORY_TEXTS[1]} paid {HISTORY_WHOLE[0]}",
        },
        headers={"Authorization": f"Bearer {seeded['token']}"},
    )
    assert resp.status_code == 200, resp.text
    head = str(resp.json()["id"])
    resp = admin_client.post(
        f"/transactions/{head}/void",
        json={"note": f"{HISTORY_TEXTS[2]} {HISTORY_WHOLE[0]} twice"},
    )
    assert resp.status_code == 200, resp.text
    return head


def assert_history_withheld(history: dict[str, Any], fields: list[str]) -> None:
    """The seeded history (``history_row``) read withholding ``fields``: its
    edit and void are there, and no detail repeats a withheld value, an
    amount in any spelling included; ``withheld`` names each one."""
    actions = [c["action"] for c in history["changes"]]
    # The void, the memo (decision 413) and the edit.
    assert actions == ["voided", "edited", "edited"], history
    details = json.dumps(
        [c.get("detail") for c in history["changes"]]
        + [(history.get("created") or {}).get("bank_text")],
        ensure_ascii=False,
    )
    leaks: list[str] = []
    if "amount" in fields:
        leaks += [a for a in HISTORY_AMOUNTS if _amount_at(details, a) >= 0]
        leaks += [w for w in HISTORY_WHOLE if re.search(rf"(?<![\d.,]){w}(?![\d,])", details)]
    if "payee" in fields:
        leaks += [p for p in HISTORY_PAYEES if p in details]
    if "description" in fields:
        leaks += [t for t in HISTORY_TEXTS if t in details]
    elif history.get("created") is not None:
        # The bank text is read in History when descriptions are not withheld.
        assert history["created"].get("bank_text") == HISTORY_TEXTS[0], history
    assert not leaks, (leaks, details)
    assert set(fields) <= set(history["withheld"]), history
    if fields == ["amount"]:
        # The words stay: only the amount was asked for.
        assert HISTORY_TEXTS[2] in details and HISTORY_TEXTS[1] in details, details


CORRECTED_PAYEE = "Zephyrine Bakehouse"


def payee_display_edit(client: TestClient) -> dict[str, str]:
    [payee] = client.get("/payees/manage", params={"q": PAYEES[0]}).json()
    return {"payee_id": payee["id"], "expected": PAYEES[0], "payee": CORRECTED_PAYEE}


class TestCanary:
    def test_no_tool_discloses_a_withheld_field(
        self,
        seeded: dict[str, Any],
        history_row: str,
        plaid_history: dict[str, Any],
        live_server: LiveServer,
        admin_client: TestClient,
        migrated_engine: Any,
    ) -> None:
        from purser.mcp._registry import EMITS
        from tests.test_attention import _connect

        # The hand-entered bill is late only where a bank row can come for it.
        _connect("assets.checking")
        # The Plaid investment history (#688 slice 2) is in the ledger for
        # every call, and its own rows, states and starting balances are read too.
        calls = (
            _read_calls(seeded)
            + _plaid_read_calls(plaid_history)
            + _write_calls(seeded)
            + [("get_transaction_history", {"transaction_id": history_row})]
            + _merge_calls(admin_client, migrated_engine)
        )
        from tests.test_agent_requests import create_request

        request_id = create_request(admin_client)["id"]
        calls.extend(
            [
                ("list_agent_requests", {}),
                ("claim_agent_request", {"id": request_id}),
                ("agent_request_changes", {"id": request_id}),
                ("correct_payee_display_name", payee_display_edit(admin_client)),
            ]
        )
        emitting = {name for name, emits in EMITS.items() if emits.fields()}
        # read_series needs URIs another call hands out: TestSeries covers it.
        covered = {tool for tool, _ in calls} | {"read_series"}
        assert emitting <= covered, emitting - covered
        answers = _call_all(live_server.url, seeded["token"], _private(calls))
        failed = [(a["tool"], a["text"]) for a in answers if a["error"]]
        assert not failed, "\n".join(f"{tool}: {text}" for tool, text in failed)
        _assert_clean(
            answers,
            extra_texts=(*PLAID_TEXTS, *PLAID_IDS, CORRECTED_PAYEE),
            extra_amounts=tuple(PLAID_AMOUNTS),
        )
        _assert_plaid_reached(answers, plaid_history)
        marked = next(a["structured"] for a in answers if a["tool"] == "mark_cleared")
        marked_sides = marked["transfer_clearing"]["sides"]
        assert any(side["cleared_by"] == "marked" for side in marked_sides), marked
        assert all(side.get("amount") is None for side in marked_sides), marked
        assert "amount" in marked["withheld"], marked
        # Control: without withhold the same Plaid reads carry the rows' text
        # and amounts, so the clean answers above withheld them.
        full = "\n".join(
            _dump(a)
            for a in _call_all(live_server.url, seeded["token"], _plaid_read_calls(plaid_history))
        )
        found_texts = {t for t in PLAID_TEXTS if t in full}
        found_amounts = {a for a in PLAID_AMOUNTS if _amount_at(full, a) >= 0}
        assert {PLAID_TEXTS[0], PLAID_TEXTS[1], PLAID_TEXTS[6]} <= found_texts, found_texts
        assert {"38.17", "212.53", "18.37"} <= found_amounts, found_amounts

        # list_unmatched's late flag (#824) was in the answer the canary read:
        # the hand-entered bill, entered today twelve days after its date, is
        # past the 7-day wait, and its row is still clean of withheld fields.
        # The first list_unmatched call is direction=expected (_read_calls).
        unmatched = next(a["structured"] for a in answers if a["tool"] == "list_unmatched")
        rows = unmatched["result"] if isinstance(unmatched, dict) else unmatched
        late = [r for r in rows if r["transaction_id"] == str(seeded["late_bill"])]
        assert late and late[0].get("late") is True, rows

        # record_buy's answers were exercised in every shape (#639).
        dry, linked, started, forced_buy = (
            a["structured"] for a in answers if a["tool"] == "record_buy"
        )
        assert dry["dry_run"] and dry["lot"]["linked"] and dry["lot"]["basis_filled"]
        assert dry["already_recorded"] is not None and "amount" not in dry["already_recorded"]
        assert "amount" not in dry["cash"] and "amount" in dry["withheld"]
        assert [d["quantity"] for d in linked["unallocated_before_capture"]] == ["1"]
        assert started["lot"]["opened"] and started["lot"]["started_tracking"]
        lots_cnru = next(
            a["structured"]
            for a in answers
            if a["tool"] == "list_lots" and a["structured"]["summary"]["symbol"] == "CNRU"
        )
        assert any(lot.get("linked_by") for lot in lots_cnru["lots"])
        assert all("external_ref" not in lot for lot in lots_cnru["lots"])
        # force_cash posted over the broker's rows (#884): each answer names
        # the row with its amount withheld, so the path stays covered.
        _, forced_sale = (a["structured"] for a in answers if a["tool"] == "record_sale")
        for forced in (forced_buy, forced_sale):
            overridden = forced["cash_probe_overridden"]
            assert not forced["dry_run"] and overridden is not None, forced
            assert overridden["date"] == (today() - timedelta(days=1)).isoformat(), overridden
            assert "amount" not in overridden and "amount" not in forced["cash"], forced
            assert "amount" in forced["withheld"], forced

        # A transaction's history renders change details itself (#981): the
        # void's private note is left out and named, and the matched row
        # reads as settled.
        histories = {
            a["structured"]["transaction_id"]: a["structured"]
            for a in answers
            if a["tool"] == "get_transaction_history"
        }
        void_history = histories[str(seeded["tx_ids"][6])]
        assert void_history["changes"][0]["action"] == "voided", void_history
        assert void_history["changes"][0]["detail"] == "note withheld", void_history
        assert "description" in void_history["withheld"], void_history
        matched = histories[str(seeded["tx_ids"][5])]["changes"]
        assert [c["action"] for c in matched] == ["edited", "matched"], matched
        # The seeded history's details, withholding everything and amounts
        # alone (#1003): a whole-number amount in its free text is withheld.
        assert_history_withheld(histories[history_row], ALL)
        [amounts_only] = _call_all(
            live_server.url,
            seeded["token"],
            [("get_transaction_history", {"transaction_id": history_row, "withhold": ["amount"]})],
        )
        assert not amounts_only["error"], amounts_only["text"]
        assert_history_withheld(amounts_only["structured"], ["amount"])

        by_tool = {a["tool"]: a for a in answers}
        search = by_tool["search_transactions"]["structured"]
        # A row's memo (decision 413) is withheld with descriptions.
        assert search["withheld"] == ["amount", "description", "payee"]
        assert all("memo" not in i for i in search["items"])
        assert all(i["payee"].startswith("py_") for i in search["items"] if i["payee"])
        assert all("amount" not in i for i in search["items"])

    def test_trade_refusals_withhold_like_their_answers(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        """record_buy's refusals (#639) are scrubbed like its answers: an
        unlinked buy of the captured lot (more shares in lots than the position
        holds, decision 191), and a cash_already_recorded
        naming the broker's row of the purchase's cash. That refusal named
        the row's description, which no value scrub can know (it leaked from
        record_sale's and record_split's refusals too): the tools leave it
        out."""
        buy = _buy_calls()[0][1]
        sale = next(args for tool, args in _write_calls(seeded) if tool == "record_sale")
        beside, copied, sold = _call_all(
            live_server.url,
            seeded["token"],
            _private(
                [
                    ("record_buy", {k: v for k, v in buy.items() if k not in ("lot", "dry_run")}),
                    ("record_buy", {k: v for k, v in buy.items() if k != "dry_run"}),
                    ("record_sale", {k: v for k, v in sale.items() if k != "dry_run"}),
                ]
            ),
        )
        assert beside["error"] and "lots never hold more" in beside["text"][0]
        assert copied["error"] and "cash_already_recorded" in copied["text"][0]
        assert sold["error"] and "cash_already_recorded" in sold["text"][0]
        _assert_clean([beside, copied, sold])

    def test_a_history_withholds_amounts_its_free_text_quotes(
        self, seeded: dict[str, Any], quoting: dict[str, str], live_server: LiveServer
    ) -> None:
        """#981: a description edit and a void's note that quote the row's
        amount lose it under ``withhold=amount``, and say so."""
        answers = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("get_transaction_history", {"transaction_id": tx, "withhold": ["amount"]})
                for tx in (quoting["edited"], quoting["zero"])
            ],
        )
        for answer in answers:
            assert not answer["error"], answer["text"]
            assert_quoted_amount_withheld(answer["structured"])
            assert _amount_at(_dump(answer), "42.17") < 0
        full = _call_all(
            live_server.url,
            seeded["token"],
            [("get_transaction_history", {"transaction_id": quoting["edited"]})],
        )[0]["structured"]
        assert QUOTING_DESCRIPTION in full["changes"][0]["detail"], full

    def test_withhold_leaves_out_exactly_its_field(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        tx = seeded["tx_ids"][0]
        payee, description, amount = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("get_transaction", {"transaction_id": tx, "withhold": ["payee"]}),
                ("get_transaction", {"transaction_id": tx, "withhold": ["description"]}),
                ("get_transaction", {"transaction_id": tx, "withhold": ["amount"]}),
            ],
        )
        p, d, a = payee["structured"], description["structured"], amount["structured"]
        assert p["payee"].startswith("py_") and p["description"] == "CANARY-DESC-ALPHA"
        assert {leg["amount"] for leg in p["postings"]} == {"-317.4300", "317.4300"}
        assert p["withheld"] == ["payee"]
        assert d["payee"] == "Zephyrine Bakery" and "description" not in d
        assert d["withheld"] == ["description"]
        assert all("amount" not in leg for leg in a["postings"])
        assert a["payee"] == "Zephyrine Bakery" and a["description"] == "CANARY-DESC-ALPHA"
        assert a["withheld"] == ["amount"]

    def test_withhold_and_include_refuse_what_they_do_not_take(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        """include adds back external identifiers only: payees, descriptions
        and amounts are returned unless withheld, and the error says so."""
        tx = seeded["tx_ids"][0]
        old, unknown = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("list_accounts", {"include": ["payee"]}),
                ("get_transaction", {"transaction_id": tx, "withhold": ["memo"]}),
            ],
        )
        assert old["error"] and "returned unless the call passes withhold" in old["text"][0]
        assert unknown["error"] and "unknown withhold field" in unknown["text"][0]

    def test_external_ids_are_withheld_by_default(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        default, included = _call_all(
            live_server.url,
            seeded["token"],
            [("list_accounts", {}), ("list_accounts", {"include": ["external_ids"]})],
        )
        assert all("external_id" not in a for a in default["structured"]["result"])
        assert all("external_id" in a for a in included["structured"]["result"])


class TestSeries:
    def test_resources_and_read_series_withhold_like_the_tools(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        """Review finding 1: the purser:// series carry every event label and
        amount, and the balance history every delta."""
        forecast, history = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("forecast_balance", {"account": "assets.checking", "days": 30}),
                ("balance_history", {"account": "assets.checking", "period": "30d"}),
            ],
        )
        uris = [forecast["structured"]["daily_uri"], history["structured"]["series_uri"]]
        answers = _call_all(
            live_server.url,
            seeded["token"],
            [("read_series", {"uri": u, "withhold": ALL}) for u in uris],
        )
        assert not [a for a in answers if a["error"]], answers
        _assert_clean(answers)
        body = json.loads(answers[1]["text"][0])
        assert body["withheld"] == ["amount"]
        assert all(set(p) == {"date", "balance"} for p in body["points"])

        (full,) = _call_all(
            live_server.url,
            seeded["token"],
            [("read_series", {"uri": uris[1]})],
        )
        assert "delta" in json.loads(full["text"][0])["points"][0]


class TestPartialAndNone:
    def test_amount_only_withholds_rule_and_bill_amounts(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        """Review finding 3: withholding only amounts withholds the amounts
        quoted in rule text and suggestion headlines too."""
        rules, suggestions = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("list_rules", {"withhold": ["amount"]}),
                ("list_suggestions", {"withhold": ["amount"]}),
            ],
        )
        for answer in (rules, suggestions):
            dumped = _dump(answer)
            for amount in (RULE_AMOUNT, "-52.83"):
                assert _amount_at(dumped, amount) < 0, (answer["tool"], amount)
        assert "Orrery Utilities" in _dump(suggestions)  # payees are not withheld

    def test_headlines_name_accounts_and_still_lose_the_withheld_values(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        """#552: a suggestion headline names its account ("on Checking"), and
        a name is not an identifier the scrubber leaves whole, so the
        headline is scrubbed like any text: the payee becomes its reference
        and the bill's name and amount go, in the inbox and the digest."""
        (plain,) = _call_all(live_server.url, seeded["token"], [("list_suggestions", {})])
        (shown,) = plain["structured"]["items"]
        # The estimate's own spelling (#556): U+2248, a space, U+2212.
        assert "monthly \u2248 \u221252.83 on Checking" in shown["headline"], shown["headline"]
        inbox, news = _call_all(
            live_server.url,
            seeded["token"],
            _private([("list_suggestions", {}), ("whats_new", {})]),
        )
        (card,) = inbox["structured"]["items"]
        (top,) = news["structured"]["suggestions"]["top"]
        for headline in (card["headline"], top["headline"]):
            assert " on Checking with py_" in headline, headline
            assert "assets.checking" not in headline
            assert "monthly \u2248 [withheld] on" in headline, headline
            for secret in ("Orrery", "Proposed", "52.83", "\u2212"):
                assert secret not in headline, (secret, headline)
        assert card["draft"]["account"] == "assets.checking"  # the path stays for calls

    def test_aggregates_are_never_overwritten(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        """Review finding 4: an aggregate equal to one withheld item stays a
        number."""
        forecast, recurring, news = _call_all(
            live_server.url,
            seeded["token"],
            _private(
                [
                    ("forecast_balance", {"account": "assets.checking", "days": 30}),
                    ("list_recurring", {}),
                    ("whats_new", {}),
                ]
            ),
        )
        f = forecast["structured"]
        for value in (f["end_balance"], f["start_balance"], f["low"]["balance"]):
            Decimal(value)
        Decimal(recurring["structured"]["monthly_total"])
        Decimal(news["structured"]["transactions"]["total"])
        Decimal(news["structured"]["upcoming"]["total"])

    def test_no_withhold_returns_everything_and_names_nothing(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        search, forecast, transaction = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("search_transactions", {}),
                ("forecast_balance", {"account": "assets.checking", "days": 30}),
                ("get_transaction", {"transaction_id": seeded["tx_ids"][0]}),
            ],
        )
        assert "withheld" not in search["structured"]
        assert any(i["payee"] == "Zephyrine Bakery" for i in search["structured"]["items"])
        assert all("amount" in i for i in search["structured"]["items"])
        assert "withheld" not in forecast["structured"]
        assert all("amount" in e for e in forecast["structured"]["events"])
        assert transaction["structured"]["description"] == "CANARY-DESC-ALPHA"


class TestReferences:
    def test_a_reference_is_stable_and_works_as_a_filter(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        (first,) = _call_all(
            live_server.url,
            seeded["token"],
            [("get_transaction", {"transaction_id": seeded["tx_ids"][0], "withhold": ["payee"]})],
        )
        ref = first["structured"]["payee"]
        (search,) = _call_all(
            live_server.url,
            seeded["token"],
            [("search_transactions", {"payee": ref, "withhold": ["payee"]})],
        )
        items = search["structured"]["items"]
        assert {i["id"] for i in items} == set(seeded["tx_ids"][:2])
        assert {i["payee"] for i in items} == {ref}

    def test_a_reference_in_free_text_is_refused(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        (first,) = _call_all(
            live_server.url,
            seeded["token"],
            [("get_transaction", {"transaction_id": seeded["tx_ids"][0], "withhold": ["payee"]})],
        )
        ref = first["structured"]["payee"]
        refused, unknown = _call_all(
            live_server.url,
            seeded["token"],
            [
                (
                    "create_transaction",
                    {
                        "account": "assets.checking",
                        "category": "expenses.dining",
                        "amount": "-1.00",
                        "date_": today().isoformat(),
                        "memo": f"lunch at {ref}",
                    },
                ),
                (
                    "create_transaction",
                    {
                        "account": "assets.checking",
                        "category": "expenses.dining",
                        "amount": "-1.00",
                        "date_": today().isoformat(),
                        "payee": "py_aaaaaaaaaa",
                    },
                ),
            ],
        )
        assert refused["error"] and "cannot contain a payee reference" in refused["text"][0]
        assert unknown["error"] and "unknown payee reference" in unknown["text"][0]

    def test_a_reference_names_the_payee_on_a_write(
        self, seeded: dict[str, Any], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        (first,) = _call_all(
            live_server.url,
            seeded["token"],
            [("get_transaction", {"transaction_id": seeded["tx_ids"][0], "withhold": ["payee"]})],
        )
        ref = first["structured"]["payee"]
        (created,) = _call_all(
            live_server.url,
            seeded["token"],
            [
                (
                    "create_transaction",
                    {
                        "account": "assets.checking",
                        "category": "expenses.dining",
                        "amount": "-2.00",
                        "date_": today().isoformat(),
                        "payee": ref,
                    },
                )
            ],
        )
        detail = admin_client.get(f"/transactions/{created['structured']['id']}").json()
        assert detail["payee"] == "Zephyrine Bakery"

    def test_references_survive_key_rotation(self, seeded: dict[str, Any]) -> None:
        """A reference is HMAC over the payee id under a wrapped DEK, so
        rotating the primary key re-wraps the DEK and leaves it unchanged."""
        import uuid

        from purser import crypto

        payee_id = uuid.uuid4()
        before = crypto.payee_ref(payee_id)
        crypto.reset_dek_cache()
        assert crypto.payee_ref(payee_id) == before
        assert before.startswith("py_") and len(before) == 13


class TestErrors:
    def test_a_refusal_is_scrubbed_when_the_call_withholds(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        """An error from a call that withholds amounts loses the single amount
        it would quote; one that withholds nothing keeps it."""
        args = {
            "transaction_id": seeded["tx_ids"][0],
            "lines": [
                {"category": "expenses.dining", "amount": "-100.00"},
                {"category": "expenses.groceries", "amount": "-100.00"},
            ],
            "dry_run": True,
        }
        private, plain = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("split_transaction", {**args, "withhold": ["amount"]}),
                ("split_transaction", args),
            ],
        )
        assert private["error"] and plain["error"], (private, plain)
        assert "317.43" in plain["text"][0]
        assert "317.43" not in private["text"][0]


class TestPresent:
    def test_present_links_the_rows_for_a_signed_in_user(
        self, seeded: dict[str, Any], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        ids = seeded["tx_ids"][:2]
        (presented,) = _call_all(
            live_server.url,
            seeded["token"],
            [("present", {"transaction_ids": ids, "note": "two largest"})],
        )
        url = presented["structured"]["url"]
        assert presented["structured"]["count"] == 2
        assert "/selection?" in url and "note=two+largest" in url
        query = url.split("?", 1)[1]
        rows = admin_client.get(f"/transactions/selection?{query}")
        assert rows.status_code == 200, rows.text
        assert [r["id"] for r in rows.json()] == ids
        assert rows.json()[0]["payee"] == "Zephyrine Bakery"
        agent = admin_client.get(
            f"/transactions/selection?{query}",
            headers={"Authorization": f"Bearer {seeded['token']}"},
        )
        assert agent.status_code == 403

    def test_present_refuses_an_unknown_id(
        self, seeded: dict[str, Any], live_server: LiveServer
    ) -> None:
        (refused,) = _call_all(
            live_server.url,
            seeded["token"],
            [("present", {"transaction_ids": ["00000000-0000-0000-0000-000000000000"]})],
        )
        assert refused["error"] and "unknown transaction id" in refused["text"][0]


class TestAudit:
    def test_a_call_that_includes_external_ids_records_the_request(
        self, seeded: dict[str, Any], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        """include is recorded as requested; ``disclosed`` (and its filter)
        needs the identifiers to have been returned, and these accounts have
        none, so a request alone proves nothing."""
        _call_all(
            live_server.url,
            seeded["token"],
            [("list_accounts", {"include": ["external_ids"]}), ("list_accounts", {})],
        )
        rows = admin_client.get("/audit", params={"limit": 100}).json()["items"]
        calls = [r for r in rows if (r.get("detail") or {}).get("tool") == "list_accounts"]
        requested = [r for r in calls if r["detail"]["requested_extra"]]
        assert len(requested) == 1
        assert requested[0]["detail"]["requested_extra"] == ["external_ids"]
        assert requested[0]["disclosed"] is None

    def test_the_row_says_whether_privacy_was_used_or_the_answer_was_identifiable(
        self, seeded: dict[str, Any], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        """#613: every call row records what it asked to withhold, what the
        answer withheld, and which identifiable fields it returned."""
        _call_all(
            live_server.url,
            seeded["token"],
            [("search_transactions", {"withhold": ALL}), ("search_transactions", {})],
        )

        def search_rows(**params: str) -> list[dict[str, Any]]:
            rows = admin_client.get("/audit", params={"limit": 100, **params}).json()
            return [
                r
                for r in rows["items"]
                if (r.get("detail") or {}).get("tool") == "search_transactions"
            ]

        (private,) = search_rows(privacy_requested="true")
        assert private["privacy_requested"] == sorted(ALL)
        assert private["identifiable"] == []
        assert set(private["detail"]["privacy"]["withheld"]) >= {"amount", "payee"}
        assert "payee" in str(private["detail"]["args"]["withhold"])

        (plain,) = search_rows(identifiable="true")
        assert plain["privacy_requested"] == []
        assert {"amount", "payee"} <= set(plain["identifiable"])

        activity = admin_client.get(
            "/audit/activity", params={"view": "sharing", "privacy": "requested"}
        ).json()["items"]
        assert any(
            e["action"] == "mcp.search_transactions" and set(e["privacy"]["requested"]) == set(ALL)
            for e in activity
        )
        identifiable = admin_client.get(
            "/audit/activity", params={"view": "sharing", "privacy": "identifiable"}
        ).json()["items"]
        assert all(e["privacy"]["identifiable"] for e in identifiable)
        assert any(e["action"] == "mcp.search_transactions" for e in identifiable)

    def test_a_spending_summary_row_names_what_its_groups_shared(
        self, seeded: dict[str, Any], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        """#939: grouped by payee (classic or against a baseline), each row's
        ``key`` is a payee's name; the call row says merchant names were
        shared and how many, or references only when the call withheld
        payees. Category and month groups share no payee."""
        period = today().strftime("%Y-%m")
        baseline = {"period": period, "baseline": "avg_3mo"}
        cases: list[tuple[dict[str, Any], str, str]] = [
            ({"group_by": "payee"}, "names", "payees"),
            ({"group_by": "payee", "withhold": ["payee"]}, "references", "payees"),
            ({"group_by": "payee", **baseline}, "names", "payees"),
            ({"group_by": "payee", **baseline, "withhold": ["payee"]}, "references", "payees"),
            ({"group_by": "category"}, "none", "categories"),
            ({"group_by": "month"}, "none", "months"),
        ]
        for args, shared, unit in cases:
            (answer,) = _call_all(live_server.url, seeded["token"], [("spending_summary", args)])
            assert not answer["error"], answer
            groups = answer["structured"]["rows"]
            assert groups, args
            rows = admin_client.get("/audit", params={"limit": 20}).json()["items"]
            row = next(r for r in rows if (r.get("detail") or {}).get("tool") == "spending_summary")
            summary = row["detail"]["sharing"]
            assert (summary["record_count"], summary["count_unit"]) == (len(groups), unit), args
            types = set(summary["data_types"])
            if shared == "names":
                assert any(g["key"] in PAYEES for g in groups), groups
                assert "payee" in row["identifiable"], args
                assert "Merchant names" in types, args
            elif shared == "references":
                assert not any(g["key"] in PAYEES for g in groups), groups
                assert "payee" not in row["identifiable"], args
                assert row["privacy_requested"] == ["payee"], args
                assert "Merchant references" in types and "Merchant names" not in types, args
            else:
                assert "payee" not in row["identifiable"], args
                assert not {"Merchant names", "Merchant references"} & types, args


class TestScrubberUnits:
    """The value scrub on its own (review findings 7 and 8)."""

    def _scrubber(self, withheld: set[str]) -> Any:
        from purser import privacy

        dictionary = privacy.Dictionary(
            payees={"BP": "py_aaaaaaaaaa", "Zephyrine Bakery": "py_bbbbbbbbbb"},
            refs={"py_aaaaaaaaaa": "BP", "py_bbbbbbbbbb": "Zephyrine Bakery"},
            narratives={"Canary Gym Plan"},
            item_amounts={"-23.4100"},
        )
        emits = privacy.Emits(payee=True, narrative=True)
        return privacy.Scrubber(withheld=withheld, emits=emits, dictionary=dictionary)

    def test_short_and_differently_cased_names_are_replaced(self) -> None:
        s = self._scrubber({"payee", "description"})
        assert s.text("biggest move BP -45.00") == "biggest move py_aaaaaaaaaa -45.00"
        assert s.text("mostly zephyrine bakery (3 vs 1)") == "mostly py_bbbbbbbbbb (3 vs 1)"
        assert s.text("canary gym plan: weekly") == "[withheld]: weekly"
        assert s.text("BPX and 1BP stay") == "BPX and 1BP stay"

    def test_numbers_are_never_value_scrubbed(self) -> None:
        s = self._scrubber({"amount"})
        assert s.text("-23.41") == "-23.41"  # an aggregate that equals a bill
        assert s.text("Gym: weekly -23.41 on assets.checking") == (
            "Gym: weekly [withheld] on assets.checking"
        )

    def test_an_estimate_loses_its_amount_whole(self) -> None:
        """#556: an estimate reads "≈" and the amount with a real minus sign
        (U+2212); the whole amount goes, the sign with it, so the direction
        does not leak."""
        from decimal import Decimal

        from purser import privacy, suggestions

        s = self._scrubber({"amount"})
        estimate = suggestions.estimate_text(Decimal("-23.4100"))
        assert estimate == "\u2248 \u221223.41"
        assert s.text(f"Gym: weekly {estimate} on assets.checking") == (
            "Gym: weekly \u2248 [withheld] on assets.checking"
        )
        assert s.text("Gym: weekly \u2248 \u221223.4100 on assets.checking") == (
            "Gym: weekly \u2248 [withheld] on assets.checking"
        )
        assert s.text("\u221223.41") == "[withheld]"  # not a plain number: scrubbed
        assert s.error(f"Gym is {estimate} weekly") == "Gym is \u2248 [withheld] weekly"
        assert s.error("due \u22121,234.56 today") == "due [withheld] today"
        forms = privacy.amount_forms("-1234.5")
        assert {"\u22121234.50", "\u22121,234.50", "-1,234.50", "1,234.50"} <= forms
        assert not any(f.startswith("\u2212") for f in privacy.amount_forms("1234.5"))
        # Text a person writes drops the cents (#1003): "rent 1,200".
        assert {"1200", "1,200", "-1,200", "1,200.00"} <= privacy.amount_forms("-1200.0000")
        assert privacy.KnownAmounts(["-1200.0000"]).sub("rent 1200, $1,200 or 1200.00") == (
            "rent [withheld], $[withheld] or [withheld]",
            True,
        )
        assert privacy.amount_forms("-0.00") == set()

    def test_nested_references_resolve_and_free_text_refuses(self) -> None:
        import pytest

        from purser import privacy

        dictionary = privacy.Dictionary(refs={"py_aaaaaaaaaa": "BP"})
        out = privacy.resolve_inputs(
            {"edits": {"payee": "py_aaaaaaaaaa"}, "match_text": "py_aaaaaaaaaa"}, dictionary
        )
        assert out == {"edits": {"payee": "BP"}, "match_text": "BP"}
        with pytest.raises(privacy.DisclosureError, match="cannot contain"):
            privacy.resolve_inputs({"edits": {"name": "fuel at py_aaaaaaaaaa"}}, dictionary)
        with pytest.raises(privacy.DisclosureError, match="on its own"):
            privacy.resolve_inputs({"payee": "near py_aaaaaaaaaa"}, dictionary)

    def test_errors_lose_names_and_amounts(self) -> None:
        s = self._scrubber({"payee", "description", "amount"})
        out = s.error("leg BP is -45.00 and Canary Gym Plan is due")
        assert "BP" not in out and "-45.00" not in out and "Canary Gym Plan" not in out


class TestIdentifiersSurvive:
    """Second review, finding 1: a payee or bill named like an account path
    segment must not rewrite the path, or the agent's next call breaks."""

    def test_paths_uris_and_ids_are_never_value_scrubbed(self) -> None:
        from purser import privacy

        dictionary = privacy.Dictionary(
            payees={"Mortgage": "py_cccccccccc", "76": "py_dddddddddd"},
            refs={"py_cccccccccc": "Mortgage", "py_dddddddddd": "76"},
            narratives={"Rent", "Interest"},
        )
        s = privacy.Scrubber(
            withheld={"payee", "description"},
            emits=privacy.Emits(payee=True, narrative=True),
            dictionary=dictionary,
        )
        for kept in (
            "assets.mortgage",
            "expenses.housing.rent",
            "income.interest",
            "purser://forecast/assets.mortgage/14d",
            "[liabilities.mortgage]",
            "0b5c4c86-5b1e-4f7a-9a43-2f1d8f1c2a10",
        ):
            assert s.text(kept) == kept
        assert s.text("paid Mortgage.") == "paid py_cccccccccc."
        assert (
            s.text("Rent: monthly on assets.checking") == "[withheld]: monthly on assets.checking"
        )
        assert s.text("76") == "py_dddddddddd"  # a number-like payee is still a payee

    def test_a_date_keeps_its_day_when_an_amount_is_withheld(self) -> None:
        """#1427: a dropped -15.00 is spelled ``15`` too, and the day of
        ``2026-12-15`` must not be taken for it."""
        from purser import privacy

        s = privacy.Scrubber(
            withheld={"amount"},
            emits=privacy.Emits(amount=("amount",)),
            dictionary=privacy.Dictionary(),
        )
        out = privacy.scrub(
            {
                "amount": "-15.0000",
                "date": "2026-12-15",
                "at": "2026-12-15T10:15:00+00:00",
                "note": "refund of 15",
            },
            s,
        )
        assert out["date"] == "2026-12-15" and out["at"] == "2026-12-15T10:15:00+00:00"
        assert "amount" not in out and out["note"] == "refund of [withheld]"

    def test_an_account_named_like_a_payee_keeps_its_path_end_to_end(
        self, seeded: dict[str, Any], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        r = admin_client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.dining",
                "amount": "-4.44",
                "date": today().isoformat(),
                "payee": "Checking",
                "status": "posted",
            },
        )
        assert r.status_code == 201, r.text
        (forecast,) = _call_all(
            live_server.url,
            seeded["token"],
            [("forecast_balance", {"account": "assets.checking", "days": 30, "withhold": ALL})],
        )
        f = forecast["structured"]
        assert f["account"] == "assets.checking"
        (series,) = _call_all(
            live_server.url,
            seeded["token"],
            [("read_series", {"uri": f["daily_uri"], "withhold": ALL})],
        )
        assert not series["error"], series["text"]
        assert json.loads(series["text"][0])["account"] == "assets.checking"


class TestSeriesDisclosure:
    def test_read_series_with_withhold_is_recorded(
        self, seeded: dict[str, Any], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        """Second review, finding 3: the series read records the call's choice."""
        (forecast,) = _call_all(
            live_server.url,
            seeded["token"],
            [("forecast_balance", {"account": "assets.checking", "days": 30})],
        )
        _call_all(
            live_server.url,
            seeded["token"],
            [("read_series", {"uri": forecast["structured"]["daily_uri"], "withhold": ALL})],
        )
        rows = admin_client.get("/audit", params={"privacy_requested": "true", "limit": 50}).json()
        tools = [(r.get("detail") or {}).get("tool") for r in rows["items"]]
        assert "read_series" in tools


def test_attention_latest_amount_respects_mcp_disclosure(
    seeded: dict[str, Any],
    live_server: LiveServer,
    db_session: Session,
) -> None:
    from purser.models import Suggestion

    row = db_session.get(Suggestion, uuid.UUID(seeded["suggestion"]))
    assert row is not None
    row.evidence = {**(row.evidence or {}), "amount": {"latest": "-73.19", "price_changed": True}}
    db_session.commit()
    hidden, included = _call_all(
        live_server.url,
        seeded["token"],
        [("list_suggestions", {"withhold": ["amount"]}), ("list_suggestions", {})],
    )
    assert _amount_at(_dump(hidden), "73.19") < 0
    assert "73.19" in _dump(included)


def test_bank_logins_never_name_a_connection_or_provider_id(
    seeded: dict[str, Any], live_server: LiveServer
) -> None:
    """A Needs attention bank-connection item (#688) names its login by an
    opaque reference: neither the connection's id nor the provider's login id
    (Plaid's Item id, SimpleFIN's connection id), which an agent's token never
    sees anywhere else (decision 100), in its id, url or text."""
    import purser.db
    from purser import audit
    from purser.models import Connection

    item_id = "item-" + uuid.uuid4().hex
    with purser.db.get_sessionmaker()() as session:
        connection = Connection(provider="plaid", status="warning")
        session.add(connection)
        session.flush()
        audit.record(
            session,
            actor_token_id=None,
            action="connection.sync",
            entity_type="connection",
            entity_id=connection.id,
            after={
                "feed_health": {
                    "logins": {
                        item_id: {
                            "institution": "Example Brokerage",
                            "code": "con.auth",
                            "message": "Sign in again.",
                        }
                    }
                }
            },
        )
        session.commit()
        connection_id = str(connection.id)
    try:
        answers = _call_all(
            live_server.url,
            seeded["token"],
            [("needs_attention", {"limit": 10, "kind": "bank_connections"}), ("feed_status", {})],
        )
    finally:
        # Connections outlive reset_db: leave no login problem behind.
        with purser.db.get_sessionmaker()() as session:
            session.get(Connection, uuid.UUID(connection_id)).status = "disabled"  # type: ignore[union-attr]
            session.commit()
    assert not any(a["error"] for a in answers), answers
    text = json.dumps([[a["text"], a["structured"]] for a in answers])
    group = answers[0]["structured"]["groups"][0]
    assert group["key"] == "bank_connections"
    item = next(i for i in group["items"] if i["institution"] == "Example Brokerage")
    assert item["id"].startswith("bl_") and item["action"] == "repair"
    assert item_id not in text
    assert connection_id not in text


def test_plaid_investment_history_reaches_agents_without_ids_amounts_or_text(
    seeded: dict[str, Any], live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Plaid link's investment history (#688 slice 2) reaches an agent only
    as reasons and counts (feed_status's problems, Needs attention's bank
    connections). No Plaid row id, security id, Item id or account id, no row
    description and no amount (an account's reported cash, a row's amount),
    whatever the call withholds."""
    from datetime import timedelta

    import purser.db
    from purser.feed import service
    from purser.models import Connection
    from tests import plaid_fake as fake
    from tests.conftest import today
    from tests.test_feed_plaid_sync import map_both, new_link, set_keys

    plaid = fake.FakePlaid().standard().install(monkeypatch)
    d = today() - timedelta(days=30)
    plaid.history(
        [
            fake.inv_tx(
                "itx-secret-buy",
                "acct-ira",
                on=d,
                type_="buy",
                amount="30",
                quantity="3",
                price="10",
                security_id="sec-aaax",
                name="BUY CANARY",
            ),
            fake.inv_tx(
                "itx-secret-cancel",
                "acct-ira",
                on=d,
                type_="cancel",
                amount="-29.37",
                security_id="sec-aaax",
                name="CANCEL CANARY",
                cancels="itx-nowhere",
            ),
            fake.inv_tx(
                "itx-secret-401k",
                "acct-401k",
                on=d,
                type_="cash",
                subtype="deposit",
                amount="-777.31",
                name="DEPOSIT CANARY",
            ),
        ]
    )
    with purser.db.get_sessionmaker()() as session:
        fake.clear_plaid(session)
        set_keys(session)
        connection = new_link(session, item_id="item-secret-canary")
        service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
        session.commit()
        map_both(session, connection)
        service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
        session.commit()
        connection_id = str(connection.id)
    try:
        answers = _call_all(
            live_server.url,
            seeded["token"],
            [
                ("feed_status", {}),
                ("needs_attention", {"limit": 10, "kind": "bank_connections"}),
                (
                    "needs_attention",
                    {
                        "limit": 10,
                        "kind": "bank_connections",
                        "withhold": ["amount", "description", "payee"],
                    },
                ),
            ],
        )
    finally:
        with purser.db.get_sessionmaker()() as session:
            session.get(Connection, uuid.UUID(connection_id)).status = "disabled"  # type: ignore[union-attr]
            session.commit()
    assert not any(a["error"] for a in answers), answers
    status = answers[0]["structured"]
    login = next(lg for lg in status["logins"] if lg["provider"] == "plaid")
    assert login.get("action") is None  # healthy: the history landed at once
    problems = sorted(p for a in status["attention"] for p in a["problems"])
    assert any(p.startswith("cash_mismatch") for p in problems), problems
    text = "\n".join(_dump(a) for a in answers)
    for secret in (
        "itx-secret",
        "sec-aaax",
        "item-secret-canary",
        "acct-ira",
        "acct-401k",
        connection_id,
        "CANARY",
    ):
        assert secret not in text, secret
    for amount in ("29.37", "777.31", "12345.67"):
        assert _amount_at(text, amount) < 0, amount


# A Plaid link's investment history (#688 slice 2), for both canaries'
# whole-surface walks. One Item, four investment accounts:
#   - acct-ira: the broker's cash is trusted, so its history lands on the
#     broker anchor (ordinary cash rows, marked buys and a sale, a row of no
#     type held for review, a cancellation resolved with a note and then
#     changed, so one resolution supersedes another, an unresolved one whose
#     cash is held, and a dividend in another currency, a note);
#   - acct-canary-ledger: its true-up is off, so it lands on the ledger anchor;
#   - acct-401k (the standard one): its cash disagrees, so its rows wait with
#     a Needs attention item (cash_mismatch);
#   - acct-canary-unvested: unvested units, so its rows wait with a standing
#     note (unvested_holdings); its buy's share movement is recorded anyway.
# Every row is dated this month (clamped to the 1st, like ROWS), each text
# group has two rows, and no aggregate an agent may see equals one row's
# amount. Plaid's own ids and the masks below must never reach a token.
PLAID_ITEM = "item-canary-history-7f3a"
PLAID_ACCOUNTS = (
    # (Plaid account id, Plaid's name, mask, the ledger name a person gives it)
    ("acct-ira", "Example IRA", plaid_fake.IRA_MASK, "Canary Retirement"),
    ("acct-401k", "Example 401k", plaid_fake.K401_MASK, "Canary Workplace Plan"),
    ("acct-canary-ledger", "Example Taxable", "8M2Q", "Canary Taxable"),
    ("acct-canary-unvested", "Example Stock Plan", "U7", "Canary Stock Plan"),
)
PLAID_IRA_CASH = "1287.39"
PLAID_TEXTS = [
    "CANARY-PLAID-DIV",
    "CANARY-PLAID-BUY",
    "CANARY-PLAID-SELL",
    "CANARY-PLAID-ODD",
    "CANARY-PLAID-CANCEL",
    "CANARY-PLAID-CAD",
    "CANARY-PLAID-LEDGER",
    "CANARY-PLAID-WAITING",
    "CANARY-PLAID-UNVESTED",
    "CANARY-PLAID-UNREADABLE",
]
PLAID_IDS = ["itx-canary-", "sec-canary-", PLAID_ITEM, "acct-canary-", "8M2Q"]
# Securities with no ticker and no name (#1013): a holding of one and a
# movement naming another (not in any catalog) take ``UNKNOWN`` and a tag as
# their symbol, never Plaid's id, so the walks prove ``sec-canary-`` stays out.
PLAID_ANON_HELD = "sec-canary-anon-held"
PLAID_ANON_MOVED = "sec-canary-anon-moved"
# Each Plaid row's own amount (Plaid's sign: positive leaves the account).
# The two cancellation targets share one amount on purpose: both are
# candidates, so the resolution can be changed from one to the other.
PLAID_ROWS: list[tuple[str, str, str, str | None, str, str | None, str, str]] = [
    # (id, account, type, subtype, amount, quantity, security, name)
    ("itx-canary-div-1", "acct-ira", "cash", "dividend", "-38.17", None, "", PLAID_TEXTS[0]),
    ("itx-canary-div-2", "acct-ira", "cash", "dividend", "-41.29", None, "", PLAID_TEXTS[0]),
    ("itx-canary-buy-1", "acct-ira", "buy", "buy", "212.53", "2", "sec-aaax", PLAID_TEXTS[1]),
    ("itx-canary-buy-2", "acct-ira", "buy", "buy", "97.61", "1", "sec-aaax", PLAID_TEXTS[1]),
    ("itx-canary-buy-3", "acct-ira", "buy", "buy", "97.61", "1", "sec-aaax", PLAID_TEXTS[1]),
    ("itx-canary-sell-1", "acct-ira", "sell", "sell", "-143.77", "-1", "sec-aaax", PLAID_TEXTS[2]),
    ("itx-canary-sell-2", "acct-ira", "sell", "sell", "-61.53", "-0.5", "sec-aaax", PLAID_TEXTS[2]),
    ("itx-canary-odd-1", "acct-ira", "", None, "-27.43", "2", "sec-aaax", PLAID_TEXTS[3]),
    ("itx-canary-odd-2", "acct-ira", "", None, "-19.87", "1", "sec-aaax", PLAID_TEXTS[3]),
    ("itx-canary-odd-3", "acct-ira", "", None, "-11.83", "1", PLAID_ANON_MOVED, PLAID_TEXTS[3]),
    ("itx-canary-cancel-1", "acct-ira", "cancel", None, "-97.61", "1", "sec-aaax", PLAID_TEXTS[4]),
    ("itx-canary-cancel-2", "acct-ira", "cancel", None, "-64.19", "1", "sec-aaax", PLAID_TEXTS[4]),
    ("itx-canary-cad", "acct-ira", "cash", "dividend", "-9.83", None, "", PLAID_TEXTS[5]),
    # A long name: imported as stated (#688, decision 192).
    ("itx-canary-long", "acct-ira", "cash", "dividend", "-3.97", None, "",
     PLAID_TEXTS[9] + "-" + "X" * 1000),
    ("itx-canary-ldiv", "acct-canary-ledger", "cash", "dividend", "-18.37", None, "",
     PLAID_TEXTS[6]),
    ("itx-canary-lbuy", "acct-canary-ledger", "buy", "buy", "106.47", "1", "sec-aaax",
     PLAID_TEXTS[6]),
    ("itx-canary-kdep", "acct-401k", "cash", "deposit", "-771.53", None, "", PLAID_TEXTS[7]),
    ("itx-canary-kdiv", "acct-401k", "cash", "dividend", "-33.91", None, "", PLAID_TEXTS[7]),
    ("itx-canary-udiv", "acct-canary-unvested", "cash", "dividend", "-12.71", None, "",
     PLAID_TEXTS[8]),
    ("itx-canary-ubuy", "acct-canary-unvested", "buy", "buy", "48.36", "1", "sec-bbbx",
     PLAID_TEXTS[8]),
]  # fmt: skip
PLAID_AMOUNTS = sorted({row[4].lstrip("-") for row in PLAID_ROWS})


def _plaid_history_holdings() -> dict[str, Any]:
    """The standard holdings answer with the two canary accounts added: the
    IRA's cash at PLAID_IRA_CASH (it reconciles), the 401(k) as standard (its
    cash disagrees), a taxable account (its true-up is off) and a stock plan
    holding unvested units."""
    body = plaid_fake.holdings_body(PLAID_ITEM)
    ira = next(a for a in body["accounts"] if a["account_id"] == "acct-ira")
    ira["balances"]["current"] = Decimal("320.75") + Decimal(PLAID_IRA_CASH)
    usd = next(
        h
        for h in body["holdings"]
        if h["account_id"] == "acct-ira" and h["security_id"] == "sec-usd"
    )
    usd["quantity"] = usd["institution_value"] = Decimal(PLAID_IRA_CASH)
    for account_id, name, mask, *_ in PLAID_ACCOUNTS[2:]:
        account = json.loads(plaid_fake.dumps(ira))
        account.update(account_id=account_id, name=name, mask=mask, subtype="brokerage")
        body["accounts"].append(account)
    taxable = body["accounts"][-2]
    taxable["balances"]["current"] = Decimal("620.34")
    plan = body["accounts"][-1]
    plan["balances"]["current"] = Decimal("563.12")
    body["securities"].append(plaid_fake.security(PLAID_ANON_HELD))
    body["holdings"] += [
        plaid_fake.holding("acct-canary-ledger", "sec-aaax", "1", "106.92", "106.92"),
        plaid_fake.holding("acct-canary-ledger", "sec-usd", "500", "1", "500"),
        plaid_fake.holding("acct-canary-ledger", PLAID_ANON_HELD, "2", "6.71", "13.42"),
        plaid_fake.holding(
            "acct-canary-unvested",
            "sec-bbbx",
            "10",
            "50",
            "500",
            vested_quantity=Decimal("4"),
            vested_value=Decimal("200"),
        ),
        plaid_fake.holding("acct-canary-unvested", "sec-usd", "63.12", "1", "63.12"),
    ]
    return body


def _plaid_history_rows() -> list[dict[str, Any]]:
    first = today().replace(day=1)
    out = []
    for n, (tx_id, account, type_, subtype, amount, quantity, security, name) in enumerate(
        PLAID_ROWS
    ):
        out.append(
            plaid_fake.inv_tx(
                tx_id,
                account,
                # A cancellation after every trade it may name.
                on=max(today() - timedelta(days=1 if "cancel" in tx_id else 2 + n % 5), first),
                type_=type_ or None,
                subtype=subtype,
                amount=amount,
                quantity=quantity or "0",
                price="0" if quantity is None else "97.61",
                security_id=security or None,
                name=name,
                currency="CAD" if tx_id == "itx-canary-cad" else "USD",
            )
        )
    return out


@pytest.fixture
def plaid_history(
    seeded: dict[str, Any], admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Any]]:
    """The Plaid investment history above, synced through tests/plaid_fake.py;
    undone after the test (connections outlive reset_db). Yields the ids a
    canary needs."""
    import purser.db
    from purser import appsettings, lineage, starting_balance
    from purser.feed import plaid_link, service
    from purser.models import ShareMovement, Transaction

    plaid = plaid_fake.FakePlaid().standard(item_id=PLAID_ITEM)
    plaid.answer("/investments/holdings/get", _plaid_history_holdings())
    plaid.history([])  # the first sync, before any account is mapped
    plaid.install(monkeypatch)
    with purser.db.get_sessionmaker()() as session:
        plaid_fake.clear_plaid(session)
        plaid_link.set_keys(
            session,
            client_id=plaid_fake.CLIENT_ID,
            secret=plaid_fake.SECRET,
            environment="sandbox",
            actor_token_id=None,
        )
        session.commit()
        appsettings.invalidate()
        connection = plaid_link._create_connection(
            session,
            access_token=plaid_fake.ACCESS_TOKEN_MARK,
            item_id=PLAID_ITEM,
            institution_id=plaid_fake.INSTITUTION_ID,
            institution_name=plaid_fake.INSTITUTION,
            environment="sandbox",
            actor_token_id=None,
        )
        session.commit()
        service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
        session.commit()
        accounts = {}
        for external_id, _name, _mask, ledger_name in PLAID_ACCOUNTS:
            accounts[external_id] = service.map_account(
                session,
                connection_id=connection.id,
                external_id=external_id,
                create={"name": ledger_name, "type": "brokerage"},
                actor_token_id=None,
            )
        accounts["acct-canary-ledger"].balance_true_up = False
        session.commit()
        plaid.history(_plaid_history_rows())
        result = service.sync_connection(session, connection_id=connection.id, actor_token_id=None)
        session.commit()
        connection_id = connection.id
        ids = {key: account.id for key, account in accounts.items()}
        paths = {key: account.path for key, account in accounts.items()}
    try:
        history = result["investment_history"]
        assert history["status"] == "listed", history
        ira = ids["acct-ira"]
        with purser.db.get_sessionmaker()() as session:
            opening = {
                key: str(starting_balance.get(session, ids[key]).transaction_id)  # type: ignore[union-attr]
                for key in ("acct-ira", "acct-canary-ledger")
            }
            buy = (
                session.execute(
                    select(ShareMovement).where(
                        ShareMovement.account_id == ira, ShareMovement.kind == "buy"
                    )
                )
                .scalars()
                .first()
            )
            assert buy is not None
            landed = session.execute(
                select(Transaction.id).where(Transaction.content_hash == buy.cash_identity)
            ).scalar_one()
            marked_buy = lineage.current_rows(session, {landed})[landed]
            assert session.get(Transaction, marked_buy) is not None
        yield {
            "connection": str(connection_id),
            "accounts": {key: str(value) for key, value in ids.items()},
            "paths": paths,
            "opening": opening,
            "marked_buy": str(marked_buy),
        }
    finally:
        with purser.db.get_sessionmaker()() as session:
            plaid_fake.clear_plaid(session)


def _plaid_read_calls(plaid_history: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The read calls that reach the Plaid history's own rows and states."""
    paths = plaid_history["paths"]
    return [
        ("feed_status", {}),
        ("needs_attention", {"limit": 10, "kind": "bank_connections"}),
        ("search_transactions", {"account": paths["acct-ira"]}),
        ("search_transactions", {"account": paths["acct-canary-ledger"]}),
        ("get_transaction", {"transaction_id": plaid_history["opening"]["acct-ira"]}),
        ("get_transaction", {"transaction_id": plaid_history["opening"]["acct-canary-ledger"]}),
        ("get_transaction", {"transaction_id": plaid_history["marked_buy"]}),
        ("balance_history", {"account": paths["acct-ira"], "period": "30d"}),
        ("list_holdings", {"account": paths["acct-canary-ledger"]}),
        ("list_accounts", {}),
    ]


def _assert_plaid_reached(answers: list[dict[str, Any]], plaid_history: dict[str, Any]) -> None:
    """The withheld walk saw the Plaid history, so the leak check above
    proved something: the true-up's reasons on feed_status, both starting
    balances (their amounts gone) and the marked buy. No answer names a mask
    or a Plaid id (#961)."""
    paths = plaid_history["paths"]
    status = next(a["structured"] for a in answers if a["tool"] == "feed_status")
    problems = {
        a["account"]: a["problems"]
        for a in status["attention"]
        if a.get("account") in paths.values()
    }
    assert any(p.startswith("cash_mismatch") for p in problems[paths["acct-401k"]]), problems
    assert "unvested_holdings" in problems[paths["acct-canary-unvested"]], problems
    details = [
        a["structured"]
        for a in answers
        if a["tool"] == "get_transaction"
        and a["structured"].get("id")
        in (*plaid_history["opening"].values(), plaid_history["marked_buy"])
    ]
    assert len(details) == 3, details
    assert all("amount" not in leg for d in details for leg in d["postings"]), details
    # The holding of a security with no ticker and no name, under its tag
    # (#1013): the leak check proves Plaid's id for it stays out.
    held = next(a for a in answers if a["tool"] == "list_holdings")
    assert "UNKNOWN #" in _dump(held), _dump(held)[:500]
    for answer in answers:
        leaks = plaid_fake.mask_leaks(_dump(answer), item_id=PLAID_ITEM)
        assert not leaks, (answer["tool"], leaks)


def test_no_tool_gives_a_token_a_plaid_mask_or_account_id(
    seeded: dict[str, Any], live_server: LiveServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Plaid link whose accounts have awkward masks (two digits, a letter,
    empty, very long, two accounts sharing a name; #961). The agent reads
    feed_status and Needs attention, asks map_feed_accounts for the plan and
    applies it, then makes every read call of the canary: no answer holds a
    mask (as a name suffix, in a ledger name or path, under a mask key), a
    Plaid account id or the Item id."""
    import purser.db

    with purser.db.get_sessionmaker()() as session:
        _connection_id, item_id = plaid_fake.seed_awkward_link(session, monkeypatch)
    try:
        (plan,) = _call_all(live_server.url, seeded["token"], [("map_feed_accounts", {})])
        assert not plan["error"], plan["text"]
        # This link's accounts (connections other tests left behind outlive
        # reset_db): both standard ones and every awkward one wait.
        refs = [
            {"ref": line["ref"]}
            for line in plan["structured"]["plan"]
            if line["action"] == "map" and line["institution"] == plaid_fake.INSTITUTION
        ]
        assert len(refs) == 2 + len(plaid_fake.AWKWARD_ACCOUNTS), plan["structured"]
        answers = [
            plan,
            *_call_all(
                live_server.url,
                seeded["token"],
                [
                    ("feed_status", {}),
                    ("map_feed_accounts", {"accounts": refs}),
                    ("feed_status", {}),
                    ("needs_attention", {"limit": 10}),
                    *_read_calls(seeded),
                ],
            ),
        ]
        failed = [(a["tool"], a["text"]) for a in answers if a["error"]]
        assert not failed, failed
        leaks = [
            (a["tool"], found)
            for a in answers
            if (found := plaid_fake.mask_leaks(_dump(a), item_id=item_id))
        ]
        assert not leaks, leaks
        # The walk reached the Plaid accounts, under their own names.
        status = answers[1]["structured"]
        waiting = {a["name"] for a in status["attention"]}
        assert {name for _, name, _ in plaid_fake.AWKWARD_ACCOUNTS} <= waiting, status
        listed = json.dumps(next(a for a in answers if a["tool"] == "list_accounts")["structured"])
        assert "Canary Rollover" in listed and "assets.canary_rollover" in listed
    finally:
        with purser.db.get_sessionmaker()() as session:
            plaid_fake.clear_plaid(session)


# The split backing surfaces (#627): an automatic attach (whats_new
# splits_backed, the Done for you item in needs_attention, the split's lines
# in get_transaction) and open split_backing cards (list_suggestions'
# drafts). Their own seed, so the canary above keeps its exact aggregates.
SB_PAYEE = "Pellucid Payroll"
SB_TEXTS = ["CANARY-SB-CONTRIB", "CANARY-SB-FUND-ONE", "CANARY-SB-FUND-TWO"]
SB_AMOUNTS = ["611.17", "433.21"]


def _merge_calls(c: TestClient, engine: Any) -> list[tuple[str, dict[str, Any]]]:
    """Split entries on the card and the card's bank rows for the merge
    tools (#1042): one entry and row a dry-run merge and a dry-run keep
    name, and one merge a dry-run unmerge names, with its record read."""
    entries, rows = [], []
    for amount, line in (("-25.00", "-15.00"), ("-26.00", "-16.00")):
        r = c.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.dining",
                "amount": amount,
                "date": today().isoformat(),
                "status": "posted",
            },
        )
        assert r.status_code in (200, 201), r.text
        r = c.put(
            f"/transactions/{r.json()['id']}/split",
            json={
                "lines": [
                    {"category": "expenses.dining", "amount": "-10.00"},
                    {"category": "[liabilities.card]", "amount": line},
                ]
            },
        )
        assert r.status_code == 200, r.text
        entries.append(str(r.json()["transaction_id"]))
        rows.append(
            _sb_row(engine, "liabilities.card", line[1:], today(), "Merge Bank", "MERGE ROW")
        )
    link = [
        _sb_row(engine, "assets.checking", "-77.00", today(), PAYEES[1], "LINK OUT"),
        _sb_row(engine, "liabilities.card", "77.00", today(), PAYEES[1], "LINK IN"),
    ]
    # A split entry whose payee a draft transfer rule already covers by its
    # prefix (decision 241): merging it with create_rule names that rule as
    # a sentence (covered_by), which quotes the rule's text.
    r = c.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.dining",
            "amount": "-27.00",
            "payee": f"{RULE_TEXT} Market",
            "date": today().isoformat(),
            "status": "posted",
        },
    )
    assert r.status_code in (200, 201), r.text
    r = c.put(
        f"/transactions/{r.json()['id']}/split",
        json={
            "lines": [
                {"category": "expenses.dining", "amount": "-10.00"},
                {"category": "[liabilities.card]", "amount": "-17.00"},
            ]
        },
    )
    assert r.status_code == 200, r.text
    covered_entry = str(r.json()["transaction_id"])
    covered_row = _sb_row(engine, "liabilities.card", "17.00", today(), "Merge Bank", "MERGE ROW")
    accounts = {a["path"]: a["id"] for a in c.get("/accounts").json()}
    r = c.post(
        "/rules",
        json={
            "type": "transfer_link",
            "pair_account_a": accounts["assets.checking"],
            "pair_account_b": accounts["liabilities.card"],
            "match_field": "payee",
            "match_mode": "prefix",
            "match_text": RULE_TEXT,
        },
    )
    assert r.status_code == 201, r.text
    made = c.post(
        "/merges", json={"entries": [{"transaction_id": entries[1]}], "row_ids": [rows[1]]}
    )
    assert made.status_code == 200, made.text
    merge_id = made.json()["merge_id"]
    (record,) = made.json()["rows"]
    return [
        (
            "merge_split_entries",
            {"entries": [{"transaction_id": entries[0]}], "row_ids": [rows[0]], "dry_run": True},
        ),
        ("keep_split_entries", {"entries": [{"transaction_id": entries[0]}], "dry_run": True}),
        ("mark_cleared", {"transaction_id": entries[0], "account": "liabilities.card"}),
        ("unmerge", {"merge_id": merge_id, "dry_run": True}),
        ("get_transaction", {"transaction_id": record["transaction_id"]}),
        # A link's rule (decision 241): its sentence names the payee.
        ("preview_link_rule", {"transaction_ids": link}),
        ("confirm_transfer", {"outgoing_id": link[0], "incoming_id": link[1]}),
        (
            "merge_split_entries",
            {
                "entries": [{"transaction_id": covered_entry}],
                "row_ids": [covered_row],
                "create_rule": True,
            },
        ),
    ]


def _sb_row(engine: Any, path: str, amount: str, on: date, payee: str, text: str) -> str:
    from sqlalchemy import text as sql

    from purser import crypto
    from purser.core import ledger as core

    with engine.begin() as conn:
        payee_id = (
            conn.execute(
                sql("SELECT id FROM payees WHERE name_bidx = :b"),
                {"b": crypto.blind_index(core.normalize_payee(payee))},
            ).scalar()
            or conn.execute(
                sql("INSERT INTO payees (name_enc, name_bidx) VALUES (:n, :b) RETURNING id"),
                {"n": crypto.encrypt(payee), "b": crypto.blind_index(core.normalize_payee(payee))},
            ).scalar_one()
        )
        tx = conn.execute(
            sql(
                "INSERT INTO transactions (date, payee_id, description_enc, status, origin,"
                " content_hash) VALUES (:d, :p, :t, 'posted', 'import', :h) RETURNING id"
            ),
            {"d": on, "p": payee_id, "t": crypto.encrypt(text), "h": uuid.uuid4().hex},
        ).scalar_one()
        conn.execute(
            sql(
                "INSERT INTO postings (transaction_id, account_id, amount, currency) SELECT"
                " :t, id, CASE WHEN path = :real THEN :a ELSE -CAST(:a AS NUMERIC) END, 'USD'"
                " FROM accounts WHERE path IN (:real, 'expenses.groceries')"
            ),
            {"t": tx, "real": path, "a": amount},
        )
    return str(tx)


class TestBudgetThresholdCanary:
    def test_whats_new_keeps_a_budget_lines_own_figures_back(
        self, seeded: dict[str, Any], budget_over: None, live_server: LiveServer
    ) -> None:
        """whats_new's budget lines (from budget.threshold) drop the line's
        target, what its schedules still expect and the overage (the actual,
        an aggregate, less the target) with ``amount``, as budget_status does
        per line; the actual stays (#979)."""
        calls = [("whats_new", {})]
        (plain,) = _call_all(live_server.url, seeded["token"], calls)
        line = next(
            item
            for item in plain["structured"]["budget"]["lines"]
            if item["category"] == "expenses.groceries"
        )
        assert Decimal(line["budget"]) == Decimal(BUDGET_LINE_TARGET)
        (private,) = _call_all(live_server.url, seeded["token"], _private(calls, ["amount"]))
        assert not private["error"], private["text"]
        for item in private["structured"]["budget"]["lines"]:
            assert not {"budget", "scheduled_remaining", "overage"} & set(item), item
            assert "actual" in item, item
        assert line["overage"] not in "\n".join(private["text"])
        assert "amount" in private["structured"]["withheld"]


@pytest.fixture(params=[1, 3, 5, 7, 15, 28])
def month_day(request: Any, pinned_clock: PinnedClock, admin_client: TestClient) -> None:
    """The ledger day moved back to the latest ``request.param`` of a month
    (#1040): the seed's rows, days old, fall in the last complete month at a
    month's start. The broker's true-up reads the fetch's real date, so its
    staleness allowance covers the move."""
    while today().day != request.param:
        pinned_clock.advance(-timedelta(days=1))
    assert admin_client.put("/config", json={"feed_stale_days": 90}).status_code == 200


class TestSplitBackingCanary:
    def test_an_attach_a_detach_and_a_held_true_up_leave_nothing_behind(
        self,
        month_day: None,
        seeded: dict[str, Any],
        split_backing_seed: dict[str, str],
        live_server: LiveServer,
    ) -> None:
        """The canary's read walk over a ledger that also holds an automatic
        attach, a detach and a true-up holding an open card's line back, with
        the split backing surfaces named (#627 release review M1)."""
        calls = [
            *_read_calls(seeded),
            ("get_transaction", {"transaction_id": split_backing_seed["kept"]}),
            ("list_suggestions", {"kind": "split_backing"}),
            ("needs_attention", {"kind": "confirmed_automatically"}),
            ("needs_attention", {"kind": "possible_transfers"}),
        ]
        plain = _call_all(live_server.url, seeded["token"], calls)
        # Without withhold the values are there (the scan below means something).
        assert any(_amount_at(_dump(a), BACKING_KEPT) >= 0 for a in plain)
        assert any(_amount_at(_dump(a), BACKING_CARD) >= 0 for a in plain)
        assert any(BACKING_PAYEES[0] in _dump(a) for a in plain)
        answers = _call_all(live_server.url, seeded["token"], _private(calls))
        failed = [(a["tool"], a["text"]) for a in answers if a["error"]]
        assert not failed, failed
        _assert_clean(answers)
        leaks = []
        for answer in answers:
            dumped = _dump(answer)
            leaks += [(answer["tool"], s) for s in BACKING_PAYEES + BACKING_TEXTS if s in dumped]
            leaks += [
                (answer["tool"], amount)
                for amount in BACKING_AMOUNTS
                if _amount_at(dumped, amount) >= 0
            ]
        assert not leaks, leaks

    def test_split_backing_surfaces_withhold_payees_texts_and_amounts(
        self, admin_client: TestClient, live_server: LiveServer, migrated_engine: Any
    ) -> None:
        import purser.db
        from purser import split_backing

        c = admin_client
        for path, name, kind in (
            ("assets.checking", "Checking", "checking"),
            ("assets.plan", "Plan", "brokerage"),
        ):
            assert c.post(
                "/accounts", json={"name": name, "type": kind, "path": path}
            ).status_code in (200, 201)
        for path, name, kind in (
            ("expenses.groceries", "Groceries", "category_expense"),
            ("income.salary", "Salary", "category_income"),
        ):
            assert c.post(
                "/categories", json={"name": name, "type": kind, "path": path}
            ).status_code in (200, 201)
        day = today() - timedelta(days=5)
        pays = [
            _sb_row(migrated_engine, "assets.checking", "2900.00", day, SB_PAYEE, "PAY ONE"),
            _sb_row(
                migrated_engine,
                "assets.checking",
                "2700.00",
                day + timedelta(days=2),
                SB_PAYEE,
                "PAY TWO",
            ),
        ]
        # The first line's one exact row is attached automatically; the
        # second line has two exact rows, so two cards ask.
        _sb_row(migrated_engine, "assets.plan", "611.17", day, "Plan Feed", SB_TEXTS[0])
        for text in SB_TEXTS[1:]:
            _sb_row(
                migrated_engine, "assets.plan", "433.21", day + timedelta(days=2), "Plan Feed", text
            )
        heads = []
        for pay, gross, line in zip(
            pays, ("3511.17", "3133.21"), ("-611.17", "-433.21"), strict=True
        ):
            r = c.put(
                f"/transactions/{pay}/split",
                json={
                    "lines": [
                        {"category": "income.salary", "amount": gross},
                        {"category": "[assets.plan]", "amount": line},
                    ]
                },
            )
            assert r.status_code == 200, r.text
            heads.append(r.json()["transaction_id"])
        with purser.db.get_sessionmaker()() as session:
            assert split_backing.settle_arrivals(session) == 1
            split_backing.sync_cards(session)
            session.commit()
        token = c.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]}).json()[
            "token"
        ]
        calls = [
            ("get_transaction", {"transaction_id": heads[0]}),
            ("list_suggestions", {"kind": "split_backing"}),
            ("whats_new", {}),
            ("needs_attention", {"kind": "confirmed_automatically"}),
            ("needs_attention", {"kind": "possible_transfers"}),
        ]
        plain = _call_all(live_server.url, token, calls)
        private = _call_all(live_server.url, token, _private(calls))
        # Without withhold the values are there (the scan below means something).
        assert any(_amount_at(_dump(a), "611.17") >= 0 for a in plain)
        assert any("Pellucid Payroll" in _dump(a) for a in plain)
        assert (
            next(a for a in plain if a["tool"] == "whats_new")["structured"]["splits_backed"][
                "count"
            ]
            == 1
        )
        leaks = []
        for answer in private:
            assert not answer["error"], answer["text"]
            dumped = _dump(answer)
            for secret in [SB_PAYEE, *SB_TEXTS]:
                if secret in dumped:
                    leaks.append((answer["tool"], secret))
            for amount in SB_AMOUNTS:
                if _amount_at(dumped, amount) >= 0:
                    leaks.append((answer["tool"], amount))
        assert not leaks, leaks


# A link's rule scoped to a payee's stem (#1191, decision 236; #1228,
# decision 241): the stem is no payee's name, so the scrubber must know it as
# payee text, or ``withhold=payee`` hands it out in the drafted rule.
STEMS = {
    "ALEX EXAMPLE IAT": ("ALEX EXAMPLE IAT **********0817", "ALEX EXAMPLE IAT **********3000"),
    "BLAIR SAMPLE IAT": ("BLAIR SAMPLE IAT XXXX1009", "BLAIR SAMPLE IAT XXXX2010"),
}


@pytest.fixture
def stem_links(
    seeded: dict[str, Any], admin_client: TestClient, migrated_engine: Any
) -> dict[str, list[str]]:
    """Per stem, a pair linked under one spelling and an unlinked pair under
    the other, on a pair of accounts of their own (the seed's card payment
    schedule covers Checking and Card, decision 234)."""
    from tests.test_transfer_link_suggestions import _bank_row

    r = admin_client.post(
        "/accounts", json={"name": "Reserve", "type": "savings", "path": "assets.reserve"}
    )
    assert r.status_code in {200, 201}, r.text
    pairs: dict[str, list[str]] = {}
    for n, (stem, spellings) in enumerate(STEMS.items()):
        for i, payee in enumerate(spellings):
            on = today() - timedelta(days=40 - 20 * i)
            amount = f"{150 + 10 * n + i}.00"
            out_id = _bank_row(migrated_engine, "assets.checking", f"-{amount}", on, payee)
            in_id = _bank_row(migrated_engine, "assets.reserve", amount, on, None)
            pairs[stem] = [out_id, in_id]
            if i == 0:
                r = admin_client.post(
                    "/matching/confirm-transfer",
                    json={"outgoing_id": out_id, "incoming_id": in_id},
                )
                assert r.status_code == 200, r.text
    return pairs


def _no_stem(text: str) -> None:
    lowered = text.lower()
    for stem in STEMS:
        assert stem.lower() not in lowered, (stem, text)


def test_a_drafted_stem_is_withheld_with_the_payee(
    seeded: dict[str, Any],
    stem_links: dict[str, list[str]],
    admin_client: TestClient,
    live_server: LiveServer,
) -> None:
    token = {"Authorization": f"Bearer {seeded['token']}"}
    for ids in stem_links.values():
        resp = admin_client.post(
            "/matching/link-preview",
            params={"withhold": "payee"},
            json={"transaction_ids": ids},
            headers=token,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["rule"]["fields"]["match_mode"] == "prefix"
        _no_stem(resp.text)
    answers = _call_all(
        live_server.url,
        seeded["token"],
        _private(
            [("preview_link_rule", {"transaction_ids": ids}) for ids in stem_links.values()],
            ["payee"],
        ),
    )
    assert not [a for a in answers if a["error"]], answers
    for answer in answers:
        _no_stem(_dump(answer))

    # Not asked to withhold: the stem is there to read.
    plain = admin_client.post(
        "/matching/link-preview",
        json={"transaction_ids": stem_links["ALEX EXAMPLE IAT"]},
        headers=token,
    )
    assert "alex example iat" in plain.text.lower()
