"""The needs-attention read (issue #719, DESIGN §10, decision 148).

``needs_attention`` returns the Dashboard card's picture: the same groups,
titles, counts and item order as the reads the card makes, with a link and
the allowed actions on every item. These tests build one synthetic world
holding every kind of item, compare the tool with the card's reads, execute
every action the tool emits as written, and check disclosure, links and the
response budget. Synthetic data only; dates come from the pinned clock.
"""

import asyncio
import json
import re
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import jsonschema
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

import purser.db
from purser import attention, crypto
from tests.conftest import PinnedClock, today
from tests.test_matching import _imported
from tests.test_mcp import LiveServer

ROOT = Path(__file__).resolve().parent.parent
CARD_TSX = ROOT / "frontend/src/components/NeedsAttention.tsx"
SUGGESTION_TSX = ROOT / "frontend/src/components/SuggestionCard.tsx"
REGISTER_TSX = ROOT / "frontend/src/pages/AccountRegister.tsx"

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
CARD = "liabilities.card"
BROKER = "assets.broker"

# Payees and texts the world uses: the disclosure test withholds them.
LATE_PAYEE = "Example Water Co"
ONE_OFF_PAYEE = "Example Tutor"
BILL_PAYEE = "City Utilities"
SPLIT_PAYEE = "Example Market"
FEED_PAYEE = "Example Feed Payee"
PRICE_PAYEE = "Example Music Service"
PAIR_OUT = "EXAMPLE BANK WEB DEBIT"
PAIR_IN = "THANK YOU FOR YOUR REMITTANCE"


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


def _ok(resp: Any, status: int = 200) -> Any:
    assert resp.status_code == status, resp.text
    return resp.json()


def _feed_row(
    account: str,
    amount: str,
    payee: str,
    days_ago: int,
    category: str = "expenses.uncategorized",
) -> str:
    """A bank-sync row (origin import WITH a source fetch, decision 45); with
    no category it needs review."""
    from purser import ledger
    from purser.core import ledger as core
    from purser.models import Connection, RawFetch

    with purser.db.get_sessionmaker()() as session:
        conn = Connection(provider="simplefin")
        session.add(conn)
        session.flush()
        fetch = RawFetch(
            connection_id=conn.id,
            content_hash=uuid.uuid4().hex,
            payload_enc=crypto.encrypt("{}"),
        )
        session.add(fetch)
        session.flush()
        tx = ledger.create_flat_transaction(
            session,
            account_ref=account,
            category_ref=category,
            amount=Decimal(amount),
            date=today() - timedelta(days=days_ago),
            payee_name=payee,
            description="SYNTHETIC FEED ROW",
            requested_status=core.Status.POSTED,
            origin=core.Origin.IMPORT,
            token=None,
            source_fetch_id=fetch.id,
            content_hash=uuid.uuid4().hex,
        )
        session.commit()
        return str(tx.id)


def build_world(c: TestClient, engine: Engine, clock: PinnedClock) -> dict[str, Any]:
    """Every kind of attention item, once: two late bills (a schedule
    occurrence and a one-off expected row), a match card, a transfer_pair
    card, a transfer_link card, a split card, an agent-proposed schedule, a
    trade_rule card, rows to review for both reasons, and tokens."""
    from purser import splits, transfers

    ids: dict[str, Any] = {}
    for name, type_, path in (
        ("Everyday", "checking", CHECKING),
        ("Reserve", "savings", SAVINGS),
        ("Rewards", "credit_card", CARD),
        ("Broker", "brokerage", BROKER),
    ):
        ids[path] = _ok(c.post("/accounts", json={"name": name, "type": type_, "path": path}), 201)[
            "id"
        ]
    for name, type_, path in (
        ("Uncategorized", "category_expense", "expenses.uncategorized"),
        ("Utilities", "category_expense", "expenses.utilities"),
        ("Groceries", "category_expense", "expenses.groceries"),
        ("Dining", "category_expense", "expenses.dining"),
        ("Tutoring", "category_expense", "expenses.tutoring"),
    ):
        _ok(c.post("/categories", json={"name": name, "type": type_, "path": path}), 201)

    # Late bills: a schedule made twelve days ago whose first occurrence was
    # ten days ago (materialization starts at the day a schedule is made,
    # so the clock goes back to make it), and a one-off expected row five
    # days ago; no bank row pays either.
    real_now = clock.instant
    clock.set(real_now - timedelta(days=12))
    _ok(
        c.post(
            "/schedules",
            json={
                "account": CHECKING,
                "rrule": "FREQ=MONTHLY",
                "dtstart": (real_now - timedelta(days=10)).date().isoformat(),
                "amount": "-42.00",
                "payee": LATE_PAYEE,
                "category": "expenses.utilities",
            },
        ),
        201,
    )
    clock.set(real_now)
    _ok(
        c.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": "expenses.tutoring",
                "amount": "-60.00",
                "date": (today() - timedelta(days=5)).isoformat(),
                "payee": ONE_OFF_PAYEE,
                "status": "expected",
            },
        ),
        201,
    )

    # A match card: a bill and a bank row the matcher proposes (close payee
    # and date, a far-off amount: test_matching's mid-score recipe).
    _ok(
        c.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": "expenses.utilities",
                "amount": "-180.00",
                "date": (today() - timedelta(days=6)).isoformat(),
                "payee": BILL_PAYEE,
                "status": "expected",
            },
        ),
        201,
    )
    _imported(
        c, engine, CHECKING, "-95.00", today() - timedelta(days=3), payee="City Utilities Pmt"
    )
    # A price_change card: a weekly fixed schedule whose last two charges
    # agree on a new price (test_price_changes' recipe).
    weekly = _ok(
        c.post(
            "/schedules",
            json={
                "account": CHECKING,
                "rrule": "FREQ=WEEKLY",
                "dtstart": today().isoformat(),
                "amount": "-9.99",
                "payee": PRICE_PAYEE,
                "category": "expenses.dining",
            },
        ),
        201,
    )
    instances = _ok(c.get(f"/schedules/{weekly['id']}"))["instances"]
    for instance, amount in zip(instances, ("-9.99", "-11.99", "-11.99"), strict=False):
        _imported(c, engine, CHECKING, amount, date.fromisoformat(instance["date"]), PRICE_PAYEE)
    stats = _ok(c.post("/matching/run"))
    assert stats["proposed"] == 1, stats
    assert _ok(c.get("/suggestions/counts"))["price_change"] == 1

    # Two transfer candidates: one stays a transfer_pair card, the other is
    # confirmed by hand, which proposes a transfer_link card.
    pair_out = _imported(
        c, engine, CHECKING, "-250.00", today() - timedelta(days=2), payee=PAIR_OUT
    )
    pair_in = _imported(c, engine, SAVINGS, "250.00", today() - timedelta(days=1), payee=PAIR_IN)
    link_out = _imported(
        c, engine, CHECKING, "-310.00", today() - timedelta(days=4), payee="EXAMPLE ONLINE DEBIT"
    )
    link_in = _imported(
        c, engine, CARD, "310.00", today() - timedelta(days=4), payee="EXAMPLE CREDIT RECEIVED"
    )
    with purser.db.get_sessionmaker()() as session:
        transfers.auto_link_pass(session)
        transfers.sync_candidate_suggestions(session)
        session.commit()
    _ok(
        c.post("/matching/confirm-transfer", json={"outgoing_id": link_out, "incoming_id": link_in})
    )
    ids["pair"] = (pair_out, pair_in)

    # A split card: a person split this payee's last row; a new bank row
    # from the payee arrives.
    template = _ok(
        c.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": "expenses.groceries",
                "amount": "-100.00",
                "date": (today() - timedelta(days=20)).isoformat(),
                "payee": SPLIT_PAYEE,
                "status": "posted",
            },
        ),
        201,
    )
    _ok(
        c.put(
            f"/transactions/{template['id']}/split",
            json={
                "lines": [
                    {"category": "expenses.groceries", "amount": "-60.00"},
                    {"category": "expenses.dining", "amount": "-40.00"},
                ]
            },
        )
    )
    ids["split_row"] = _feed_row(
        CHECKING, "-120.00", SPLIT_PAYEE, days_ago=1, category="expenses.groceries"
    )
    with purser.db.get_sessionmaker()() as session:
        created = splits.sync_split_suggestions(session)
        session.commit()
    assert created["split_cards_created"] == 1, created

    # An agent-proposed schedule.
    _ok(
        c.post(
            "/schedules",
            json={
                "account": CHECKING,
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
                "amount": "-15.99",
                "payee": "Example Streaming",
                "category": "expenses.dining",
                "propose": True,
            },
        ),
        201,
    )

    # A trade_rule card: a row on a feed-holdings brokerage account marked
    # as a securities trade.
    trade = _ok(
        c.post(
            "/transactions",
            json={
                "account": BROKER,
                "category": "expenses.uncategorized",
                "amount": "-250.00",
                "date": today().isoformat(),
                "payee": "YOU BOUGHT",
                "description": "YOU BOUGHT 10 SHARES OF EXAMPLE FUND",
                "status": "posted",
            },
        ),
        201,
    )
    _ok(c.patch(f"/transactions/{trade['id']}", json={"securities_trade": True}))

    # Rows to review: a bank-sync row with no category on the card, and a
    # reconciliation adjustment on savings.
    ids["feed_row"] = _feed_row(CARD, "-33.00", FEED_PAYEE, days_ago=2)
    adjustment = _ok(
        c.post(
            f"/accounts/{ids[SAVINGS]}/reconcile",
            json={
                "as_of": (today() - timedelta(days=1)).isoformat(),
                "statement_balance": "325.00",
            },
        )
    )
    ids["adjustment"] = str(adjustment["adjustment_tx_id"])

    for name, scopes in (("reader", ["read"]), ("agent", ["read", "write"])):
        ids[name] = _ok(c.post("/tokens", json={"name": name, "scopes": scopes}), 201)["token"]
    return ids


@pytest.fixture
def world(
    admin_client: TestClient, migrated_engine: Engine, pinned_clock: PinnedClock
) -> dict[str, Any]:
    return build_world(admin_client, migrated_engine, pinned_clock)


# --------------------------------------------------------------------------
# MCP plumbing
# --------------------------------------------------------------------------


def _session_calls(url: str, token: str, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    """One MCP session: each call's raw CallToolResult."""

    async def run() -> list[Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return [await session.call_tool(tool, args) for tool, args in calls]

    return asyncio.run(run())


def _input_schemas(url: str, token: str) -> dict[str, dict[str, Any]]:
    async def run() -> dict[str, dict[str, Any]]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = await session.list_tools()
            return {t.name: t.input_schema for t in tools.tools}

    return asyncio.run(run())


def _attention(url: str, token: str, **args: Any) -> tuple[str, dict[str, Any]]:
    (result,) = _session_calls(url, token, [("needs_attention", args)])
    assert not result.is_error, result.content[0].text
    return result.content[0].text, result.structured_content


def _all_groups(url: str, token: str, **args: Any) -> list[dict[str, Any]]:
    """Every group with all its items (up to 10): one call per group, so
    the response budget never stands between a test and an item."""
    _, out = _attention(url, token, **args)
    groups = []
    for group in out["groups"]:
        _, one = _attention(url, token, kind=group["key"], limit=10, **args)
        (full,) = one["groups"]
        groups.append(full)
    return groups


def _dashboard_titles() -> dict[str, str]:
    """The card's own group titles, read from its source."""
    source = CARD_TSX.read_text()
    titles = dict(re.findall(r'kind: "(\w+)",\s*title: "([^"]+)"', source))
    assert titles, "NeedsAttention.tsx groups not found"
    return titles


# --------------------------------------------------------------------------
# The picture equals the card's
# --------------------------------------------------------------------------


class TestThePicture:
    def test_groups_counts_and_order_equal_the_cards_reads(
        self, world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
    ) -> None:
        """What the card reads (NeedsAttention.tsx), compared group by group:
        late bills from /matching/unmatched past their date with no proposed
        match, the suggestion groups from /suggestions/counts and one page
        per kind oldest first, confirmed-automatically, and the review
        summary."""
        c = admin_client
        titles = _dashboard_titles()
        assert dict(attention.SUGGESTION_GROUPS) == titles  # same kinds, order and words
        assert list(titles) == [k for k, _ in attention.SUGGESTION_GROUPS]
        card_source = CARD_TSX.read_text()
        for title in (
            attention.LATE_BILLS_TITLE,
            attention.AUTO_CONFIRMED_TITLE,
            attention.REVIEW_TITLE,
        ):
            assert title in card_source

        expected: list[tuple[str, str, int, list[str]]] = []
        late = [
            b
            for b in _ok(c.get("/matching/unmatched", params={"direction": "expected"}))
            if b["aging_days"] > 0 and not b["has_proposed_match"]
        ]
        if late:
            expected.append(
                (
                    "late_bills",
                    attention.LATE_BILLS_TITLE,
                    len(late),
                    [b["transaction_id"] for b in late],
                )
            )
        counts = _ok(c.get("/suggestions/counts"))
        for kind, title in titles.items():
            if counts[kind]:
                page = _ok(
                    c.get("/suggestions", params={"kind": kind, "limit": 10, "sort": "oldest"})
                )
                expected.append((kind, title, counts[kind], [s["id"] for s in page]))
        confirmed = _ok(c.get("/matching/auto-confirmed"))
        if confirmed:
            expected.append(
                (
                    "auto_confirmed",
                    attention.AUTO_CONFIRMED_TITLE,
                    len(confirmed),
                    [r["match_id"] for r in confirmed],
                )
            )
        summary = _ok(c.get("/transactions/review-summary"))
        batch = _ok(c.get("/transactions/review-batch", params={"limit": 10}))
        expected.append(
            ("review", attention.REVIEW_TITLE, summary["total"], [r["id"] for r in batch["rows"]])
        )

        groups = _all_groups(live_server.url, world["reader"])
        got = [(g["key"], g["title"], g["count"], [i["id"] for i in g["items"]]) for g in groups]
        assert got == expected
        # Every kind of item is in the world, so every group is compared.
        assert [g[0] for g in got] == [
            "late_bills",
            *[k for k, _ in attention.SUGGESTION_GROUPS],
            "review",
        ]
        assert len(late) == 2  # the schedule occurrence and the one-off row

        review = groups[-1]
        assert review["by_reason"] == {
            "uncategorized": summary["uncategorized"],
            "reconciliation_adjustments": summary["reconciliation_adjustments"],
        }
        assert review["agent_pending"] == summary["agent_pending"]
        assert [(a["id"], a["count"]) for a in review["accounts"]] == [
            (str(a["account_id"]), a["total"]) for a in summary["accounts"]
        ]
        _, whole = _attention(live_server.url, world["reader"])
        assert whole["total"] == len(late) + counts["total"] + summary["total"]

    def test_one_account_is_the_cards_account_filter(
        self, world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
    ) -> None:
        card_id = world[CARD]
        counts = _ok(admin_client.get("/suggestions/counts", params={"account": card_id}))
        summary = _ok(admin_client.get("/transactions/review-summary"))
        (on_card,) = [a for a in summary["accounts"] if a["account_id"] == card_id]
        _, out = _attention(live_server.url, world["reader"], account=CARD, limit=10)
        by_key = {g["key"]: g for g in out["groups"]}
        assert "late_bills" not in by_key  # both late bills are on checking
        for kind, count in counts.items():
            if kind != "total" and count:
                assert by_key[kind]["count"] == count
        assert by_key["review"]["count"] == on_card["total"]
        assert [i["id"] for i in by_key["review"]["items"]] == [world["feed_row"]]
        assert out["total"] == counts["total"] + on_card["total"]

    def test_an_unknown_kind_is_listed_with_its_headline_and_no_actions(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A kind added later that this module has no entry for:
        listed after the known groups, titled from its name, with headline
        and url and no actions; nothing raises."""
        monkeypatch.setattr(
            attention,
            "SUGGESTION_GROUPS",
            tuple(g for g in attention.SUGGESTION_GROUPS if g[0] != "schedule"),
        )
        monkeypatch.setattr(
            attention,
            "SUGGESTION_ACTIONS",
            {k: v for k, v in attention.SUGGESTION_ACTIONS.items() if k != "schedule"},
        )
        with purser.db.get_sessionmaker()() as session:
            out = attention.picture(session)
        keys = [g["key"] for g in out["groups"]]
        assert keys.index("schedule") == keys.index("trade_rule") + 1
        (group,) = [g for g in out["groups"] if g["key"] == "schedule"]
        assert group["title"] == "Schedule"
        (item,) = group["items"]
        assert item["headline"] and item["actions"] == []
        assert item["url"].endswith(f"/?attention=schedule&card={item['id']}")
        assert attention.actions_for("a_kind_added_later", {"id": item["id"]}) == []

    def test_kind_must_name_a_group(self, world: dict[str, Any], live_server: LiveServer) -> None:
        (result,) = _session_calls(
            live_server.url, world["reader"], [("needs_attention", {"kind": "bogus"})]
        )
        assert result.is_error
        assert "kind must be one of late_bills" in result.content[0].text

    def test_all_clear(self, admin_client: TestClient, live_server: LiveServer) -> None:
        token = _ok(admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}), 201)[
            "token"
        ]
        text, out = _attention(live_server.url, token)
        assert text == "All clear: nothing needs a decision."
        assert out == {"total": 0, "agent_pending": 0, "groups": [], "truncated": False}


# --------------------------------------------------------------------------
# Actions: every one executes as written
# --------------------------------------------------------------------------


def _fill(action: dict[str, Any], engine: Engine, client: TestClient) -> dict[str, Any]:
    """The action's arguments with a value for each name in needs."""
    arguments = dict(action["arguments"])
    for name in action.get("needs", []):
        if name == "category":
            arguments["category"] = "expenses.groceries"
        elif name == "posted_id":
            # A bank row that paid the bill.
            arguments["posted_id"] = _imported(
                client,
                engine,
                CHECKING,
                "-41.00",
                today() - timedelta(days=1),
                payee="EXAMPLE PAID",
            )
        else:
            raise AssertionError(f"no test value for {name}")
    return arguments


@pytest.mark.parametrize("index", range(max(len(v) for v in attention.SUGGESTION_ACTIONS.values())))
def test_every_action_executes_as_written(
    index: int,
    world: dict[str, Any],
    admin_client: TestClient,
    migrated_engine: Engine,
    live_server: LiveServer,
) -> None:
    """Round ``index`` executes the index-th action of every item (a fresh
    world per round, since one decision closes an item): each names a
    registered tool, its arguments validate against that tool's input
    schema, and the call succeeds. Over the rounds every action the tool
    emits on this world runs."""
    schemas = _input_schemas(live_server.url, world["agent"])
    groups = _all_groups(live_server.url, world["agent"])
    calls: list[tuple[str, dict[str, Any]]] = []
    for group in groups:
        for item in group["items"]:
            assert item["actions"] == attention.actions_for(group["key"], item | _ids(item))
            if index >= len(item["actions"]):
                continue
            action = item["actions"][index]
            assert action["tool"] in schemas, action
            arguments = _fill(action, migrated_engine, admin_client)
            jsonschema.validate(arguments, schemas[action["tool"]])
            calls.append((action["tool"], arguments))
    assert calls
    results = _session_calls(live_server.url, world["agent"], calls)
    failed = [
        (call, r.content[0].text) for call, r in zip(calls, results, strict=True) if r.is_error
    ]
    assert not failed, failed
    # What was decided leaves the picture.
    after = {i["id"] for g in _all_groups(live_server.url, world["agent"]) for i in g["items"]}
    decided = {
        args.get("suggestion_id") or args.get("transaction_id") or args.get("expected_id")
        for _, args in calls
    }
    assert not (decided & after), decided & after


def _ids(item: dict[str, Any]) -> dict[str, Any]:
    """What actions_for reads besides the item's own keys: a late bill's
    schedule (only a schedule occurrence can be skipped)."""
    if "aging_days" not in item:
        return {}
    with purser.db.get_sessionmaker()() as session:
        from purser.models import Transaction

        tx = session.get(Transaction, uuid.UUID(item["id"]))
        assert tx is not None
        return {"schedule_id": tx.schedule_id}


def test_actions_per_group(world: dict[str, Any], live_server: LiveServer) -> None:
    """Which decisions each kind of item offers, by label."""
    groups = {g["key"]: g for g in _all_groups(live_server.url, world["reader"])}
    labels = {
        key: [[a["label"] for a in i["actions"]] for i in g["items"]] for key, g in groups.items()
    }
    assert sorted(labels["late_bills"], key=len) == [["Mark paid"], ["Mark paid", "Skip"]]
    assert labels["match"] == [["Confirm", "Not this one"]]
    assert labels["price_change"] == [["Update the schedule", "Dismiss"]]
    assert labels["transfer_pair"] == [["Link as transfer", "Snooze 30d", "Not a transfer"]]
    assert labels["split"] == [
        ["Split like this", "Snooze 30d", "Reject this one", "Never for this payee"]
    ]
    assert labels["schedule"] == [
        ["Create scheduled transaction", "Snooze 30d", "Reject this one", "Never for this payee"]
    ]
    assert labels["transfer_link"] == [
        ["Create draft rule", "Snooze 30d", "Reject this one", "Never for this pair"]
    ]
    assert labels["trade_rule"] == [
        ["Create draft rule", "Snooze 30d", "Reject this one", "Never for this account"]
    ]
    by_id = {i["id"]: [a["label"] for a in i["actions"]] for i in groups["review"]["items"]}
    assert by_id == {
        world["feed_row"]: ["Set category"],
        world["adjustment"]: ["Accept", "Set category"],
    }
    for action in (a for i in groups["review"]["items"] for a in i["actions"]):
        if action["label"] == "Set category":
            assert action["needs"] == ["category"]


# --------------------------------------------------------------------------
# Labels, links and disclosure
# --------------------------------------------------------------------------


def test_labels_are_the_admin_uis_words() -> None:
    """Every label but Set category (the register edits a category inline,
    with no button) is a button's text in the admin UI."""
    sources = SUGGESTION_TSX.read_text() + REGISTER_TSX.read_text()
    for label in attention.LABELS - {attention.SET_CATEGORY}:
        # A button's text, or the reject buttons' neverLabel prop.
        pattern = rf'>\s*{re.escape(label)}(…)?\s*<|neverLabel="{re.escape(label)}"'
        assert re.search(pattern, sources), label


def test_withhold_never_reaches_a_label_an_action_or_a_url(
    world: dict[str, Any], live_server: LiveServer
) -> None:
    """Labels come from a fixed set and carry no withheld text; the calls
    and links are unchanged by withhold, even with a payee named exactly
    like a label and an argument."""
    _feed_row(CHECKING, "-5.00", "Accept", days_ago=0)
    secrets = [
        LATE_PAYEE,
        ONE_OFF_PAYEE,
        BILL_PAYEE,
        SPLIT_PAYEE,
        FEED_PAYEE,
        "SYNTHETIC FEED ROW",
        "42.00",
        "60.00",
        "33.00",
    ]
    plain = _all_groups(live_server.url, world["reader"])
    hidden = _all_groups(
        live_server.url, world["reader"], withhold=["payee", "description", "amount"]
    )

    def calls(groups: list[dict[str, Any]]) -> list[Any]:
        return [(g["key"], g["title"], g.get("more"), g["url"]) for g in groups] + [
            (i["id"], i["url"], i["actions"]) for g in groups for i in g["items"]
        ]

    assert calls(hidden) == calls(plain)
    for group in hidden:
        for item in group["items"]:
            for action in item["actions"]:
                assert action["label"] in attention.LABELS
            dumped = json.dumps([item["url"], item["actions"]])
            assert not [s for s in secrets if s in dumped]
            assert "payee" not in item or item["payee"].startswith("py_")
            assert "description" not in item and "amount" not in item
    accepted = [
        a for g in hidden for i in g["items"] for a in i["actions"] if a["label"] == "Accept"
    ]
    assert accepted and all(a["tool"] == "accept_reconciliation_adjustment" for a in accepted)
    decisions = {
        a["arguments"]["decision"]
        for g in hidden
        for i in g["items"]
        for a in i["actions"]
        if a["tool"] == "decide_suggestion"
    }
    assert decisions == {"accept", "reject", "snooze"}
    _, out = _attention(
        live_server.url, world["reader"], withhold=["payee", "description", "amount"]
    )
    assert out["withheld"] == ["amount", "description", "payee"]


def test_links_carry_ids_only_and_name_the_item(
    world: dict[str, Any], live_server: LiveServer
) -> None:
    """Every url is absolute from PURSER_PUBLIC_URL and has one of the link
    shapes the admin UI resolves (frontend tests cover each shape). Every
    link lands on ``/``: a browser loading ``/accounts/<id>`` directly gets
    the REST route of that path, so a review link asks the Dashboard to
    forward to the register."""
    from purser.config import get_settings

    base = get_settings().public_url.rstrip("/")
    for group in _all_groups(live_server.url, world["reader"]):
        assert group["url"] == f"{base}/?attention={group['key']}"
        for item in group["items"]:
            url = urlsplit(item["url"])
            assert item["url"].startswith(base + "/")
            query = parse_qs(url.query)
            values = [v for vs in query.values() for v in vs]
            assert url.path == "/"
            if group["key"] == "review":
                assert query == {
                    "attention": ["review"],
                    "account": [_account_of(item)],
                    "transaction": [item["id"]],
                }
            else:
                assert query == {"attention": [group["key"]], "card": [item["id"]]}
            for value in values:  # ids and fixed words only
                assert value == group["key"] or uuid.UUID(value)
        for account in group.get("accounts", []):
            assert account["url"] == f"{base}/?attention=review&account={account['id']}"


def _account_of(item: dict[str, Any]) -> str:
    from purser.models import Account, Posting

    with purser.db.get_sessionmaker()() as session:
        rows = session.execute(
            Posting.__table__.select().where(Posting.transaction_id == uuid.UUID(item["id"]))
        ).all()
        real = [r for r in rows if not session.get(Account, r.account_id).is_virtual]
        return str(real[0].account_id)


# --------------------------------------------------------------------------
# The response budget
# --------------------------------------------------------------------------


def test_budget_holds_with_many_open_items_and_counts_stay_exact(
    world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
) -> None:
    from purser.mcp.tools_attention import BUDGET_CHARS, size

    for n in range(30):
        _ok(
            admin_client.post(
                "/schedules",
                json={
                    "account": CHECKING,
                    "rrule": f"FREQ=MONTHLY;BYMONTHDAY={n % 28 + 1}",
                    "amount": f"-{n + 10}.00",
                    "payee": f"Example Proposal Payee {n:02d}",
                    "category": "expenses.dining",
                    "propose": True,
                },
            ),
            201,
        )
    for n in range(30):
        _feed_row(SAVINGS, f"-{n + 1}.25", f"Example Review Payee {n:02d}", days_ago=n % 20)
    counts = _ok(admin_client.get("/suggestions/counts"))
    summary = _ok(admin_client.get("/transactions/review-summary"))
    text, out = _attention(live_server.url, world["reader"], limit=10)
    assert size(out) <= BUDGET_CHARS
    assert out["truncated"] is True
    by_key = {g["key"]: g for g in out["groups"]}
    assert by_key["schedule"]["count"] == counts["schedule"] == 31
    assert by_key["review"]["count"] == summary["total"] == 32
    assert out["total"] == 2 + counts["total"] + summary["total"]
    assert f"Suggested scheduled transactions {counts['schedule']}" in text
    # Each group lists its first items, and more pages on from them.
    page = _ok(admin_client.get("/suggestions", params={"kind": "schedule", "sort": "oldest"}))
    listed = [i["id"] for i in by_key["schedule"]["items"]]
    assert listed == [s["id"] for s in page][: len(listed)]
    assert by_key["schedule"]["more"]["arguments"]["offset"] == len(listed)
    # Fair shares: a group with more to show never lists two fewer items
    # than another.
    open_lengths = [len(g["items"]) for g in out["groups"] if len(g["items"]) < min(g["count"], 10)]
    lengths = [len(g["items"]) for g in out["groups"]]
    assert not open_lengths or max(lengths) - min(open_lengths) <= 1
    (more,) = _session_calls(
        live_server.url,
        world["reader"],
        [("list_suggestions", by_key["schedule"]["more"]["arguments"])],
    )
    assert [i["id"] for i in more.structured_content["items"]] == [
        s["id"] for s in page[len(listed) : len(listed) + 10]
    ]


def test_fit_groups_takes_rounds() -> None:
    from purser.mcp.tools_attention import fit_groups, size

    groups = [
        {
            "key": k,
            "title": k,
            "count": 9,
            "url": "u",
            "items": [{"id": f"{k}{i}" * 20} for i in range(9)],
        }
        for k in ("a", "b", "c")
    ]
    out = fit_groups(groups, {"total": 27}, budget=900)
    lengths = [len(g["items"]) for g in out["groups"]]
    assert max(lengths) - min(lengths) <= 1 and sum(lengths) < 27
    assert size(out) <= 900 and out["truncated"] is True
    for group, original in zip(out["groups"], groups, strict=True):
        assert group["items"] == original["items"][: len(group["items"])]
    whole = fit_groups(groups, {"total": 27}, budget=100_000)
    assert whole["truncated"] is False


def test_a_skip_path_is_never_value_scrubbed() -> None:
    """Emits.skip names nested paths too (#719): a payee named exactly like a
    label or an argument is replaced everywhere but under the skipped path."""
    from purser import privacy

    dictionary = privacy.Dictionary(payees={"Skip": "py_aaaaaaaaaa", "match": "py_bbbbbbbbbb"})
    emits = privacy.Emits(payee=True, skip=("groups[].items[].actions", "groups[].key"))
    scrubber = privacy.Scrubber(withheld={"payee"}, emits=emits, dictionary=dictionary)
    value = {
        "groups": [
            {
                "key": "match",
                "items": [
                    {
                        "payee": "Skip",
                        "actions": [{"label": "Skip", "tool": "match", "arguments": {"x": "Skip"}}],
                    }
                ],
            }
        ],
        "note": "match",
    }
    out = scrubber.structure(value)
    item = out["groups"][0]["items"][0]
    assert item["payee"] == "py_aaaaaaaaaa" and out["note"] == "py_bbbbbbbbbb"
    assert item["actions"] == value["groups"][0]["items"][0]["actions"]
    assert out["groups"][0]["key"] == "match"
    # A top-level key still skips as before (describe's guidance).
    top = privacy.Scrubber(
        withheld={"payee"}, emits=privacy.Emits(payee=True, skip=("note",)), dictionary=dictionary
    )
    assert top.structure({"note": "match", "other": "match"}) == {
        "note": "match",
        "other": "py_bbbbbbbbbb",
    }


# --------------------------------------------------------------------------
# The widget (#720, decision 149)
# --------------------------------------------------------------------------


def _tools(url: str, token: str) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return {t.name: t for t in (await session.list_tools()).tools}

    return asyncio.run(run())


class TestWidget:
    def test_needs_attention_names_its_widget(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        tools = _tools(live_server.url, world["reader"])
        assert tools["needs_attention"].meta["ui"] == {"resourceUri": "ui://purser/attention"}
        (result,) = _session_calls(live_server.url, world["reader"], [("needs_attention", {})])
        assert result.meta["ui"] == {"resourceUri": "ui://purser/attention"}
        from purser.mcp.presentation import WIDGETS

        assert "attention" in WIDGETS

    def test_attention_details_is_an_app_only_read(
        self, world: dict[str, Any], live_server: LiveServer, migrated_engine: Engine
    ) -> None:
        """Declared for the widget (_meta.ui.visibility ["app"]) and left out
        of the agents' tool guide; to the server it is an ordinary read-scope
        tool, listed in tools/list, audited and disclosed like any read."""
        tools = _tools(live_server.url, world["reader"])
        details = tools["attention_details"]
        assert details.meta["ui"] == {"visibility": ["app"]}
        assert details.annotations.read_only_hint is True
        from purser.mcp.guide import build_llms_txt

        guide = asyncio.run(build_llms_txt())
        assert "attention_details" not in guide and "needs_attention" in guide

        hidden = _all_groups(
            live_server.url, world["reader"], withhold=["payee", "description", "amount"]
        )
        by_id = {i["id"]: (g["key"], i) for g in hidden for i in g["items"]}
        ids = [*by_id, str(uuid.uuid4())]
        (result,) = _session_calls(
            live_server.url, world["reader"], [("attention_details", {"ids": ids})]
        )
        assert not result.is_error, result.content[0].text
        items = result.structured_content["items"]
        assert [i["id"] for i in items] == list(by_id)  # the unknown id is left out
        got = {i["id"]: i for i in items}
        assert got[world["feed_row"]]["payee"] == FEED_PAYEE
        assert Decimal(got[world["feed_row"]]["amount"]) == Decimal("-33.00")
        late = [i for key, i in by_id.values() if key == "late_bills"]
        assert {got[i["id"]].get("payee") for i in late} == {LATE_PAYEE, ONE_OFF_PAYEE}
        match = next(i for key, i in by_id.values() if key == "match")
        assert BILL_PAYEE in got[match["id"]]["headline"]
        # Only the withholdable fields: never the actions or links again.
        assert all(set(i) <= {"id", *attention.DETAIL_FIELDS} for i in items)

        # Disclosure is the call's own: withheld when asked.
        (scrubbed,) = _session_calls(
            live_server.url,
            world["reader"],
            [("attention_details", {"ids": [world["feed_row"]], "withhold": ["payee", "amount"]})],
        )
        (row,) = scrubbed.structured_content["items"]
        assert row["payee"].startswith("py_") and "amount" not in row
        assert scrubbed.structured_content["withheld"] == ["amount", "payee"]
        with migrated_engine.connect() as conn:
            calls = conn.execute(
                text("SELECT count(*) FROM audit_log WHERE action = 'mcp.attention_details'")
            ).scalar_one()
        assert calls == 2

    def test_attention_details_takes_at_most_fifty_ids(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        (result,) = _session_calls(
            live_server.url,
            world["reader"],
            [("attention_details", {"ids": [str(uuid.uuid4()) for _ in range(51)]})],
        )
        assert result.is_error and "at most 50" in result.content[0].text
