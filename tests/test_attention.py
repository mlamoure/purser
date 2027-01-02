"""Needs attention (issues #719 and #750, DESIGN §10, decisions 148 and 154).

``needs_attention`` returns everything that waits for the person, sorted into
the types and levels ``purser.attention.TYPES`` defines: the same counts and
item order as the reads the web app makes, with a link and the allowed
actions on every item; ``GET /attention/summary`` returns the same counts
without items. These tests build one synthetic world holding every kind of
item, compare the tool and the summary with those reads, execute every
action the tool emits as written, and check counting (the uncategorized
window), disclosure, links and the response budget. Synthetic data only;
dates come from the pinned clock.
"""

import asyncio
import json
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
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
from purser import attention, crypto, review
from tests import bank_text
from tests.conftest import MCP_HTTP_TIMEOUT, PinnedClock, today
from tests.test_matching import _imported
from tests.test_mcp import LiveServer

ROOT = Path(__file__).resolve().parent.parent
SUGGESTION_TSX = ROOT / "frontend/src/components/SuggestionCard.tsx"
# The Needs attention types' own buttons (Other uncategorized transactions, #796).
ATTENTION_TYPES_TSX = ROOT / "frontend/src/components/AttentionTypes.tsx"
# A late bill's and an unmatched entry's buttons and More menu (#1188).
LATE_BILL_ACTIONS_TSX = ROOT / "frontend/src/components/LateBillActions.tsx"
# The register: its page and the row, header and table components (#824).
REGISTER_TSX = [
    ROOT / "frontend/src/pages/AccountRegister.tsx",
    *sorted(
        p
        for p in (ROOT / "frontend/src/components/register").glob("*.tsx")
        if not p.name.endswith(".test.tsx")
    ),
]

CHECKING = "assets.checking"
SAVINGS = "assets.savings"
CARD = "liabilities.card"
BROKER = "assets.broker"
# A brokerage account whose holdings are entered in Purser (#1457).
HELD = "assets.held"
# Its hand-priced fund, priced last 40 days ago: a stale price.
STALE_SYMBOL = "EXCIT"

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


def _connect(*paths: str) -> None:
    """Give these accounts a bank feed, as mapping one would. Its login is
    disabled, so it is no item of its own."""
    from sqlalchemy import select

    from purser.models import Account, Connection

    with purser.db.get_sessionmaker().begin() as session:
        connection = Connection(provider="simplefin", status="disabled")
        session.add(connection)
        session.flush()
        for path in paths:
            account = session.scalars(select(Account).where(Account.path == path)).one()
            account.connection_id = connection.id


def build_world(c: TestClient, engine: Engine, clock: PinnedClock) -> dict[str, Any]:
    """Every kind of attention item, once: two late bills (a schedule
    occurrence and a one-off expected row), a match card, a transfer_pair
    card, a split card, an agent-proposed schedule, a
    trade_rule card, rows to review for both reasons, and tokens."""
    from purser import rules, splits, transfers

    # Connections survive reset_db (raw_fetches holds them): a bank login an
    # earlier test left needing a new sign-in would be a "Bank connections"
    # item here (#688). This world starts with none.
    with engine.begin() as conn:
        conn.execute(text("UPDATE connections SET status = 'disabled'"))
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
    # so the clock goes back to make it), and a one-off expected row eight
    # days ago (a purchase entered by hand after the fact is late only once
    # the matcher's 5-day date window plus 2 days has passed, #824); no bank
    # row pays either.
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
                "autopost_policy": "wait_for_match",
                "payee": LATE_PAYEE,
                "category": "expenses.utilities",
            },
        ),
        201,
    )
    # A match card: a schedule's bill six days ago and a bank row the matcher
    # proposes for it (close payee and date, a far-off amount:
    # test_matching's mid-score recipe). A schedule's occurrence, because a
    # one-off entry matches by exact amount only (#1186 A).
    _ok(
        c.post(
            "/schedules",
            json={
                "account": CHECKING,
                "rrule": "FREQ=YEARLY",
                "dtstart": (real_now - timedelta(days=6)).date().isoformat(),
                "amount": "-180.00",
                "autopost_policy": "wait_for_match",
                "payee": BILL_PAYEE,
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
                "date": (today() - timedelta(days=8)).isoformat(),
                "payee": ONE_OFF_PAYEE,
                "status": "expected",
            },
        ),
        201,
    )

    # The bank row the matcher proposes for the schedule's bill above.
    _imported(
        c, engine, CHECKING, "-95.00", today() - timedelta(days=3), payee="City Utilities Pmt"
    )
    # A second match card: a weekly fixed schedule whose second charge posts
    # at a new price, which waits saying the amount changed (decision 197).
    weekly = _ok(
        c.post(
            "/schedules",
            json={
                "account": CHECKING,
                "rrule": "FREQ=WEEKLY",
                "dtstart": today().isoformat(),
                "amount": "-9.99",
                "autopost_policy": "wait_for_match",
                "payee": PRICE_PAYEE,
                "category": "expenses.dining",
            },
        ),
        201,
    )
    instances = _ok(c.get(f"/schedules/{weekly['id']}"))["instances"]
    for instance, amount in zip(instances, ("-9.99", "-11.99"), strict=False):
        _imported(c, engine, CHECKING, amount, date.fromisoformat(instance["date"]), PRICE_PAYEE)
    stats = _ok(c.post("/matching/run"))
    assert stats["proposed"] == 2, stats

    # Two transfer candidates: one stays a transfer_pair card, the other is
    # confirmed by hand after an earlier transfer of the pair confirmed by
    # hand last month (a link files no rule card, decision 241).
    before_out = _imported(
        c, engine, CHECKING, "-290.00", today() - timedelta(days=34), payee="EXAMPLE ONLINE DEBIT"
    )
    before_in = _imported(
        c, engine, CARD, "290.00", today() - timedelta(days=34), payee="EXAMPLE CREDIT RECEIVED"
    )
    _ok(
        c.post(
            "/matching/confirm-transfer",
            json={"outgoing_id": before_out, "incoming_id": before_in},
        )
    )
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
        # Test rows each insert their own payee; the importer resolves one
        # payee per name. Aliasing makes the two debits' payees one.
        source, target = (
            session.execute(
                text("SELECT payee_id FROM transactions WHERE id = :id"), {"id": tx_id}
            ).scalar_one()
            for tx_id in (before_out, link_out)
        )
        rules.alias_payee(session, source_id=source, target_id=target, token=None)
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
    # as a securities trade, like one marked last month.
    earlier = _ok(
        bank_text.post(
            c,
            "/transactions",
            json={
                "account": BROKER,
                "category": "expenses.uncategorized",
                "amount": "-200.00",
                "date": (today() - timedelta(days=30)).isoformat(),
                "payee": "YOU BOUGHT",
                "description": "YOU BOUGHT 8 SHARES OF EXAMPLE FUND",
                "status": "posted",
            },
        ),
        201,
    )
    _ok(c.patch(f"/transactions/{earlier['id']}", json={"securities_trade": True}))
    trade = _ok(
        bank_text.post(
            c,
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

    # A stale price (#1457): a fund in a brokerage account whose holdings are
    # entered in Purser, priced by hand 40 days ago (past price_stale_days).
    ids[HELD] = _ok(
        c.post("/accounts", json={"name": "Held Funds", "type": "brokerage", "path": HELD}), 201
    )["id"]
    _ok(c.patch(f"/accounts/{ids[HELD]}", json={"holdings_source": "manual"}))
    _ok(
        c.post(
            f"/accounts/{ids[HELD]}/positions",
            json={
                "symbol": STALE_SYMBOL,
                "quantity": "4",
                "cost_basis": "100.00",
                "as_of": (today() - timedelta(days=60)).isoformat(),
            },
        ),
        201,
    )
    _ok(
        c.post(
            "/prices",
            json={
                "symbol": STALE_SYMBOL,
                "date": (today() - timedelta(days=40)).isoformat(),
                "close": "30.00",
            },
        )
    )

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

    # A pending row an API token wrote on savings: a pending row like any
    # other (decision 226), no Needs attention item.
    ids["token_pending"] = _ok(
        c.post(
            "/transactions",
            json={
                "account": SAVINGS,
                "category": "expenses.dining",
                "amount": "-12.50",
                "date": today().isoformat(),
                "payee": "Example Bistro",
            },
            headers={"Authorization": f"Bearer {ids['agent']}"},
        ),
        201,
    )["id"]
    # Late as an entry only where a bank row can come for it. Last, so that
    # nothing above is recorded as waiting for one.
    _connect(CHECKING)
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
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, timeout=MCP_HTTP_TIMEOUT
            ) as http,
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
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, timeout=MCP_HTTP_TIMEOUT
            ) as http,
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


# The issue's model table (#750), pinned here so a change to TYPES is a
# deliberate change to this test: level, key, title, suggestion kinds held.
SPEC: list[tuple[str, str, str, tuple[str, ...]]] = [
    ("problem", "late_bills", "Late bills", ()),
    ("problem", "unmatched_entries", "Unmatched entries", ()),
    ("problem", "late_transfers", "Late transfers", ()),
    ("problem", "reconciliation_adjustments", "Reconciliation adjustments", ()),
    ("problem", "sign_changes", "Bank sign changes", ("sign_change",)),
    ("problem", "bank_connections", "Bank connections", ()),
    ("problem", "rules_to_closed_accounts", "Rules to closed accounts", ()),
    ("decide", "payment_variations", "Confirm matches", ("match",)),
    ("decide", "possible_transfers", "Possible transfers", ("transfer_pair", "split_backing")),
    ("decide", "split_entries", "Split entries to match", ()),
    ("decide", "uncategorized", "Uncategorized transactions", ()),
    (
        "recommended",
        "recommended_schedules",
        "Recommended scheduled transactions",
        ("schedule",),
    ),
    ("recommended", "schedule_changes", "Proposed schedule changes", ("schedule_update",)),
    ("recommended", "category_rules", "Category rules", ("split", "trade_rule")),
    ("recommended", "uncategorized_other", "Other uncategorized transactions", ()),
    ("recommended", "stale_prices", "Stale prices", ()),
    ("done", "confirmed_automatically", "Confirmed automatically", ()),
]
COUNTED_LEVELS = ("problem", "decide")


def _summary(c: TestClient, **params: Any) -> dict[str, Any]:
    return dict(_ok(c.get("/attention/summary", params=params)))


def _reads(c: TestClient, account: str | None = None) -> list[tuple[str, str, int, list[str]]]:
    """Per type (SPEC order): key, level, count and the first ten item ids,
    from the reads the web app makes: /matching/unmatched by ``attention``
    (late bills and unmatched entries), /suggestions/counts and one page per kind oldest
    first, the review summary and batch by reason, /matching/auto-confirmed."""
    params = {"account": account} if account else {}
    unmatched = [
        b
        for b in _ok(c.get("/matching/unmatched", params={"direction": "expected"}))
        if account is None or b["account_id"] == account
    ]
    late = [b for b in unmatched if b["attention"] == "late_bill"]
    entries = [b for b in unmatched if b["attention"] == "unmatched_entry"]
    counts = _ok(c.get("/suggestions/counts", params=params))
    summary = _ok(c.get("/transactions/review-summary"))
    block = (
        next((a for a in summary["accounts"] if a["account_id"] == account), None)
        if account
        else summary
    )
    batch = _ok(c.get("/transactions/review-batch", params={"limit": 25, **params}))["rows"]
    confirmed = _ok(c.get("/matching/auto-confirmed", params=params))
    out = []
    for level, key, _, kinds in SPEC:
        if kinds:
            ids = [
                s["id"]
                for kind in kinds
                for s in _ok(
                    c.get(
                        "/suggestions",
                        params={"kind": kind, "limit": 10, "sort": "oldest", **params},
                    )
                )
            ]
            out.append((key, level, sum(counts[k] for k in kinds), ids[:10]))
        elif key == "late_bills":
            out.append((key, level, len(late), [b["transaction_id"] for b in late][:10]))
        elif key == "unmatched_entries":
            out.append((key, level, len(entries), [b["transaction_id"] for b in entries][:10]))
        elif key == "late_transfers":
            page = _ok(c.get("/attention/late-transfers", params=params))
            out.append((key, level, page["total"], [item["id"] for item in page["items"]][:10]))
        elif key in ("uncategorized", "reconciliation_adjustments"):
            reason = "uncategorized" if key == "uncategorized" else "reconciliation_adjustment"
            count = int(block[key] if block else 0)
            out.append((key, level, count, [r["id"] for r in batch if r["reason"] == reason][:10]))
        elif key == "split_entries":
            # The web app's read: GET /merges (#1042), the accounts with a
            # supported combination or a merge the bank took back (#1186).
            waiting = _ok(c.get("/merges", params=params))
            listed = [w for w in waiting if w["combinations"] or w["undone"]]
            out.append((key, level, len(listed), [w["account_id"] for w in listed][:10]))
        elif key == "rules_to_closed_accounts":
            # The web app's read: GET /rules, the active rules whose target
            # account is closed (#1105), narrowed to rules aimed at the account.
            closed = [
                r for r in _ok(c.get("/rules")) if r["state"] == "active" and r["target_closed"]
            ]
            if account:
                accounts = _ok(c.get("/accounts", params={"include_closed": True}))
                path = next(a["path"] for a in accounts if a["id"] == account)
                closed = [r for r in closed if r["action"] == f"-> [{path}]"]
            out.append((key, level, len(closed), [r["id"] for r in closed][:10]))
        elif key == "uncategorized_other":
            # One recommendation (#796) about the rows its search lists.
            rows = _ok(
                c.get(
                    "/transactions",
                    params={"q": review.UNCATEGORIZED_OTHER_QUERY, "limit": 1, **params},
                )
            )["total"]
            out.append((key, level, 1 if rows else 0, [key] if rows else []))
        elif key == "stale_prices":
            # The web app's read: the Holdings page's accounts (#1457), each
            # with a line on a stale price.
            portfolio = _ok(c.get("/holdings/portfolio", params=params))
            stale = [
                a["account_id"]
                for a in portfolio["accounts"]
                if any(line["stale_price"] for line in a["lines"])
            ]
            out.append((key, level, len(stale), stale[:10]))
        else:
            out.append((key, level, len(confirmed), [r["match_id"] for r in confirmed][:10]))
    return out


class TestTheTypes:
    def test_the_table_is_the_issues(self) -> None:
        assert [(t.level, t.key, t.title, t.kinds) for t in attention.TYPES] == SPEC
        assert [(lv.key, lv.title, lv.counted) for lv in attention.LEVELS] == [
            ("problem", "Problems", True),
            ("decide", "To decide", True),
            ("recommended", "Recommendations", False),
            ("done", "Done for you", False),
        ]
        # Each level has one short help line (#770); the key stays
        # ``recommended`` while its title reads "Recommendations".
        for lv in attention.LEVELS:
            assert lv.help and len(lv.help) <= 120 and lv.help.endswith(".")
            assert "Recommended" not in lv.title
        for t in attention.TYPES:
            assert t.help and len(t.help) <= 120 and t.help.endswith(".")
            assert "Suggested" not in t.title + t.help  # "Recommended" replaces it
            assert t.title[0].isupper() and t.title[1:] == t.title[1:].lower()
        # Every suggestion kind the inbox knows has exactly one type.
        from purser import suggestions

        held = [kind for t in attention.TYPES for kind in t.kinds]
        assert sorted(held) == sorted(suggestions.KINDS)

    def test_old_links_map_to_the_type_that_holds_them(self) -> None:
        """Links issued before #750 carry a Dashboard group key; each lands on
        the type that now holds it (the Purser UI reads the same mapping)."""
        holder = {kind: t.key for t in attention.TYPES for kind in t.kinds}
        for kind, key in holder.items():
            assert attention.type_for_legacy_key(kind) == key
        assert attention.type_for_legacy_key("late_bills") == "late_bills"
        assert attention.type_for_legacy_key("auto_confirmed") == "confirmed_automatically"
        # review showed both reasons: it names no type, so its link opens
        # the page unfiltered.
        assert attention.type_for_legacy_key("review") is None
        assert "review" not in attention.LEGACY_KEYS
        # A type key, or a kind added later, is its own type.
        assert attention.type_for_legacy_key("category_rules") == "category_rules"
        assert attention.type_for_legacy_key("a_kind_added_later") == "a_kind_added_later"
        keys = {t.key for t in attention.TYPES}
        assert set(attention.LEGACY_KEYS.values()) <= keys
        # Read per type, every old key lands on exactly one type.
        per_type = [k for t in attention.TYPES for k in attention.legacy_keys_for(t.key)]
        assert sorted(per_type) == sorted(attention.LEGACY_KEYS)
        assert attention.legacy_keys_for("a_kind_added_later") == ["a_kind_added_later"]


class TestThePicture:
    def test_types_counts_and_order_equal_the_reads(
        self, world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
    ) -> None:
        """Type by type, the tool lists what the web app's reads list, in
        their order, with their counts; the summary has the same counts and
        every type; total, counted and the levels add up the same way."""
        c = admin_client
        expected = _reads(c)
        groups = _all_groups(live_server.url, world["reader"])
        got = [(g["key"], g["level"], g["count"], [i["id"] for i in g["items"]]) for g in groups]
        assert got == [e for e in expected if e[2]]
        # Every type but the done one has something in the world, except a
        # bank sign change and a bank connection (the busiest world has them)
        # and split entries, which need a bank-connected account
        # (tests/test_merges.py lists them).
        listed = [
            s
            for s in SPEC[:-1]
            if s[1]
            not in (
                "late_transfers",
                "sign_changes",
                "bank_connections",
                "rules_to_closed_accounts",
                "split_entries",
                "schedule_changes",
            )
        ]
        assert [g[0] for g in got] == [key for _, key, _, _ in listed]
        for group, (_, key, title, _) in zip(groups, listed, strict=False):
            assert (group["key"], group["title"]) == (key, title)
            spec = next(t for t in attention.TYPES if t.key == key)
            assert group["help"] == spec.help
            assert group["short_help"] == spec.short_help
            counts_toward = group["level"] in COUNTED_LEVELS
            assert group["counted"] == (group["count"] if counts_toward else 0)
        assert next(g for g in groups if g["key"] == "uncategorized")["days"] == 90
        assert next(g for g in groups if g["key"] == "payment_variations")["kinds"] == {
            "match": 2,
        }

        _, whole = _attention(live_server.url, world["reader"])
        counted = sum(e[2] for e in expected if e[1] in COUNTED_LEVELS)
        assert whole["total"] == counted
        summary = _summary(c)
        assert summary["counted"] == counted
        assert summary["uncategorized_days"] == 90
        assert [(t["key"], t["level"], t["count"]) for t in summary["types"]] == [
            e[:3] for e in expected
        ]
        assert [(t["title"], t["help"]) for t in summary["types"]] == [
            (t.title, t.help) for t in attention.TYPES
        ]
        assert [t["short_help"] for t in summary["types"]] == [
            t.short_help for t in attention.TYPES
        ]
        assert all(t["short_help"] for t in summary["types"])
        # Each type's kinds in its order, with the inbox's counts, and the old
        # link keys that land on it.
        counts = _ok(c.get("/suggestions/counts"))
        assert [t["kinds"] for t in summary["types"]] == [
            [{"kind": k, "count": counts[k]} for k in kinds] for _, _, _, kinds in SPEC
        ]
        by_key = {t["key"]: t for t in summary["types"]}
        assert by_key["payment_variations"]["kinds"] == [{"kind": "match", "count": 2}]
        assert {k: t["legacy_keys"] for k, t in by_key.items()} == {
            "late_bills": ["late_bills"],
            "unmatched_entries": [],
            "late_transfers": [],
            "reconciliation_adjustments": [],
            "sign_changes": ["sign_change"],
            "bank_connections": [],
            "rules_to_closed_accounts": [],
            "payment_variations": ["match"],
            "possible_transfers": ["transfer_pair", "split_backing"],
            "split_entries": [],
            "uncategorized": [],
            "recommended_schedules": ["schedule"],
            "schedule_changes": ["schedule_update"],
            "category_rules": ["split", "transfer_link", "trade_rule"],
            "uncategorized_other": [],
            "stale_prices": [],
            "confirmed_automatically": ["auto_confirmed"],
        }
        # The MCP answer's kinds say the same.
        for group in groups:
            if "kinds" in group:
                assert list(group["kinds"].items()) == [
                    (k["kind"], k["count"]) for k in by_key[group["key"]]["kinds"]
                ]
        assert [
            (lv["key"], lv["title"], lv["help"], lv["count"], lv["counted"])
            for lv in summary["levels"]
        ] == [
            (
                lv.key,
                lv.title,
                lv.help,
                sum(e[2] for e in expected if e[1] == lv.key),
                sum(e[2] for e in expected if e[1] == lv.key) if lv.counted else 0,
            )
            for lv in attention.LEVELS
        ]
        assert whole["levels"] == [lv for lv in summary["levels"] if lv["count"]]

    def test_one_account_narrows_every_count(
        self, world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
    ) -> None:
        for path in (CHECKING, SAVINGS, CARD, BROKER, HELD):
            account_id = world[path]
            expected = _reads(admin_client, account_id)
            _, out = _attention(live_server.url, world["reader"], account=path, limit=10)
            assert [(g["key"], g["count"]) for g in out["groups"]] == [
                (e[0], e[2]) for e in expected if e[2]
            ], path
            summary = _summary(admin_client, account=path)
            assert [t["count"] for t in summary["types"]] == [e[2] for e in expected], path
            assert summary["counted"] == out["total"], path
        _, on_card = _attention(live_server.url, world["reader"], account=CARD, limit=10)
        by_key = {g["key"]: g for g in on_card["groups"]}
        # The late bill and the unmatched entry are both on checking.
        assert "late_bills" not in by_key and "unmatched_entries" not in by_key
        assert [i["id"] for i in by_key["uncategorized"]["items"]] == [world["feed_row"]]

    def test_a_tokens_pending_row_is_not_a_needs_attention_item(
        self, world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
    ) -> None:
        """Decision 226: a pending row an API token wrote is a pending row.
        No type lists or counts it; the review summary's legacy count,
        ``agent_pending``, still does."""
        _, on_savings = _attention(live_server.url, world["reader"], account=SAVINGS, limit=10)
        assert "agent_proposals" not in [g["key"] for g in on_savings["groups"]]
        listed = {i["id"] for g in on_savings["groups"] for i in g["items"]}
        assert world["token_pending"] not in listed
        _, whole = _attention(live_server.url, world["reader"])
        assert "agent_proposals" not in [g["key"] for g in whole["groups"]]
        assert "agent_proposals" not in [t["key"] for t in _summary(admin_client)["types"]]
        with purser.db.get_sessionmaker()() as session:
            counts = review.summary(session)
        assert counts["agent_pending"] == 1
        (savings,) = [a for a in counts["accounts"] if str(a["account_id"]) == world[SAVINGS]]
        assert savings["agent_pending"] == 1
        over_rest = _ok(admin_client.get("/transactions/review-summary"))
        assert over_rest["agent_pending"] == 1

    def test_the_count_queries_agree_with_the_lists(self, world: dict[str, Any]) -> None:
        """The summary counts late bills and unmatched entries with one
        query each; the picture lists them from the unmatched report. Same
        rows, on every account: the schedule's occurrence is the late bill,
        the purchase entered after the fact the unmatched entry (#1188)."""
        from purser import matching

        with purser.db.get_sessionmaker()() as session:
            report = matching.list_unmatched(session, direction="expected")
            for attention_key, entries in (("late_bill", False), ("unmatched_entry", True)):
                rows = [r for r in report if r["attention"] == attention_key]
                assert matching.late_expected_count(session, entries=entries) == len(rows) == 1
                for path in (CHECKING, SAVINGS, CARD, BROKER):
                    account_id = uuid.UUID(world[path])
                    assert matching.late_expected_count(
                        session, account_id=account_id, entries=entries
                    ) == len([r for r in rows if r["account_id"] == account_id])

    def test_an_unknown_kind_is_its_own_counted_type(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A kind no type holds (one added later): its own type at decide,
        after the named decide types, titled from its name, counted, listed
        with headline and url and no actions; nothing raises."""
        monkeypatch.setattr(
            attention,
            "TYPES",
            tuple(t for t in attention.TYPES if t.key != "recommended_schedules"),
        )
        monkeypatch.setattr(
            attention,
            "SUGGESTION_ACTIONS",
            {k: v for k, v in attention.SUGGESTION_ACTIONS.items() if k != "schedule"},
        )
        from purser.mcp.tools_attention import headline

        with purser.db.get_sessionmaker()() as session:
            out = attention.picture(session)
            summary = attention.summary(session)
        keys = [g["key"] for g in out["groups"]]
        assert keys.index("schedule") == keys.index("uncategorized") + 1
        (group,) = [g for g in out["groups"] if g["key"] == "schedule"]
        assert (group["title"], group["level"], group["kinds"]) == (
            "Schedule",
            "decide",
            {"schedule": 1},
        )
        assert group["counted"] == group["count"] == 1
        (item,) = group["items"]
        assert item["headline"] and item["actions"] == [] and item["kind"] == "schedule"
        assert item["url"].endswith(f"/needs-attention?type=schedule&card={item['id']}")
        assert attention.actions_for("a_kind_added_later", {"id": item["id"]}) == []
        assert summary["counted"] == out["total"]
        unknown = next(t for t in summary["types"] if t["key"] == "schedule")
        assert unknown["counted"] == 1
        assert unknown["kinds"] == [{"kind": "schedule", "count": 1}]
        assert unknown["legacy_keys"] == ["schedule"]  # an old link to the kind still lands
        assert "Schedule 1" in headline(out).split("Recommendations:")[0]

    def test_kind_must_name_a_type(self, world: dict[str, Any], live_server: LiveServer) -> None:
        (result,) = _session_calls(
            live_server.url, world["reader"], [("needs_attention", {"kind": "bogus"})]
        )
        assert result.is_error
        assert "kind must be one of late_bills, unmatched_entries, late_transfers" in (
            result.content[0].text
        )

    def test_an_old_group_key_reads_as_the_type_it_became(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        """An older copy of a skill may pass a pre-#750 group key: one that
        became exactly one type answers for that type; review, which became
        two, is refused naming them."""
        for old, key in (
            ("match", "payment_variations"),
            ("transfer_link", "category_rules"),
            ("auto_confirmed", "confirmed_automatically"),
            ("schedule", "recommended_schedules"),
        ):
            answer = _attention(live_server.url, world["reader"], kind=old)
            assert answer == _attention(live_server.url, world["reader"], kind=key), old
            assert [g["key"] for g in answer[1]["groups"]] in ([key], [])
        (result,) = _session_calls(
            live_server.url, world["reader"], [("needs_attention", {"kind": "review"})]
        )
        assert result.is_error
        assert (
            "it became uncategorized, reconciliation_adjustments; pass one"
            in result.content[0].text
        )

    def test_all_clear(self, admin_client: TestClient, live_server: LiveServer) -> None:
        token = _ok(admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}), 201)[
            "token"
        ]
        text, out = _attention(live_server.url, token)
        assert text == "All clear: nothing needs a decision."
        assert out == {"total": 0, "levels": [], "groups": [], "truncated": False}
        summary = _summary(admin_client)
        assert summary["counted"] == 0
        assert [t["key"] for t in summary["types"]] == [key for _, key, _, _ in SPEC]
        assert all(t["count"] == 0 for t in summary["types"])


# --------------------------------------------------------------------------
# Counting: totals, the headline and the uncategorized window
# --------------------------------------------------------------------------


class TestCounting:
    def test_recommended_and_done_never_count(
        self, world: dict[str, Any], live_server: LiveServer
    ) -> None:
        text, out = _attention(live_server.url, world["reader"])
        by_key = {g["key"]: g for g in out["groups"]}
        assert by_key["recommended_schedules"]["count"] == 1
        assert by_key["category_rules"]["count"] == 2
        assert by_key["recommended_schedules"]["counted"] == 0
        assert by_key["category_rules"]["counted"] == 0
        # Problems: 1 late bill, 1 unmatched entry and 1 adjustment. To
        # decide: 2 payment variations, 1 possible transfer and 1
        # uncategorized feed row. The pending row an API token wrote counts
        # nowhere (decision 226).
        problems = (
            by_key["late_bills"]["count"]
            + by_key["unmatched_entries"]["count"]
            + by_key["reconciliation_adjustments"]["count"]
        )
        decide = sum(
            by_key[k]["count"]
            for k in ("payment_variations", "possible_transfers", "uncategorized")
        )
        assert out["total"] == problems + decide == 7
        assert text.startswith(
            f"{problems + decide} items need attention ({problems} problems, {decide} to decide): "
            "Late bills 1; Unmatched entries 1; Reconciliation adjustments 1; "
            "Confirm matches 2; "
            "Possible transfers 1; Uncategorized transactions 1. "
            "Recommendations: Recommended scheduled transactions 1; Category rules 2; "
            "Other uncategorized transactions "
            f"{by_key['uncategorized_other']['items'][0]['rows']}; Stale prices 1."
        )
        assert by_key["stale_prices"]["counted"] == 0

    def test_the_uncategorized_window_counts_by_transaction_date(
        self, admin_client: TestClient, live_server: LiveServer
    ) -> None:
        """The day N days ago (the ledger day's) is inside the window, the day
        before it is outside; every row stays listed and in the full count;
        changing the setting changes the counts at once (no restart)."""
        c = admin_client
        _ok(c.post("/accounts", json={"name": "Card", "type": "credit_card", "path": CARD}), 201)
        _ok(
            c.post(
                "/categories",
                json={
                    "name": "Uncategorized",
                    "type": "category_expense",
                    "path": "expenses.uncategorized",
                },
            ),
            201,
        )
        rows = {
            days: _feed_row(CARD, "-4.00", f"Example Shop {days}", days) for days in (0, 90, 91)
        }
        token = _ok(c.post("/tokens", json={"name": "r", "scopes": ["read"]}), 201)["token"]

        def counts() -> tuple[int, int, int, int]:
            summary = _summary(c)
            (row,) = [t for t in summary["types"] if t["key"] == "uncategorized"]
            _, out = _attention(live_server.url, token, kind="uncategorized", limit=10)
            (group,) = out["groups"]
            assert (group["count"], group["counted"]) == (row["count"], row["counted"])
            assert group["days"] == summary["uncategorized_days"]
            assert out["total"] == summary["counted"] == row["counted"]
            assert {i["id"] for i in group["items"]} == set(rows.values())  # all listed
            return row["count"], row["counted"], summary["uncategorized_days"], out["total"]

        assert counts() == (3, 2, 90, 2)  # 0 and 90 days ago are inside
        _ok(c.put("/config", json={"attention_uncategorized_days": 91}))
        assert counts() == (3, 3, 91, 3)
        _ok(c.put("/config", json={"attention_uncategorized_days": 1}))
        assert counts() == (3, 1, 1, 1)
        text, _ = _attention(live_server.url, token)
        assert text == (
            "1 item needs attention (1 to decide): "
            "Uncategorized transactions 1 in the last 1 days (3 in all)."
        )
        _ok(c.delete("/config/attention_uncategorized_days"))
        assert counts()[2] == 90

    def test_the_window_follows_the_household_ledger_day(
        self, admin_client: TestClient, pinned_clock: PinnedClock
    ) -> None:
        """Just after UTC midnight in a zone still on the previous day: rows
        exactly N and N+1 ledger days back fall inside and outside. Counting
        from the UTC day would put the N-day row outside."""
        from purser import clock

        c = admin_client
        _ok(c.put("/config", json={"timezone": "America/Los_Angeles"}))
        utc_day = today()
        pinned_clock.set(datetime.combine(utc_day, time(0, 30), tzinfo=UTC))
        ledger_day = clock.ledger_today()
        assert ledger_day == today() - timedelta(days=1)  # the zone is a day behind
        _ok(c.post("/accounts", json={"name": "Card", "type": "credit_card", "path": CARD}), 201)
        _ok(
            c.post(
                "/categories",
                json={
                    "name": "Uncategorized",
                    "type": "category_expense",
                    "path": "expenses.uncategorized",
                },
            ),
            201,
        )
        days = 90
        for back in (days, days + 1):
            target = ledger_day - timedelta(days=back)
            _feed_row(CARD, "-4.00", f"Example Zone Shop {back}", (today() - target).days)
        summary = _summary(c)
        (row,) = [t for t in summary["types"] if t["key"] == "uncategorized"]
        assert (row["count"], row["counted"], summary["uncategorized_days"]) == (2, 1, days)

    def test_old_rows_alone_count_nothing_and_still_show(
        self, admin_client: TestClient, live_server: LiveServer
    ) -> None:
        c = admin_client
        _ok(c.post("/accounts", json={"name": "Card", "type": "credit_card", "path": CARD}), 201)
        _ok(
            c.post(
                "/categories",
                json={
                    "name": "Uncategorized",
                    "type": "category_expense",
                    "path": "expenses.uncategorized",
                },
            ),
            201,
        )
        _feed_row(CARD, "-4.00", "Example Old Shop", 400)
        token = _ok(c.post("/tokens", json={"name": "r", "scopes": ["read"]}), 201)["token"]
        text, out = _attention(live_server.url, token)
        assert out["total"] == 0 and _summary(c)["counted"] == 0
        (group,) = out["groups"]
        assert (group["key"], group["count"], group["counted"]) == ("uncategorized", 1, 0)
        assert text == (
            "Nothing counted needs a decision: "
            "Uncategorized transactions 0 in the last 90 days (1 in all)."
        )

    def test_confirmed_automatically_is_done_and_counted_by_one_query(
        self, admin_client: TestClient, migrated_engine: Engine, live_server: LiveServer
    ) -> None:
        """What a schedule's rule confirmed this week: its own count, never in
        the total, the same number by the count query and by the list."""
        from purser import matching

        c = admin_client
        _ok(
            c.post("/accounts", json={"name": "Everyday", "type": "checking", "path": CHECKING}),
            201,
        )
        _ok(
            c.post(
                "/categories",
                json={
                    "name": "Utilities",
                    "type": "category_expense",
                    "path": "expenses.utilities",
                },
            ),
            201,
        )
        schedule = _ok(
            c.post(
                "/schedules",
                json={
                    "account": CHECKING,
                    "category": "expenses.utilities",
                    "rrule": "FREQ=MONTHLY",
                    "dtstart": today().isoformat(),
                    "amount_type": "estimated",
                    "estimate_basis": "last",
                    "amount": "-180.00",
                    "payee": BILL_PAYEE,
                    "amount_match": "any",
                },
            ),
            201,
        )
        due = date.fromisoformat(_ok(c.get(f"/schedules/{schedule['id']}"))["instances"][0]["date"])
        _imported(c, migrated_engine, CHECKING, "-95.00", due + timedelta(days=1), payee=BILL_PAYEE)
        assert _ok(c.post("/matching/run"))["rule_confirmed"] == 1
        token = _ok(c.post("/tokens", json={"name": "r", "scopes": ["read"]}), 201)["token"]
        text, out = _attention(live_server.url, token)
        # The bank row the rule settled took the schedule's category
        # (decision 189): nothing to recommend besides.
        (group,) = out["groups"]
        assert (group["key"], group["level"], group["count"], group["counted"]) == (
            "confirmed_automatically",
            "done",
            1,
            0,
        )
        assert out["total"] == 0 and [lv["key"] for lv in out["levels"]] == ["done"]
        assert text == (
            "All clear: nothing needs a decision. 1 confirmed automatically in the last 7 days."
        )
        with purser.db.get_sessionmaker()() as session:
            listed = matching.list_rule_confirmed(session)
            assert matching.rule_confirmed_count(session) == len(listed) == 1
            account_id = listed[0]["account_id"]
            assert matching.rule_confirmed_count(session, account_id=account_id) == 1
            assert matching.rule_confirmed_count(session, account_id=uuid.uuid4()) == 0
        summary = _summary(c)
        assert summary["counted"] == 0
        assert summary["levels"][-1] == {
            "key": "done",
            "title": "Done for you",
            "help": next(lv.help for lv in attention.LEVELS if lv.key == "done"),
            "count": 1,
            "counted": 0,
        }


# --------------------------------------------------------------------------
# The REST summary
# --------------------------------------------------------------------------


class TestSummaryRoute:
    def test_read_scope_and_errors(self, admin_client: TestClient) -> None:
        from purser.api.app import create_app

        reader = _ok(admin_client.post("/tokens", json={"name": "r", "scopes": ["read"]}), 201)
        with TestClient(create_app()) as anonymous:
            assert anonymous.get("/attention/summary").status_code == 401
            resp = anonymous.get(
                "/attention/summary", headers={"Authorization": f"Bearer {reader['token']}"}
            )
        assert resp.status_code == 200, resp.text
        assert set(resp.json()) == {"counted", "uncategorized_days", "levels", "types"}
        missing = admin_client.get("/attention/summary", params={"account": "assets.nowhere"})
        assert missing.status_code == 404

    def test_it_is_in_the_openapi_export_and_declares_its_scope(
        self, migrated_engine: Engine
    ) -> None:
        """Takes migrated_engine for the encryption key create_app needs, so
        it passes when it runs alone (#955)."""
        from purser.api.app import create_app

        spec = create_app().openapi()
        operation = spec["paths"]["/attention/summary"]["get"]
        assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/AttentionSummaryOut"
        }
        checked_in = json.loads((ROOT / "frontend/openapi.json").read_text())
        assert "/attention/summary" in checked_in["paths"]

    def test_counts_cost_a_fixed_number_of_queries(
        self, world: dict[str, Any], migrated_engine: Engine
    ) -> None:
        """Count queries only: the same number of statements however many
        rows each type has (a ledger with years of history costs the same
        round-trips as this one)."""
        from sqlalchemy import event

        def statements(**kwargs: Any) -> int:
            seen: list[str] = []

            def log(*args: Any) -> None:
                seen.append(str(args[2]))

            with purser.db.get_sessionmaker()() as session:
                # On the session's own connection, not the migrated_engine
                # fixture: a test that clears purser.db's cached engine makes
                # them two objects, and this count was then 0 (#971).
                connection = session.connection()
                event.listen(connection, "before_cursor_execute", log)
                try:
                    attention.summary(session, **kwargs)
                finally:
                    event.remove(connection, "before_cursor_execute", log)
            assert seen, "the listener saw no statement of attention.summary"
            return len(seen)

        before = statements()
        for n in range(15):
            _feed_row(CARD, f"-{n + 1}.00", f"Example Many {n}", n)
        # 8, plus one for the split entries' Done for you cards (#627,
        # decision 180); each such card is checked, but they are the last
        # 7 days' automatic matches, never ledger rows; plus one for whether
        # any split entry waits on a bank-connected account at all (#1042;
        # only then are they read). The rows with no category that need no
        # review (#796) are counted in the review reasons' statement. Plus one
        # for the active rules whose target account is closed (#1105).
        # Plus one for the brokerage accounts with a stale price (#1457; no
        # holdings summary is built), and one for the occurrences schedules
        # entered that may still wait for their bank row (#1453): each is
        # loaded only once it is late. Plus one for the late pending manual
        # transfer batches (#1884) for evidence shared with the register.
        assert statements() == before <= 33
        assert statements(account_ref=CARD) <= before + 2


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
        elif name == "amount":
            # What was actually paid: a late bill on an account with no feed.
            arguments["amount"] = "-41.00"
        elif name == "date":
            # Paid yesterday (Mark paid), or expected tomorrow (Change
            # expected date): either way the item leaves the list. A price
            # recorded for yesterday is current.
            back = action["tool"] in ("settle_expected", "record_price")
            arguments["date"] = (today() + timedelta(days=-1 if back else 1)).isoformat()
        elif name == "close":
            arguments["close"] = "31.00"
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
            source = _source(group["key"], item)
            assert item["actions"] == attention.actions_for(source, item | _ids(item))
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


def _source(type_key: str, item: dict[str, Any]) -> str:
    """Where an item comes from, as actions_for takes it: a suggestion's
    kind, or the source of the other types."""
    if "kind" in item:
        return str(item["kind"])
    return {
        "late_bills": attention.LATE_BILLS,
        "unmatched_entries": attention.UNMATCHED_ENTRIES,
        "uncategorized": attention.REVIEW,
        "late_transfers": attention.LATE_TRANSFERS,
        "reconciliation_adjustments": attention.REVIEW,
        "uncategorized_other": attention.UNCATEGORIZED_OTHER,
        "stale_prices": attention.STALE_PRICES,
        "confirmed_automatically": attention.AUTO_CONFIRMED,
    }[type_key]


def _ids(item: dict[str, Any]) -> dict[str, Any]:
    """What actions_for reads besides the item's own keys: for a late bill
    or an unmatched entry, the unmatched report's fields its actions follow
    (its schedule, what the money does, whether a bank feeds the account,
    whether a series stands behind it); for a stale prices item, its
    symbols."""
    if "holdings" in item:
        return {"symbols": [h["symbol"] for h in item["holdings"]]}
    if "aging_days" not in item:
        return {}
    with purser.db.get_sessionmaker()() as session:
        from purser import matching

        (row,) = [
            r
            for r in matching.list_unmatched(session, direction="expected")
            if str(r["transaction_id"]) == item["id"]
        ]
        return {k: row[k] for k in ("schedule_id", "flow", "connected", "one_time")}


def test_actions_per_group(world: dict[str, Any], live_server: LiveServer) -> None:
    """Which decisions each kind of item offers, by label: unchanged by the
    types (#750), which only regroup them."""
    groups = {g["key"]: g for g in _all_groups(live_server.url, world["reader"])}
    labels: dict[str, list[list[str]]] = {}
    for key, group in groups.items():
        for item in group["items"]:
            labels.setdefault(item.get("kind", key), []).append(
                [a["label"] for a in item["actions"]]
            )
    # Checking has a bank feed, so the first action finds the bank row;
    # tests/test_expected_actions.py covers "Mark paid", without one.
    assert labels["late_bills"] == [
        ["Find payment", "Change expected date", "Skip this payment", "Remind me tomorrow"]
    ]
    assert labels["unmatched_entries"] == [["Find transaction"]]
    assert labels["stale_prices"] == [["Record price"]]
    assert labels["match"] == [["Confirm match", "Not this one"]] * 2
    assert labels["transfer_pair"] == [["Link as transfer", "Snooze 30d", "Not a transfer"]]
    assert labels["split"] == [
        ["Split like this", "Snooze 30d", "Reject this one", "Never for this payee"]
    ]
    assert labels["schedule"] == [
        ["Create scheduled transaction", "Snooze 30d", "Reject this one", "Never for this payee"]
    ]
    assert labels["trade_rule"] == [
        ["Create draft rule", "Snooze 30d", "Reject this one", "Never for this account"]
    ]
    review_items = groups["uncategorized"]["items"] + groups["reconciliation_adjustments"]["items"]
    by_id = {i["id"]: [a["label"] for a in i["actions"]] for i in review_items}
    assert by_id == {
        world["feed_row"]: ["Set category"],
        world["adjustment"]: ["Accept", "Set category"],
    }
    for action in (a for i in review_items for a in i["actions"]):
        if action["label"] == "Set category":
            assert action["needs"] == ["category"]


def test_a_merged_type_lists_its_kinds_in_order_and_pages_them_all(
    world: dict[str, Any], live_server: LiveServer
) -> None:
    """A type of several kinds lists them in its order, each oldest first;
    more pages the first kind with items left, and each later kind from
    offset 0: following it reaches every card."""
    for key, kinds in (("category_rules", ["split", "trade_rule"]),):
        _, full = _attention(live_server.url, world["reader"], kind=key, limit=10)
        (group,) = full["groups"]
        assert [i["kind"] for i in group["items"]] == kinds
        assert "more" not in group
        everything = [i["id"] for i in group["items"]]
        for limit in range(1, len(kinds)):
            _, part = _attention(live_server.url, world["reader"], kind=key, limit=limit)
            (group,) = part["groups"]
            listed = [i["id"] for i in group["items"]]
            assert listed == everything[:limit]
            more = group["more"]
            assert more == {
                "tool": "list_suggestions",
                "arguments": {"kind": kinds[limit], "sort": "oldest", "offset": 0},
            }
            # Follow more, then every later kind from offset 0.
            keys = list(group["kinds"])
            calls = [("list_suggestions", more["arguments"])] + [
                ("list_suggestions", {"kind": k, "sort": "oldest", "offset": 0})
                for k in keys[keys.index(more["arguments"]["kind"]) + 1 :]
            ]
            pages = _session_calls(live_server.url, world["reader"], calls)
            rest = [i["id"] for page in pages for i in page.structured_content["items"]]
            assert listed + rest == everything


# --------------------------------------------------------------------------
# Labels, links and disclosure
# --------------------------------------------------------------------------


def test_labels_are_the_admin_uis_words() -> None:
    """Every label but Set category (the register edits a category inline,
    with no button) is a button's text in the admin UI."""
    sources = (
        SUGGESTION_TSX.read_text()
        + ATTENTION_TYPES_TSX.read_text()
        + LATE_BILL_ACTIONS_TSX.read_text()
        + "".join(p.read_text() for p in REGISTER_TSX)
    )
    for label in attention.LABELS - {attention.SET_CATEGORY}:
        # A button's text, the reject buttons' neverLabel prop, or a
        # more-actions menu item's label.
        pattern = (
            rf'>\s*{re.escape(label)}(…)?\s*<|neverLabel="{re.escape(label)}"'
            rf'|label: "{re.escape(label)}(…)?"'
        )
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
    shapes the Purser UI resolves. A type and its cards open the Needs
    attention page (``/needs-attention?type=<key>[&card=<id>]``, a path the
    server answers with the app). A row to review lands on ``/`` and asks
    the app to forward it to the register: a browser loading
    ``/accounts/<id>`` directly gets the REST route of that path."""
    from purser.config import get_settings

    base = get_settings().public_url.rstrip("/")
    for group in _all_groups(live_server.url, world["reader"]):
        key = group["key"]
        assert group["url"] == f"{base}/needs-attention?type={key}"
        for item in group["items"]:
            url = urlsplit(item["url"])
            assert item["url"].startswith(base + "/")
            query = parse_qs(url.query)
            values = [v for vs in query.values() for v in vs]
            if key in ("uncategorized", "reconciliation_adjustments"):
                assert url.path == "/"
                assert query == {
                    "attention": ["review"],
                    "account": [_account_of(item)],
                    "transaction": [item["id"]],
                }
            elif key == "uncategorized_other":
                # The Transactions page, searched to those rows (#796).
                assert url.path == "/"
                assert query == {
                    "attention": ["transactions"],
                    "q": [review.UNCATEGORIZED_OTHER_QUERY],
                }
            elif key == "stale_prices":
                # The account's holdings (#1457).
                assert url.path == "/"
                assert query == {"attention": ["holdings"], "account": [item["id"]]}
            else:
                assert url.path == "/needs-attention"
                assert query == {"type": [key], "card": [item["id"]]}
            for value in values:  # ids and fixed words only
                assert value in (
                    key,
                    "review",
                    "transactions",
                    "holdings",
                    review.UNCATEGORIZED_OTHER_QUERY,
                ) or uuid.UUID(value)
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
    schedules = by_key["recommended_schedules"]
    assert schedules["count"] == counts["schedule"] == 31
    assert schedules["counted"] == 0
    assert by_key["uncategorized"]["count"] == summary["uncategorized"] == 31
    assert by_key["reconciliation_adjustments"]["count"] == 1
    counted = (
        2  # late bills
        + counts["match"]
        + counts["transfer_pair"]
        + summary["total"]
    )
    # The pending row an API token wrote adds nothing (decision 226).
    assert summary["agent_pending"] == 1
    assert out["total"] == counted == _summary(admin_client)["counted"]
    assert f"Recommended scheduled transactions {counts['schedule']}" in text
    # Each group lists its first items, and more pages on from them.
    page = _ok(admin_client.get("/suggestions", params={"kind": "schedule", "sort": "oldest"}))
    listed = [i["id"] for i in schedules["items"]]
    assert listed == [s["id"] for s in page][: len(listed)]
    assert schedules["more"]["arguments"] == {
        "kind": "schedule",
        "sort": "oldest",
        "offset": len(listed),
    }
    # Fair shares: a group with more to show never lists two fewer items
    # than another.
    listing = out["groups"]
    open_lengths = [len(g["items"]) for g in listing if len(g["items"]) < min(g["count"], 10)]
    lengths = [len(g["items"]) for g in listing]
    assert not open_lengths or max(lengths) - min(open_lengths) <= 1
    (more,) = _session_calls(
        live_server.url,
        world["reader"],
        [("list_suggestions", schedules["more"]["arguments"])],
    )
    assert [i["id"] for i in more.structured_content["items"]] == [
        s["id"] for s in page[len(listed) : len(listed) + 10]
    ]


def build_busiest_world(c: TestClient, engine: Engine, ids: dict[str, Any]) -> dict[str, Any]:
    """The world, with every type but split entries busy and the two review
    account lists full: uncategorized rows on four accounts, adjustments on
    three, a rule confirmation this week, a bank sign change on the
    brokerage account, a bank login that needs a new sign-in (#688) and an
    active rule whose target account is closed (#1105). It also holds
    pending rows an API token wrote on three accounts, which no type lists
    (decision 226)."""
    old = _ok(
        c.post(
            "/accounts",
            json={"name": "Old Savings", "type": "savings", "path": "assets.old_savings"},
        ),
        201,
    )
    _ok(c.post(f"/accounts/{old['id']}/close", json={}))
    rule = _ok(
        c.post(
            "/rules",
            json={
                "type": "categorize",
                "match_field": "payee",
                "match_mode": "contains",
                "match_text": "example old transfer",
                "category_id": old["id"],
            },
        ),
        201,
    )
    _ok(c.post(f"/rules/{rule['id']}/state", json={"state": "active"}))
    _ok(c.patch(f"/accounts/{ids[SAVINGS]}", json={"transfer_alert_days": 3}))
    for n in range(15):
        _ok(
            c.post(
                "/transactions/transfer",
                json={
                    "from_account": CHECKING,
                    "to_account": SAVINGS,
                    "date": (today() - timedelta(days=4 + n)).isoformat(),
                    "amount": "14.25",
                    "status": "posted",
                },
            ),
            201,
        )
    for path in (CHECKING, SAVINGS, BROKER):
        _feed_row(path, "-7.00", "Example Busy Shop", days_ago=1)
    for path, balance in ((CHECKING, "1000.00"), (CARD, "-500.00")):
        _ok(
            c.post(
                f"/accounts/{ids[path]}/reconcile",
                json={
                    "as_of": (today() - timedelta(days=1)).isoformat(),
                    "statement_balance": balance,
                },
            )
        )
    for path in (CHECKING, CARD):
        _ok(
            c.post(
                "/transactions",
                json={
                    "account": path,
                    "category": "expenses.dining",
                    "amount": "-3.50",
                    "date": today().isoformat(),
                    "payee": "Example Cafe",
                },
                headers={"Authorization": f"Bearer {ids['agent']}"},
            ),
            201,
        )
    _ok(
        c.post(
            "/categories",
            json={"name": "Gas", "type": "category_expense", "path": "expenses.gas"},
        ),
        201,
    )
    schedule = _ok(
        c.post(
            "/schedules",
            json={
                "account": CHECKING,
                "category": "expenses.gas",
                "rrule": "FREQ=MONTHLY",
                "dtstart": today().isoformat(),
                "amount_type": "estimated",
                "estimate_basis": "last",
                "amount": "-70.00",
                "payee": "Example Gas Co",
                "amount_match": "any",
            },
        ),
        201,
    )
    due = date.fromisoformat(_ok(c.get(f"/schedules/{schedule['id']}"))["instances"][0]["date"])
    _imported(c, engine, CHECKING, "-71.00", due + timedelta(days=1), payee="Example Gas Co")
    assert _ok(c.post("/matching/run"))["rule_confirmed"] == 1
    _ok(c.patch(f"/schedules/{schedule['id']}", json={"propose": True, "match_days": 4}))
    # A sign-change episode (#638): three re-sent rows with the opposite sign.
    from purser import suggestions
    from purser.models import Account

    with purser.db.get_sessionmaker()() as session:
        broker = session.get(Account, uuid.UUID(str(ids[BROKER])))
        assert broker is not None
        suggestions.record_sign_change(
            session,
            account=broker,
            pairs=[
                {
                    "date": (today() - timedelta(days=n)).isoformat(),
                    "was": "-125.0000",
                    "now": "125.0000",
                    "original_id": str(uuid.uuid4()),
                    "outcome": "skipped",
                }
                for n in (3, 2, 1)
            ],
            original_hashes=[f"busy-{n}" for n in range(3)],
        )
        # A bank login that needs the person: its connection's latest sync
        # recorded a con.auth issue in the feed health block (#480, #688).
        from purser import audit
        from purser.models import Connection

        login_conn = Connection(provider="simplefin")
        session.add(login_conn)
        session.flush()
        audit.record(
            session,
            actor_token_id=None,
            action="connection.sync",
            entity_type="connection",
            entity_id=login_conn.id,
            after={
                "feed_health": {
                    "logins": {
                        "EX-LOGIN-1": {
                            "institution": "Example Credit Union",
                            "code": "con.auth",
                            "message": "Sign in again at the bank.",
                        }
                    }
                }
            },
        )
        session.commit()
    return ids


PLAN = "assets.plan"


def build_split_combination(c: TestClient, ids: dict[str, Any]) -> None:
    """A bank-connected plan account with two split entries (a paycheck's
    and a bonus check's contribution, ten days ago) and the one bank row
    that equals them: a supported combination (decision 227)."""
    from purser.models import Connection

    ids[PLAN] = _ok(
        c.post("/accounts", json={"name": "Example Plan", "type": "savings", "path": PLAN}), 201
    )["id"]
    _ok(
        c.post(
            "/categories",
            json={"name": "Salary", "type": "category_income", "path": "income.salary"},
        ),
        201,
    )
    with purser.db.get_sessionmaker()() as session:
        conn = Connection(provider="simplefin", status="active")
        session.add(conn)
        session.flush()
        session.execute(
            text("UPDATE accounts SET connection_id = :c, external_id = 'EX-PLAN' WHERE id = :a"),
            {"c": conn.id, "a": ids[PLAN]},
        )
        session.commit()
    for amount, line in (("700.00", "-100.00"), ("1400.00", "-200.00")):
        pay = _ok(
            c.post(
                "/transactions",
                json={
                    "account": CHECKING,
                    "category": "income.salary",
                    "amount": amount,
                    "date": (today() - timedelta(days=10)).isoformat(),
                    "payee": "Example Payroll",
                    "status": "posted",
                },
            ),
            201,
        )
        _ok(
            c.put(
                f"/transactions/{pay['id']}/split",
                json={
                    "lines": [
                        {
                            "category": "income.salary",
                            "amount": str(Decimal(amount) - Decimal(line)),
                        },
                        {"category": f"[{PLAN}]", "amount": line},
                    ]
                },
            )
        )
    ids["plan_row"] = _feed_row(
        PLAN, "300.00", "EXAMPLE PLAN CONTRIBUTION", days_ago=1, category="income.salary"
    )


def test_every_busy_type_shows_its_first_item_at_the_default_limit(
    world: dict[str, Any],
    admin_client: TestClient,
    migrated_engine: Engine,
    live_server: LiveServer,
) -> None:
    """Decision 148's rule, in practice (#750): with every type but split
    entries busy (fifteen) and both review account lists full, every type
    shows at least its first item at the default limit, inside the budget."""
    from purser.mcp.tools_attention import BUDGET_CHARS, DEFAULT_LIMIT, size

    build_busiest_world(admin_client, migrated_engine, world)
    _, out = _attention(live_server.url, world["reader"])
    groups = {g["key"]: g for g in out["groups"]}
    # All but split entries, which need a bank-connected account (the next
    # test adds one).
    assert list(groups) == [key for _, key, _, _ in SPEC if key != "split_entries"]
    for key in ("uncategorized", "reconciliation_adjustments"):
        assert len(groups[key]["accounts"]) == 3, key
    assert groups["uncategorized"]["account_count"] == 4
    for key, group in groups.items():
        assert group["items"], key
    assert size(out) <= BUDGET_CHARS
    # The budget binds here (later rounds are cut), yet no type went
    # without its first item.
    assert out["truncated"] is True
    assert max(len(g["items"]) for g in groups.values()) <= DEFAULT_LIMIT


def test_a_split_combination_shows_its_evidence_inside_the_budget(
    world: dict[str, Any],
    admin_client: TestClient,
    migrated_engine: Engine,
    live_server: LiveServer,
) -> None:
    """All types busy (#1186, #1188, #1457, #1884): the split entries item,
    one account with its combination's evidence, is listed inside the same
    budget, and every type that counts (problems, to decide) and every
    recommendation still shows its first item. The first round then
    can exceed the bound, so the last type, what was confirmed
    automatically, gives way and ``truncated`` says so."""
    from purser.mcp.tools_attention import BUDGET_CHARS, size

    build_busiest_world(admin_client, migrated_engine, world)
    build_split_combination(admin_client, world)
    _, out = _attention(live_server.url, world["reader"])
    groups = {g["key"]: g for g in out["groups"]}
    assert list(groups) == [key for _, key, _, _ in SPEC]
    assert size(out) <= BUDGET_CHARS and out["truncated"] is True
    for key, group in groups.items():
        if group["level"] != "done":
            assert group["items"], key
    merge_group = groups["split_entries"]
    assert (merge_group["count"], merge_group["counted"]) == (1, 1)
    (merge_item,) = merge_group["items"]
    assert merge_item["id"] == world[PLAN] and merge_item["account"] == "Example Plan"
    (combination,) = merge_item["combinations"]
    assert combination["row"]["transaction_id"] == world["plan_row"]
    assert combination["row"]["description"] == "SYNTHETIC FEED ROW"
    assert sorted(Decimal(e["amount"]) for e in combination["entries"]) == [
        Decimal("100.00"),
        Decimal("200.00"),
    ]
    assert {(e["payee"], e["days_from_row"]) for e in combination["entries"]} == {
        ("Example Payroll", -9)
    }
    assert Decimal(combination["total"]) == Decimal("300.00")
    assert Decimal(combination["difference"]) == 0 and combination["same_payee"] is True
    assert merge_item["actions"] == [
        {
            "label": "Match",
            "tool": "merge_split_entries",
            "arguments": {"account": world[PLAN]},
            "needs": ["entries", "row_ids"],
        }
    ]
    assert size(merge_item) < 1000
    # Withheld on request: no payee, description or single amount of the
    # evidence reaches the answer, and the widget's read returns them.
    _, hidden = _attention(
        live_server.url,
        world["reader"],
        kind="split_entries",
        withhold=["payee", "description", "amount"],
    )
    (lean,) = hidden["groups"][0]["items"]
    (bare,) = lean["combinations"]
    assert "amount" not in bare["row"] and "description" not in bare["row"]
    assert "total" not in bare and "difference" not in bare
    for entry in bare["entries"]:
        assert "amount" not in entry and entry["payee"].startswith("py_")
    assert lean["actions"] == merge_item["actions"]
    (details,) = _session_calls(
        live_server.url, world["reader"], [("attention_details", {"ids": [world[PLAN]]})]
    )
    (detail,) = details.structured_content["items"]
    assert detail["combinations"] == merge_item["combinations"]


def test_an_entry_no_row_fits_is_not_listed_and_get_transaction_marks_it(
    world: dict[str, Any], admin_client: TestClient, live_server: LiveServer
) -> None:
    """Decision 228: a split entry thirty days old that no bank row fits is
    history for the account's reconciliation. Needs attention never lists
    it; ``GET /merges`` and ``get_transaction`` mark it ``no_counterpart``."""
    c = admin_client
    build_split_combination(c, world)
    pay = _ok(
        c.post(
            "/transactions",
            json={
                "account": CHECKING,
                "category": "income.salary",
                "amount": "900.00",
                "date": (today() - timedelta(days=30)).isoformat(),
                "payee": "Example Payroll",
                "status": "posted",
            },
        ),
        201,
    )
    old = _ok(
        c.put(
            f"/transactions/{pay['id']}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "975.00"},
                    {"category": f"[{PLAN}]", "amount": "-75.00"},
                ]
            },
        )
    )["transaction_id"]
    (listed,) = _ok(c.get("/merges", params={"account": PLAN}))
    flags = {e["transaction_id"]: e["no_counterpart"] for e in listed["entries"]}
    assert flags.pop(old) is True and set(flags.values()) == {False}
    assert listed["reconcile_count"] == 1 and len(listed["combinations"]) == 1
    # Needs attention: the account's one combination, and nothing of the
    # old entry.
    _, out = _attention(live_server.url, world["reader"], kind="split_entries")
    (item,) = out["groups"][0]["items"]
    (combination,) = item["combinations"]
    assert old not in [e["transaction_id"] for e in combination["entries"]]
    assert "Keep" not in [a["label"] for a in item["actions"]]
    recent = combination["entries"][0]["transaction_id"]
    marked, unmarked = _session_calls(
        live_server.url,
        world["reader"],
        [
            ("get_transaction", {"transaction_id": old}),
            ("get_transaction", {"transaction_id": recent}),
        ],
    )
    (old_line,) = [x for x in marked.structured_content["split"]["lines"] if "unbacked" in x]
    assert old_line["no_counterpart"] is True
    (recent_line,) = [x for x in unmarked.structured_content["split"]["lines"] if "unbacked" in x]
    assert "no_counterpart" not in recent_line
    # Keep (unchanged) takes it off the account's list.
    _ok(c.post("/merges/keep", json={"entries": [{"transaction_id": old}]}))
    (after,) = _ok(c.get("/merges", params={"account": PLAN}))
    assert old not in [e["transaction_id"] for e in after["entries"]]
    assert after["reconcile_count"] == 0


def test_a_review_types_more_pages_every_row_of_that_type(
    world: dict[str, Any],
    admin_client: TestClient,
    migrated_engine: Engine,
    live_server: LiveServer,
) -> None:
    """The review types' more is review_batch with the type's reason and an
    offset: with many uncategorized rows newer than the adjustments, paging
    Reconciliation adjustments returns adjustments only, and paging
    Uncategorized transactions (25 a call) reaches every one of its rows."""
    build_busiest_world(admin_client, migrated_engine, world)
    for n in range(30):
        _feed_row(SAVINGS, f"-{n + 1}.10", f"Example Many Payee {n:02d}", days_ago=0)

    def page_all(key: str, reason: str) -> tuple[list[str], int]:
        _, out = _attention(live_server.url, world["reader"], kind=key, limit=1)
        (group,) = out["groups"]
        listed = [i["id"] for i in group["items"]]
        more = group["more"]
        assert more == {
            "tool": "review_batch",
            "arguments": {"limit": 25, "reason": reason, "offset": len(listed)},
        }
        arguments = dict(more["arguments"])
        while True:
            (page,) = _session_calls(
                live_server.url, world["reader"], [("review_batch", arguments)]
            )
            assert not page.is_error, page.content[0].text
            rows = page.structured_content["rows"]
            assert {r["reason"] for r in rows} <= {reason}
            listed += [r["id"] for r in rows]
            if not page.structured_content["remaining"]:
                break
            arguments["offset"] += len(rows)
        return listed, group["count"]

    adjustments, count = page_all("reconciliation_adjustments", "reconciliation_adjustment")
    assert len(adjustments) == len(set(adjustments)) == count == 3
    uncategorized, count = page_all("uncategorized", "uncategorized")
    assert len(uncategorized) == len(set(uncategorized)) == count == 34
    # The same rows, in the same order, as one unpaged read of the batch.
    every = _ok(
        admin_client.get(
            "/transactions/review-batch", params={"reason": "uncategorized", "limit": 25}
        )
    )
    assert [r["id"] for r in every["rows"]] == uncategorized[:25]
    assert every["total"] == 34 and every["remaining"] == 9
    rest = _ok(
        admin_client.get(
            "/transactions/review-batch",
            params={"reason": "uncategorized", "limit": 25, "offset": 25},
        )
    )
    assert [r["id"] for r in rest["rows"]] == uncategorized[25:] and rest["remaining"] == 0
    # Neither given: the batch as before, both reasons newest first.
    plain = _ok(admin_client.get("/transactions/review-batch", params={"limit": 25}))
    assert plain["total"] == 37 and len(plain["rows"]) == 25 and plain["remaining"] == 12
    bad = admin_client.get("/transactions/review-batch", params={"reason": "nope"})
    assert bad.status_code == 422
    (refused,) = _session_calls(
        live_server.url, world["reader"], [("review_batch", {"reason": "nope"})]
    )
    assert refused.is_error and "reason must be one of" in refused.content[0].text


def test_attention_review_page_counts_older_rows_and_keeps_the_cutoff(
    world: dict[str, Any], admin_client: TestClient
) -> None:
    recent = _feed_row(CARD, "-22.00", "Example Recent Shop", 0)
    edge = _feed_row(CARD, "-3.00", "Example Cutoff Shop", 90)
    older = _feed_row(CARD, "-4.00", "Example Older Shop", 91)
    _feed_row(SAVINGS, "-6.00", "Example Other Account", 91)
    query = {"reason": "uncategorized", "attention": "true", "limit": 2, "account": CARD}
    page = _ok(admin_client.get("/transactions/review-batch", params=query))
    assert page["total"] == 3 and page["remaining"] == 1
    assert [r["id"] for r in page["rows"]] == [recent, world["feed_row"]]
    assert page["rows"][0]["account_id"] == world[CARD]
    assert page["rows"][0]["account_name"] == "Rewards"
    assert page["rows"][0]["currency"] == "USD"
    assert page["rows"][0]["is_split"] is False
    assert page["older"]["count"] == 1
    next_page = _ok(admin_client.get("/transactions/review-batch", params={**query, "offset": 2}))
    assert next_page["remaining"] == 0
    assert [r["id"] for r in next_page["rows"]] == [edge]
    assert next_page["older"] == page["older"]
    search = _ok(
        admin_client.get("/transactions", params={"account": CARD, "q": page["older"]["q"]})
    )
    assert [r["id"] for r in search["items"]] == [older]
    legacy = _ok(admin_client.get("/transactions/review-batch", params={"account": CARD}))
    assert "older" not in legacy
    assert "is_split" not in legacy["rows"][0]


def test_a_narrowed_headline_leads_with_its_type_and_says_the_whole_picture(
    world: dict[str, Any], live_server: LiveServer
) -> None:
    """kind keeps one type; total and levels stay whole-picture, and the
    headline says which is which."""
    _, whole = _attention(live_server.url, world["reader"])
    context = "Everything together: 7 items need attention (3 problems, 4 to decide)."
    cases = {
        "uncategorized": "Uncategorized transactions (to decide): 1.",
        "late_bills": "Late bills (problems): 1.",
        "unmatched_entries": "Unmatched entries (problems): 1.",
        "category_rules": "Category rules (recommendations, not counted): 2.",
        "confirmed_automatically": "Confirmed automatically: none.",
    }
    for kind, lead in cases.items():
        text, out = _attention(live_server.url, world["reader"], kind=kind)
        assert text == f"{lead} {context}", kind
        assert (out["total"], out["levels"]) == (whole["total"], whole["levels"])
        assert [g["key"] for g in out["groups"]] in ([kind], [])


def test_narrowed_headline_words() -> None:
    from purser.mcp.tools_attention import headline

    picture = {
        "total": 0,
        "levels": [],
        "groups": [
            {
                "key": "uncategorized",
                "title": "Uncategorized transactions",
                "level": "decide",
                "count": 371,
                "counted": 0,
                "days": 90,
            }
        ],
    }
    assert headline(picture, kind="uncategorized", title="Uncategorized transactions") == (
        "Uncategorized transactions (to decide): 371, 0 of them in the last 90 days. "
        "Everything together: nothing needs a decision."
    )
    picture["groups"] = [
        {
            "key": "confirmed_automatically",
            "title": "Confirmed automatically",
            "level": "done",
            "count": 2,
            "counted": 0,
        }
    ]
    assert headline(picture, kind="confirmed_automatically", title="x") == (
        "Confirmed automatically (done for you, not counted): 2 in the last 7 days. "
        "Everything together: nothing needs a decision."
    )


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


def test_fit_groups_pages_a_merged_type_from_the_last_listed_item() -> None:
    """A type of several kinds: when the budget cuts its items, more names
    the kind the cut falls in, from the offset where its listed items end."""
    from purser.mcp.tools_attention import fit_groups

    items = [{"id": f"a{i}" * 60, "kind": "a"} for i in range(3)] + [
        {"id": f"b{i}" * 60, "kind": "b"} for i in range(2)
    ]
    group = {
        "key": "t",
        "title": "t",
        "count": 5,
        "url": "u",
        "items": items,
        "kinds": {"a": 3, "b": 2},
        "more": {"tool": "list_suggestions", "arguments": {"kind": "b", "offset": 2}},
    }
    seen = set()
    for budget in range(300, 1600, 4):
        (fitted,) = fit_groups([group], {"total": 5}, budget=budget)["groups"]
        n = len(fitted["items"])
        seen.add(n)
        assert fitted["items"] == items[:n]
        if n == 5:
            assert "more" not in fitted
            continue
        kind, offset = ("a", n) if n < 3 else ("b", n - 3)
        assert fitted["more"] == {
            "tool": "list_suggestions",
            "arguments": {"kind": kind, "sort": "oldest", "offset": offset},
        }
    assert {1, 2, 3, 4, 5} <= seen  # the cut fell inside each kind and between them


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
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, timeout=MCP_HTTP_TIMEOUT
            ) as http,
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
        late = [i for key, i in by_id.values() if key in ("late_bills", "unmatched_entries")]
        assert {got[i["id"]].get("payee") for i in late} == {LATE_PAYEE, ONE_OFF_PAYEE}
        match = next(i for _, i in by_id.values() if i.get("kind") == "match")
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


# --------------------------------------------------------------------------
# Stale prices (#1457, decision 399)
# --------------------------------------------------------------------------


def _stale_group(account: str | None = None) -> dict[str, Any] | None:
    with purser.db.get_sessionmaker()() as session:
        picture = attention.picture(session, account_ref=account, kind="stale_prices")
    return picture["groups"][0] if picture["groups"] else None


def _price_on(c: TestClient, symbol: str, close: str, days_ago: int) -> None:
    _ok(
        c.post(
            "/prices",
            json={
                "symbol": symbol,
                "date": (today() - timedelta(days=days_ago)).isoformat(),
                "close": close,
            },
        )
    )


def test_a_holding_priced_by_hand_long_ago_is_a_recommendation_until_a_newer_price(
    admin_client: TestClient,
) -> None:
    """The issue's acceptance: a fund priced by hand beyond the staleness
    threshold (7 days by default) is one uncounted item for its account,
    naming the symbol, the price's date and the value at that price; a
    newer price removes it. A fund priced inside the threshold is not
    named."""
    c = admin_client
    account = _ok(
        c.post("/accounts", json={"name": "Plan Funds", "type": "brokerage", "path": HELD}), 201
    )["id"]
    _ok(c.patch(f"/accounts/{account}", json={"holdings_source": "manual"}))
    for symbol in (STALE_SYMBOL, "EXFRESH"):
        _ok(
            c.post(
                f"/accounts/{account}/positions",
                json={
                    "symbol": symbol,
                    "quantity": "4",
                    "cost_basis": "100.00",
                    "as_of": (today() - timedelta(days=60)).isoformat(),
                },
            ),
            201,
        )
    _price_on(c, STALE_SYMBOL, "30.00", days_ago=8)
    _price_on(c, "EXFRESH", "20.00", days_ago=7)

    summary = _summary(c)
    (stale_type,) = [t for t in summary["types"] if t["key"] == "stale_prices"]
    assert (stale_type["level"], stale_type["count"], stale_type["counted"]) == (
        "recommended",
        1,
        0,
    )
    assert summary["counted"] == 0
    group = _stale_group()
    assert group is not None
    (item,) = group["items"]
    assert item["id"] == account and item["account"] == "Plan Funds"
    assert item["holdings"] == [
        {
            "symbol": STALE_SYMBOL,
            "price_as_of": (today() - timedelta(days=8)).isoformat(),
            "value": "120.0000",
        }
    ]
    assert item["url"].endswith(f"/?attention=holdings&account={account}")
    assert item["actions"] == [
        {
            "label": "Record price",
            "tool": "record_price",
            "arguments": {"symbol": STALE_SYMBOL},
            "needs": ["date", "close"],
        }
    ]
    # The holdings summary says the same of the line.
    lines = _ok(c.get(f"/accounts/{account}/holdings/summary"))["lines"]
    assert [line["symbol"] for line in lines if line["stale_price"]] == [STALE_SYMBOL]

    _price_on(c, STALE_SYMBOL, "31.00", days_ago=0)
    assert _stale_group() is None
    assert next(t for t in _summary(c)["types"] if t["key"] == "stale_prices")["count"] == 0


def test_a_feed_fund_valued_from_an_old_close_is_named_and_the_account_narrows(
    admin_client: TestClient, db_session: Any
) -> None:
    """A feed holding the bank values at 0 (a plan-only fund) is valued
    from the newest close recorded for it (decision 92): an old one is a
    stale price too. Several stale lines are one item whose Record price
    asks for the symbol; ``account`` narrows the type to that account."""
    from purser.models import HoldingsSnapshot

    c = admin_client
    feed = _ok(
        c.post("/accounts", json={"name": "Workplace Plan", "type": "brokerage", "path": BROKER}),
        201,
    )["id"]
    _ok(c.post("/accounts", json={"name": "Everyday", "type": "checking", "path": CHECKING}), 201)
    for symbol in ("EXPLANA", "EXPLANB"):
        db_session.add(
            HoldingsSnapshot(
                account_id=uuid.UUID(feed),
                as_of=today() - timedelta(days=1),
                symbol=symbol,
                quantity=Decimal("10"),
                market_value=Decimal("0"),
            )
        )
    db_session.commit()
    _price_on(c, "EXPLANA", "12.00", days_ago=30)
    _price_on(c, "EXPLANB", "15.00", days_ago=20)

    group = _stale_group()
    assert group is not None
    (item,) = group["items"]
    assert item["id"] == feed
    assert [(h["symbol"], h["value"]) for h in item["holdings"]] == [
        ("EXPLANB", "150.0000"),
        ("EXPLANA", "120.0000"),
    ]
    (action,) = item["actions"]
    assert (action["arguments"], action["needs"]) == ({}, ["symbol", "date", "close"])
    assert _stale_group(BROKER) is not None
    assert _stale_group(CHECKING) is None
    assert (
        next(t for t in _summary(c, account=CHECKING)["types"] if t["key"] == "stale_prices")[
            "count"
        ]
        == 0
    )

    _price_on(c, "EXPLANA", "12.50", days_ago=1)
    _price_on(c, "EXPLANB", "15.50", days_ago=1)
    assert _stale_group() is None


def test_the_stale_count_agrees_with_the_holdings_summary_row_by_row(
    admin_client: TestClient, db_session: Any
) -> None:
    """The count is one statement (no holdings summary is built for it), so
    it follows the summary's rule row by row: a hand-tracked row of no
    shares (a sold-out position's tombstone) and a feed row with no close
    at all (unpriced) are not stale; a feed row valued from an old close
    is. Each time the summary's count is the picture's items."""
    from purser.models import HoldingsSnapshot

    c = admin_client
    manual = _ok(
        c.post("/accounts", json={"name": "Held Funds", "type": "brokerage", "path": HELD}),
        201,
    )["id"]
    _ok(c.patch(f"/accounts/{manual}", json={"holdings_source": "manual"}))
    feed = _ok(
        c.post("/accounts", json={"name": "Workplace Plan", "type": "brokerage", "path": BROKER}),
        201,
    )["id"]
    # A hand-tracked position, then its newest row made a sold-out
    # tombstone carrying an old price.
    _ok(
        c.post(
            f"/accounts/{manual}/positions",
            json={
                "symbol": "EXSOLD",
                "quantity": "2",
                "as_of": (today() - timedelta(days=60)).isoformat(),
            },
        ),
        201,
    )
    db_session.execute(
        text(
            "UPDATE holdings_snapshots SET quantity = 0, market_value = 0, price = 10, "
            "price_as_of = :old WHERE account_id = :a AND as_of = "
            "(SELECT max(as_of) FROM holdings_snapshots WHERE account_id = :a)"
        ),
        {"a": manual, "old": today() - timedelta(days=90)},
    )
    db_session.add(
        HoldingsSnapshot(
            account_id=uuid.UUID(feed),
            as_of=today() - timedelta(days=1),
            symbol="EXNOCLOSE",
            quantity=Decimal("3"),
            market_value=Decimal("0"),
        )
    )
    db_session.commit()

    def agree() -> tuple[int, dict[str, bool]]:
        count = next(t for t in _summary(c)["types"] if t["key"] == "stale_prices")["count"]
        group = _stale_group()
        assert count == (len(group["items"]) if group else 0)
        lines = {
            line["symbol"]: line["stale_price"]
            for account in (manual, feed)
            for line in _ok(c.get(f"/accounts/{account}/holdings/summary"))["lines"]
        }
        return int(count), lines

    count, lines = agree()
    assert count == 0
    assert "EXSOLD" not in lines and lines["EXNOCLOSE"] is False
    _price_on(c, "EXNOCLOSE", "4.00", days_ago=30)
    count, lines = agree()
    assert count == 1 and lines["EXNOCLOSE"] is True
    assert _stale_group()["items"][0]["id"] == feed  # type: ignore[index]
