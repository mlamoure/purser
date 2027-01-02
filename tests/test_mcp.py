"""MCP server: real client sessions over streamable HTTP, scoped tokens,
token-budgeted responses."""

import asyncio
import json
import re
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select

from tests.conftest import MCP_HTTP_TIMEOUT, today
from tests.revision_rows import live_revision_id

# A fixed past day for rows whose date only orders them (#262: never let a
# seed depend on where today falls in the month).
SPLIT_DAY = date(2026, 7, 15)

# Every tool the MCP server exposes, pinned by equality in
# test_full_toolset_exposed. A tool group that stops being imported by
# purser/mcp/server.py un-registers silently otherwise (issue #90) — the same
# contract tests/test_scheduler.py keeps for scheduled jobs. Adding a tool
# means adding it here.
EXPECTED_TOOLS = {
    "set_loan_terms",
    "record_rate_change",
    "loan_payoff",
    "account_equity",
    "list_agent_requests",
    "claim_agent_request",
    "post_agent_activity",
    "answer_agent_request",
    "release_agent_request",
    "agent_request_changes",
    # resources (the purser:// series as a tool, #354)
    "read_series",
    # tools_skills (agent skills for clients without the Skills extension, #723)
    "read_skill",
    # tools_read
    "describe",
    "list_accounts",
    "feed_status",
    "account_balance",
    "card_statement_cycle",
    "search_transactions",
    "get_transaction",
    "get_transaction_history",
    "list_categories",
    "list_schedules",
    "get_schedule_history",
    "preview_schedule_payments",
    "list_unmatched",
    "search_docs",
    "present",
    # tools_analytics
    "spending_summary",
    "net_worth",
    "balance_history",
    "forecast_balance",
    "list_recurring",
    "whats_new",
    # tools_budgets (#706)
    "list_budgets",
    "budget_status",
    "suggest_budget",
    "save_budget",
    # tools_attention (#719)
    "needs_attention",
    "dismiss_recommendation",
    "attention_details",
    # tools_assets (#566)
    "record_value_change",
    "reverse_value_change",
    "dispose_asset",
    # tools_holdings (#390)
    "list_holdings",
    "investment_performance",
    "asset_mix",
    "record_position",
    "record_price",
    "set_symbol_settings",
    "set_target_mix",
    "record_sale",
    "record_buy",
    "record_split",
    "record_position_events",
    "reverse_position_event",
    "reopen_position",
    # tools_lots (#393)
    "list_lots",
    "list_awards",
    "realized_gains",
    "tax_summary",
    "sell_estimate",
    "upsert_lots",
    "upsert_awards",
    "record_vest",
    "record_transfer_out",
    "void_lot",
    "void_closed_lot",
    "correct_lot_basis",
    "update_award",
    "update_award_vest",
    # tools_review
    "review_batch",
    "accept_reconciliation_adjustment",
    "recategorize_with_ai",
    "categorize_transactions",
    # tools_rules
    "list_rules",
    "find_payees",
    "correct_payee_display_name",
    "preview_rule",
    "preview_link_rule",
    "propose_rule",
    # tools_suggestions
    "list_suggestions",
    "decide_suggestion",
    "detect_schedules",
    # tools_write
    "create_transaction",
    "update_transaction",
    "create_schedule",
    "update_schedule",
    "end_schedule",
    "enter_instance",
    "skip_instance",
    "override_instance",
    "reset_instance",
    "record_statement_balance",
    "get_schedule_occurrence",
    "update_occurrence_certainty",
    # tools_expected (#1188)
    "payment_candidates",
    "settle_expected",
    "reschedule_expected",
    "remind_tomorrow",
    "match",
    "confirm_transfer",
    "split_transaction",
    "unsplit_transaction",
    "merge_split_entries",
    "unmerge",
    "keep_split_entries",
    "void_transaction",
    "set_memo",
    "create_tag",
    "list_tags",
    "set_tags",
    "mark_cleared",
    "reconcile_account",
    "set_starting_balance",
    "update_account",
    "reopen_account",
    "map_feed_accounts",
    "disconnect_bank_feed",
    "trigger_sync",
    "refetch_feed",
}


class LiveServer:
    """create_app() served for real — the MCP client needs actual HTTP."""

    def __init__(self) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = int(s.getsockname()[1])
        self.url = f"http://127.0.0.1:{self.port}"
        from purser.api.app import create_app

        config = uvicorn.Config(create_app(), host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        deadline = time.time() + 15
        while not self._server.started:
            if time.time() > deadline:
                raise RuntimeError("server failed to start")
            time.sleep(0.05)

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_invalid_utf8_authorization(live_server: LiveServer, path: str) -> None:
    resp = httpx2.post(live_server.url + path, headers=[(b"authorization", b"Bearer \xff")])
    assert resp.status_code == 401
    assert resp.json() == {"error": "invalid or missing bearer token"}


@pytest.fixture
def seeded_tokens(admin_client: TestClient, migrated_engine: Engine) -> dict[str, str]:
    """Admin session seeds data; returns bearer tokens by scope profile."""
    admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    admin_client.post(
        "/categories",
        json={"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
    )
    admin_client.post(
        "/categories",
        json={
            "name": "Restaurants",
            "type": "category_expense",
            "path": "expenses.dining.restaurants",
        },
    )
    admin_client.post(
        "/categories",
        json={"name": "Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    # Restaurant spending across three months + groceries noise.
    for months_back, amount in [(2, "-120.00"), (1, "-180.00"), (0, "-95.00")]:
        on = (today().replace(day=15) - timedelta(days=30 * months_back)).isoformat()
        admin_client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.dining.restaurants",
                "amount": amount,
                "date": on,
                "payee": "Various Restaurants",
                "status": "posted",
            },
        )
    admin_client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "amount": "-300.00",
            "date": today().isoformat(),
            "status": "posted",
        },
    )
    tokens = {}
    for name, scopes in [
        ("reader", ["read"]),
        ("proposer", ["write"]),
        ("agent", ["read", "write"]),
        ("operator", ["read", "write"]),
    ]:
        resp = admin_client.post("/tokens", json={"name": name, "scopes": scopes})
        tokens[name] = resp.json()["token"]
    return tokens


def _mcp_call(url: str, token: str, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
    """Run a real MCP client session and return structured results."""

    async def run() -> list[Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        results = []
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
                if result.is_error:
                    results.append({"error": result.content[0].text})  # type: ignore[union-attr]
                elif result.structured_content is not None:
                    results.append(result.structured_content)
                else:
                    results.append(json.loads(result.content[0].text))  # type: ignore[union-attr]
        return results

    return asyncio.run(run())


def _mcp_list_tools(url: str, token: str) -> list[str]:
    async def run() -> list[str]:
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
            return [t.name for t in tools.tools]

    return asyncio.run(run())


class TestScopeDecorator:
    """Deny-by-default MCP tool auth (issue #188).

    Before this, every tool hand-rolled `_require(security.can_read, "read")`
    inside its session closure. Omitting that line registered a tool that
    served any authenticated principal, with no test and no type error to
    catch it. The scope is now declared on the decorator and enforced there.
    """

    def test_a_tool_cannot_register_without_declaring_a_scope(self) -> None:
        from purser.mcp._registry import audited_tool
        from purser.privacy import NOTHING

        with pytest.raises(TypeError, match="scope"):
            audited_tool(kind="read", entity="system", emits=NOTHING)  # type: ignore[call-arg]

    def test_an_unknown_scope_fails_at_import_not_at_call_time(self) -> None:
        from purser.mcp._registry import audited_tool
        from purser.privacy import NOTHING

        with pytest.raises(ValueError, match="unknown scope"):
            audited_tool(kind="read", entity="system", scope="reed", emits=NOTHING)

    def test_a_tool_cannot_register_without_declaring_what_it_emits(self) -> None:
        """#437: minimal disclosure is structural like scope — a tool that
        does not say what privatizable fields it emits does not register."""
        from purser.mcp._registry import audited_tool

        with pytest.raises(TypeError, match="emits"):
            audited_tool(kind="read", entity="system", scope="read")  # type: ignore[call-arg]


def _mcp_raw_call(url: str, token: str, tool: str, args: dict[str, Any]) -> Any:
    """One tool call returning the raw CallToolResult, content blocks included."""

    async def run() -> Any:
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
            return await session.call_tool(tool, args)

    return asyncio.run(run())


class TestEmptyListContent:
    """Issue #391: FastMCP sent an empty list as zero content blocks, and
    ContextForge — which rebuilds a result from its content blocks — then
    dropped structuredContent too, so a validating client failed exactly
    when the answer was "none". Every result now carries a text block."""

    def test_an_empty_list_gets_a_text_block_and_keeps_its_structured_shape(self) -> None:
        from purser.mcp._registry import _ensure_text_block

        result = _ensure_text_block([])
        assert [block.text for block in result.content] == ["[]"]
        assert result.structured_content == {"result": []}

    def test_a_non_empty_list_is_left_to_fastmcp(self) -> None:
        from purser.mcp._registry import _ensure_text_block

        rows = [{"symbol": "TEST"}]
        assert _ensure_text_block(rows) is rows

    def test_a_three_tier_result_with_a_headline_is_unchanged(self) -> None:
        from mcp.types import CallToolResult, TextContent

        from purser.mcp._registry import _ensure_text_block

        result = CallToolResult(
            content=[TextContent(type="text", text="Headline.")],
            structuredContent={"total": "1.00"},
        )
        assert _ensure_text_block(result) is result

    def test_structured_content_without_any_block_gets_its_json_as_text(self) -> None:
        from mcp.types import CallToolResult

        from purser.mcp._registry import _ensure_text_block

        result = _ensure_text_block(CallToolResult(content=[], structuredContent={"items": []}))
        assert [json.loads(block.text) for block in result.content] == [{"items": []}]
        assert result.structured_content == {"items": []}

    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            ("list_unmatched", {"direction": "expected"}),  # no expected rows
            ("list_schedules", {"status": "ended"}),  # no schedules at all
        ],
    )
    def test_empty_bare_list_tools_answer_with_a_text_block(
        self,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        tool: str,
        args: dict[str, Any],
    ) -> None:
        result = _mcp_raw_call(live_server.url, seeded_tokens["reader"], tool, args)
        assert not result.is_error
        assert [block.text for block in result.content] == ["[]"]  # type: ignore[union-attr]
        assert result.structured_content == {"result": []}

    def test_an_empty_three_tier_list_holdings_keeps_its_headline(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """list_holdings answers in three tiers (#390), so with no brokerage
        account it is not a bare list: its text block is the headline, beside
        the structured accounts/totals, and _ensure_text_block leaves it be."""
        result = _mcp_raw_call(live_server.url, seeded_tokens["reader"], "list_holdings", {})
        assert not result.is_error
        assert [block.text for block in result.content] == [  # type: ignore[union-attr]
            "No open brokerage accounts."
        ]
        assert result.structured_content == {
            "accounts": [],
            "totals": {"market_value": "0.00"},
            "truncated": False,
        }

    def test_a_non_empty_bare_list_tool_answers_as_before(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        result = _mcp_raw_call(live_server.url, seeded_tokens["reader"], "list_accounts", {})
        assert len(result.content) == 1
        rows = result.structured_content["result"]
        assert rows, "the fixture seeds a checking account"
        assert json.loads(result.content[0].text) == rows  # type: ignore[union-attr]


class TestMcpServer:
    def test_full_toolset_exposed(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """The complete toolset, pinned by EQUALITY (issue #90).

        This was a subset assertion over a hand-maintained list that had
        drifted to 18 of the 22 registered tools — so it could not have caught
        the failure it exists for: a tool module that stops being imported by
        purser/mcp/server.py silently un-registers its whole group.
        """
        tools = _mcp_list_tools(live_server.url, seeded_tokens["reader"])
        assert set(tools) == EXPECTED_TOOLS

    def test_bank_feed_tools_explain_and_confirm_disconnection(
        self,
        admin_client: TestClient,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
    ) -> None:
        from purser import db
        from purser import ledger as ledger_service
        from purser.models import Connection

        account = "assets.checking"
        with db.get_sessionmaker()() as session:
            target = ledger_service.resolve_account(session, account)
            connection = Connection(provider="simplefin", status="active")
            session.add(connection)
            session.flush()
            target.connection_id = connection.id
            target.external_id = "synthetic-checking"
            session.commit()
        status, refused = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [
                ("feed_status", {"account": account}),
                ("disconnect_bank_feed", {"account": account, "confirm": True}),
            ],
        )
        assert status["state"] == "sync_problem" and status["cause"] == "unverified"
        assert "synthetic-checking" not in str(status)
        assert "admin" in refused["error"].lower()

        response = admin_client.post("/tokens", json={"name": "bank review", "scopes": ["admin"]})
        assert response.status_code == 201
        token = response.json()["token"]
        before, disconnected, repeated, after = _mcp_call(
            live_server.url,
            token,
            [
                ("disconnect_bank_feed", {"account": account}),
                ("disconnect_bank_feed", {"account": account, "confirm": True}),
                ("disconnect_bank_feed", {"account": account, "confirm": True}),
                ("feed_status", {"account": account}),
            ],
        )
        assert "confirm" in before["error"].lower()
        assert disconnected == repeated
        assert disconnected["state"] == after["state"] == "manual"
        assert admin_client.get("/transactions", params={"account": account}).json()["total"] == 4

    def test_bad_token_rejected(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        with pytest.raises((RuntimeError, ExceptionGroup)):
            _mcp_list_tools(live_server.url, "purser_not_a_real_token")

    def test_reconcile_account_round_trip_and_live_check(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """reconcile_account over MCP (#268): dry run == commit, an idempotent
        retry, list_accounts' live check, and a backdated write that turns the
        retry into an error carrying the difference. It uses its own account
        and past dates, so the fixture's day-of-month seeding cannot reach it
        (#262)."""
        opened, statement = today() - timedelta(days=20), today() - timedelta(days=10)
        assert (
            client.post(
                "/accounts", json={"name": "Wallet", "type": "cash", "path": "assets.wallet"}
            ).status_code
            == 201
        )

        def post(amount: str, on: str) -> None:
            resp = client.post(
                "/transactions",
                json={
                    "account": "assets.wallet",
                    "category": "expenses.groceries",
                    "amount": amount,
                    "date": on,
                    "status": "posted",
                },
            )
            assert resp.status_code == 201, resp.text

        post("40.00", opened.isoformat())
        args = {
            "account": "assets.wallet",
            "as_of": statement.isoformat(),
            "statement_balance": "45.00",
        }
        dry, done, retry, listing = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("reconcile_account", {**args, "dry_run": True}),
                ("reconcile_account", args),
                ("reconcile_account", args),
                ("list_accounts", {"include_balances": False}),
            ],
        )
        assert "error" not in done, done
        computed = ("as_of", "basis", "target_balance", "ledger_balance", "adjustment", "category")
        assert {k: dry[k] for k in computed} == {k: done[k] for k in computed}
        assert dry["dry_run"] is True and dry["reconciliation_id"] is None
        assert done["adjustment"] == "5.0000" and done["adjustment_tx_id"]
        assert done["ledger_balance"] == "40.0000" and done["balance_today"] == "45.0000"
        assert done["last_reconciled_on"] == statement.isoformat()
        assert "created" not in done and "reconciled_through" not in done
        # A retry posts nothing (decision 215).
        assert retry["adjustment"] == "0.0000" and retry["adjustment_tx_id"] is None
        wallet = next(a for a in listing["result"] if a["path"] == "assets.wallet")
        assert wallet["last_reconciled_on"] == statement.isoformat()
        assert "reconciliation" not in wallet
        checking = next(a for a in listing["result"] if a["path"] == "assets.checking")
        assert "last_reconciled_on" not in checking  # absent, not null (token budget)

        # A backdated row: the same statement again posts what that takes.
        post("2.00", (statement - timedelta(days=1)).isoformat())
        (moved,) = _mcp_call(
            live_server.url, seeded_tokens["operator"], [("reconcile_account", args)]
        )
        assert "error" not in moved and moved["adjustment"] == "-2.0000"

    def test_reconcile_account_requires_write_scope(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        args = {
            "account": "assets.checking",
            "as_of": (today() - timedelta(days=1)).isoformat(),
            "statement_balance": "1.00",
            "dry_run": True,
        }
        for profile in ("reader",):
            (denied,) = _mcp_call(
                live_server.url, seeded_tokens[profile], [("reconcile_account", args)]
            )
            assert "error" in denied and "requires scope: write" in denied["error"], denied

    def test_update_account_renames_and_keeps_the_path(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#353: an agent can rename a real account. Only the display name,
        description, hidden and favorite (#1580) flags change; the path, which outside
        integrations map accounts by, stays exactly where it was."""
        (account,) = [a for a in client.get("/accounts").json() if a["path"] == "assets.checking"]
        renamed, favored, listing, shown, described, plain = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "update_account",
                    {
                        "account": "assets.checking",
                        "name": "  Everyday Checking  ",
                        "description": "Joint account",
                        "hidden": True,
                    },
                ),
                ("update_account", {"account": "assets.checking", "favorite": True}),
                ("list_accounts", {"include_balances": False}),
                ("update_account", {"account": account["id"], "hidden": False}),
                ("describe", {}),
                ("update_account", {"account": account["id"], "favorite": False}),
            ],
        )
        assert renamed == {
            "id": account["id"],
            "path": "assets.checking",
            "name": "Everyday Checking",
            "type": "checking",
            "hidden": True,
            "favorite": False,
            "min_balance": None,
            "transfer_alert": account["transfer_alert"],
        }
        assert favored == {**renamed, "favorite": True}
        (listed,) = [a for a in listing["result"] if a["id"] == account["id"]]
        assert (listed["path"], listed["name"], listed["hidden"], listed["favorite"]) == (
            "assets.checking",
            "Everyday Checking",
            True,
            True,
        )
        assert {a["path"]: a["favorite"] for a in listing["result"] if a["favorite"]} == {
            "assets.checking": True
        }
        # A UUID reference works too, and only the field sent changes.
        assert shown == {**favored, "hidden": False}
        assert [a["path"] for a in described["accounts"] if a["favorite"]] == ["assets.checking"]
        assert plain == {**shown, "favorite": False}
        stored = client.get(f"/accounts/{account['id']}").json()
        assert (stored["path"], stored["name"], stored["description"]) == (
            "assets.checking",
            "Everyday Checking",
            "Joint account",
        )
        # Audited twice, like every MCP write: the change row and the call row.
        changes = client.get("/audit", params={"action": "account.update"}).json()["items"]
        # Newest first: the favorite was set in the change after the first.
        first, starred = changes[-1], changes[-2]
        assert first["before_after"]["after"]["hidden_at"] is not None
        assert first["before_after"]["before"]["favorite_at"] is None
        assert starred["before_after"]["after"]["favorite_at"] is not None
        assert first["before_after"]["before"]["name"] == "Checking"
        assert first["before_after"]["after"]["name"] == "Everyday Checking"
        calls = client.get("/audit", params={"action": "mcp.update_account"}).json()["items"]
        assert first["request_id"] in {call["request_id"] for call in calls}

    def test_reopen_account_from_a_refused_write_to_an_accepted_one(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#1714: a write to a closed account is refused in words that say how
        to go on, list_accounts and describe show the account as closed, and
        reopen_account opens it by path or UUID, as the REST route does."""
        made = client.post(
            "/accounts", json={"name": "Old Savings", "type": "savings", "path": "assets.old"}
        ).json()
        assert client.post(f"/accounts/{made['id']}/close", json={}).status_code == 200
        write = (
            "create_transaction",
            {
                "account": "assets.old",
                "category": "expenses.dining",
                "amount": "-3.00",
                "date_": today().isoformat(),
            },
        )
        refused, listing, described, reopened, accepted = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [
                write,
                ("list_accounts", {"include_balances": False}),
                ("describe", {}),
                ("reopen_account", {"account": "assets.old"}),
                write,
            ],
        )
        assert "assets.old is closed" in refused["error"], refused
        assert "reopen_account" in refused["error"], refused
        (listed,) = [a for a in listing["result"] if a["id"] == made["id"]]
        (shown,) = [a for a in described["accounts"] if a["path"] == "assets.old"]
        assert listed["closed"] is True and shown["closed"] is True
        assert reopened == {
            "id": made["id"],
            "path": "assets.old",
            "name": "Old Savings",
            "type": "savings",
            "closed": False,
        }
        assert "error" not in accepted, accepted

        # The same change row and event as the REST route, beside the call row.
        (change,) = client.get("/audit", params={"action": "account.reopen"}).json()["items"]
        assert change["entity_id"] == made["id"]
        assert change["before_after"]["before"]["closed_at"] is not None
        assert change["before_after"]["after"] == {"closed_at": None}
        calls = client.get("/audit", params={"action": "mcp.reopen_account"}).json()["items"]
        assert change["request_id"] in {call["request_id"] for call in calls}
        from purser import db
        from purser.models import Event

        with db.get_sessionmaker()() as session:
            event = session.execute(
                select(Event).where(
                    Event.type == "account.reopened", Event.entity_id == uuid.UUID(made["id"])
                )
            ).scalar_one()
            assert event.payload == {"path": "assets.old"}

    def test_a_posted_row_on_a_closed_account_is_edited_without_reopening(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """What reopen_account's description says about update_transaction."""
        made = client.post(
            "/accounts", json={"name": "Old Savings", "type": "savings", "path": "assets.old"}
        ).json()
        row = client.post(
            "/transactions",
            json={
                "account": "assets.old",
                "category": "expenses.dining",
                "amount": "-3.00",
                "date": today().isoformat(),
                "status": "posted",
            },
        ).json()
        closed = client.post(
            f"/accounts/{made['id']}/close", json={"adjustment_category": "expenses.adjustments"}
        )
        assert closed.status_code == 200, closed.text
        (edited,) = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [
                (
                    "update_transaction",
                    {"transaction_id": row["id"], "category": "expenses.groceries"},
                )
            ],
        )
        assert "error" not in edited, edited
        assert client.get(f"/accounts/{made['id']}").json()["closed_at"] is not None

    def test_reopen_account_refusals(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """Write scope, and only a closed real account reopens."""
        made = client.post(
            "/accounts", json={"name": "Old Savings", "type": "savings", "path": "assets.old"}
        ).json()
        assert client.post(f"/accounts/{made['id']}/close", json={}).status_code == 200
        (denied,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("reopen_account", {"account": "assets.old"})],
        )
        assert "requires scope: write" in denied["error"], denied
        assert client.get(f"/accounts/{made['id']}").json()["closed_at"] is not None

        by_id, again, category, unknown = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("reopen_account", {"account": made["id"]}),
                ("reopen_account", {"account": "assets.old"}),
                ("reopen_account", {"account": "expenses.dining"}),
                ("reopen_account", {"account": "assets.nothing_here"}),
            ],
        )
        assert by_id["closed"] is False
        assert "assets.old is not closed" in again["error"]
        assert "is a category" in category["error"]
        assert "assets.nothing_here" in unknown["error"]

    def test_reopen_account_admits_and_records_what_the_rest_route_does(
        self,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        client: TestClient,
    ) -> None:
        """#1714: the same six callers, side by side. A read token is refused;
        a write token reopens, a member's and one without read too (the route
        asks for no role); a disabled person's token gets in nowhere (#1711)."""
        from purser import db
        from purser.admin import service
        from purser.models import AuditLog, Event, User
        from tests.people import add_person

        person = {"password": "member-horse-battery"}
        member = add_person(email="member@example.com", **person)
        leaver = add_person(email="leaver@example.com", **person)

        def mint(user_id: uuid.UUID, *scopes: str) -> str:
            with db.get_sessionmaker()() as session:
                _, raw = service.create_token(
                    session,
                    user=session.get_one(User, user_id),
                    name="my-agent",
                    scopes=list(scopes),
                    actor_token_id=None,
                )
                session.commit()
                return raw

        callers = {
            "read": seeded_tokens["reader"],
            "write only": seeded_tokens["proposer"],
            "read and write": seeded_tokens["agent"],
            "a member's read": mint(member, "read"),
            "a member's write": mint(member, "read", "write"),
            "a disabled person's": mint(leaver, "read", "write"),
        }
        with db.get_sessionmaker()() as session:
            session.get_one(User, leaver).disabled_at = datetime.now(UTC)
            session.commit()
        made = client.post(
            "/accounts", json={"name": "Old Savings", "type": "savings", "path": "assets.old"}
        ).json()
        anonymous = TestClient(client.app)

        def reopened_by_rest(raw: str) -> bool:
            resp = anonymous.post(
                f"/accounts/{made['id']}/reopen", headers={"Authorization": f"Bearer {raw}"}
            )
            assert resp.status_code in (200, 401, 403), resp.text
            return bool(resp.status_code == 200)

        def reopened_by_mcp(raw: str) -> bool:
            resp = httpx2.post(
                f"{live_server.url}/mcp/",
                headers={
                    "Authorization": f"Bearer {raw}",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
                timeout=MCP_HTTP_TIMEOUT,
            )
            if resp.status_code == 401:
                return False
            assert resp.status_code == 200, resp.text
            (out,) = _mcp_call(live_server.url, raw, [("reopen_account", {"account": made["id"]})])
            if "error" in out:
                assert "requires scope: write" in out["error"], out
            return "error" not in out

        def recorded() -> tuple[list[Any], list[Any]]:
            """The change rows and events since the last look, without what
            names the call: ids, times and the acting token."""
            with db.get_sessionmaker()() as session:
                changes = [
                    (
                        row.entity_type,
                        row.entity_id,
                        sorted(row.before_after["before"]),
                        row.before_after["after"],
                    )
                    for row in session.execute(
                        select(AuditLog).where(AuditLog.action == "account.reopen")
                    ).scalars()
                ]
                events = [
                    (row.entity_type, row.entity_id, row.payload)
                    for row in session.execute(
                        select(Event).where(Event.type == "account.reopened")
                    ).scalars()
                ]
            return changes, events

        admitted: dict[str, tuple[bool, bool]] = {}
        for who, raw in callers.items():
            answers, left = [], []
            for reopen in (reopened_by_rest, reopened_by_mcp):
                assert client.post(f"/accounts/{made['id']}/close", json={}).status_code == 200
                changes, events = recorded()
                answers.append(reopen(raw))
                is_open = client.get(f"/accounts/{made['id']}").json()["closed_at"] is None
                assert is_open is answers[-1], who
                after_changes, after_events = recorded()
                assert len(after_changes) - len(changes) == int(is_open)
                assert len(after_events) - len(events) == int(is_open)
                left.append((after_changes[len(changes) :], after_events[len(events) :]))
                if not is_open:
                    assert client.post(f"/accounts/{made['id']}/reopen").status_code == 200
            assert left[0] == left[1], who
            admitted[who] = (answers[0], answers[1])
        assert admitted == {
            "read": (False, False),
            "write only": (True, True),
            "read and write": (True, True),
            "a member's read": (False, False),
            "a member's write": (True, True),
            "a disabled person's": (False, False),
        }

    def test_figures_are_right_at_once_after_reopen_account(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#1714: the REST route stores the net-worth days again after its
        commit; no MCP write does. The days reopening changes are still stored
        without the holdings, and every read answers them with."""
        from purser import db, networth
        from purser.models import NetWorthDaily

        def day(ago: int) -> str:
            return (today() - timedelta(days=ago)).isoformat()

        broker = client.post(
            "/accounts", json={"name": "Old Broker", "type": "brokerage", "path": "assets.broker"}
        ).json()["id"]
        assert client.patch(f"/accounts/{broker}", json={"holdings_source": "manual"}).is_success
        assert client.post(
            "/prices", json={"symbol": "SYNT", "date": day(30), "close": "50"}
        ).is_success
        assert client.post(
            f"/accounts/{broker}/positions",
            json={"symbol": "SYNT", "quantity": "10", "as_of": day(20)},
        ).is_success
        closed = client.post(f"/accounts/{broker}/close", json={"as_of": day(5)})
        assert closed.status_code == 200, closed.text
        networth.consume_watermark()

        reads: list[tuple[str, dict[str, Any]]] = [
            ("net_worth", {}),
            ("net_worth", {"as_of": day(3)}),
            ("account_balance", {"account": "assets.broker"}),
            ("list_holdings", {"account": "assets.broker"}),
            ("net_worth", {"period": "90d"}),
        ]
        calls = [*reads, ("reopen_account", {"account": "assets.broker"}), *reads]
        out = _mcp_call(live_server.url, seeded_tokens["agent"], calls)
        before, reopened, after = out[:5], out[5], out[6:]
        assert reopened["closed"] is False

        def stored() -> dict[Any, Decimal]:
            with db.get_sessionmaker()() as session:
                rows = session.execute(select(NetWorthDaily)).scalars()
                return {row.as_of: Decimal(row.net_worth) for row in rows}

        worth = Decimal("500")
        stale = stored()  # nothing stored the days again
        for i in (0, 1):
            assert Decimal(after[i]["net_worth"]) - Decimal(before[i]["net_worth"]) == worth
        assert Decimal(before[2]["balance"]) == 0 and Decimal(after[2]["balance"]) == worth
        assert before[3] != after[3]
        rise = Decimal(after[4]["current"]) - Decimal(before[4]["current"])
        assert rise == worth

        # The pass that stores them changes the rows and no answer.
        networth.consume_watermark()
        again = _mcp_call(live_server.url, seeded_tokens["agent"], reads)
        assert again == after
        fresh = stored()
        for ago in (5, 3, 0):
            on = today() - timedelta(days=ago)
            assert fresh[on] - stale[on] == worth, ago
        assert fresh[today() - timedelta(days=6)] == stale[today() - timedelta(days=6)]

    def test_update_account_refusals(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """No path argument (moves stay REST/UI-only), no categories, no empty
        or no-op edit — and nothing is written by any of them."""
        refusals = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("update_account", {"account": "assets.checking", "path": "assets.moved"}),
                ("update_account", {"account": "expenses.dining", "name": "Eating out"}),
                ("update_account", {"account": "assets.checking", "name": "   "}),
                ("update_account", {"account": "assets.checking"}),
            ],
        )
        moved, category, blank, noop = (r.get("error", "") for r in refusals)
        assert "path" in moved and "Unexpected keyword argument" in moved, refusals[0]
        assert "renamed in the app" in category
        assert "name must not be empty" in blank
        assert "nothing to change" in noop
        paths = {a["path"]: a["name"] for a in client.get("/accounts").json()}
        assert paths["assets.checking"] == "Checking" and "assets.moved" not in paths
        assert client.get("/audit", params={"action": "account.update"}).json()["items"] == []

    def test_update_account_changes_the_type_among_the_cash_types(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#1489, decision 415: type moves a checking account to savings (and
        back); any other type, or an account of another type, is refused
        naming the three, and nothing is written by a refusal."""
        client.post(
            "/accounts", json={"name": "Card", "type": "credit_card", "path": "liabilities.card"}
        )
        changed, back, to_card, from_card = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("update_account", {"account": "assets.checking", "type": "Savings"}),
                ("update_account", {"account": "assets.checking", "type": "checking"}),
                ("update_account", {"account": "assets.checking", "type": "credit_card"}),
                ("update_account", {"account": "liabilities.card", "type": "checking"}),
            ],
        )
        assert changed["type"] == "savings" and back["type"] == "checking"
        for refused in (to_card, from_card):
            assert "cash, checking, savings" in refused.get("error", ""), refused
        types = {a["path"]: a["type"] for a in client.get("/accounts").json()}
        assert types["assets.checking"] == "checking"
        assert types["liabilities.card"] == "credit_card"
        audits = client.get("/audit", params={"action": "account.update"}).json()["items"]
        assert sorted(
            (a["before_after"]["before"]["type"], a["before_after"]["after"]["type"])
            for a in audits
        ) == [("checking", "savings"), ("savings", "checking")]

    def test_update_account_requires_write_scope(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        for args in (
            {"account": "assets.checking", "name": "Renamed"},
            {"account": "assets.checking", "min_balance": "500.00"},
        ):
            for profile in ("reader",):
                (denied,) = _mcp_call(
                    live_server.url, seeded_tokens[profile], [("update_account", args)]
                )
                assert "error" in denied and "requires scope: write" in denied["error"], denied
        (checking,) = [a for a in client.get("/accounts").json() if a["path"] == "assets.checking"]
        assert (checking["name"], checking["min_balance"]) == ("Checking", None)

    def test_update_account_sets_and_clears_the_floor(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#466: "warn me if checking goes under $500" is min_balance="500.00"
        with write scope; "" clears it. Both are audited account.update rows
        with min_balance before and after; the floor shows in forecast_balance."""
        set_floor, forecast, cleared = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("update_account", {"account": "assets.checking", "min_balance": "500.00"}),
                ("forecast_balance", {"account": "assets.checking", "days": 30}),
                ("update_account", {"account": "assets.checking", "min_balance": ""}),
            ],
        )
        assert set_floor["min_balance"] == "500.00", set_floor
        assert set_floor["name"] == "Checking"  # only the field sent changes
        assert Decimal(forecast["min_balance"]) == Decimal("500.00"), forecast
        assert cleared["min_balance"] is None, cleared
        (checking,) = [a for a in client.get("/accounts").json() if a["path"] == "assets.checking"]
        assert checking["min_balance"] is None
        changes = client.get("/audit", params={"action": "account.update"}).json()["items"]
        floors = {
            (c["before_after"]["before"]["min_balance"], c["before_after"]["after"]["min_balance"])
            for c in changes
        }
        assert floors == {(None, "500.0000"), ("500.0000", None)}

    def test_card_credit_limit_read_update_clear_and_withhold(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        created = client.post(
            "/accounts",
            json={"name": "Example Card", "type": "credit_card", "path": "liabilities.card"},
        )
        assert created.status_code == 201, created.text
        ref = {"account": "liabilities.card"}
        saved, detail, described, listed, redacted, cleared = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("update_account", {**ref, "credit_limit": "10000.00"}),
                ("update_account", {**ref, "name": "Example Credit", "withhold": ["amount"]}),
                ("describe", {"withhold": ["amount"]}),
                ("list_accounts", {"include_balances": False}),
                ("list_accounts", {"include_balances": False, "withhold": ["amount"]}),
                ("update_account", {**ref, "credit_limit": ""}),
            ],
        )
        assert saved["credit_limit"] == "10000.00"
        assert "credit_limit" not in detail and detail["withheld"] == ["amount"]
        assert all("credit_limit" not in account for account in described["accounts"])
        (card,) = [row for row in listed["result"] if row["path"] == ref["account"]]
        assert Decimal(card["credit_limit"]) == Decimal("10000.00")
        (card,) = [row for row in redacted["result"] if row["path"] == ref["account"]]
        assert "credit_limit" not in card
        assert cleared["credit_limit"] is None

    def test_update_account_floor_refusals(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """A floor that is not a decimal, has too many places, or sits on an
        account type it does not apply to is refused, and nothing is written."""
        client.post(
            "/accounts",
            json={"name": "Mortgage", "type": "loan", "path": "liabilities.mortgage"},
        )
        refusals = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("update_account", {"account": "assets.checking", "min_balance": "lots"}),
                ("update_account", {"account": "assets.checking", "min_balance": "1.23456"}),
                ("update_account", {"account": "liabilities.mortgage", "min_balance": "0"}),
            ],
        )
        word, places, loan = (r.get("error", "") for r in refusals)
        assert "decimal string" in word, refusals[0]
        assert "4 decimal places" in places, refusals[1]
        assert "applies only to" in loan, refusals[2]
        assert all(a["min_balance"] is None for a in client.get("/accounts").json())
        assert client.get("/audit", params={"action": "account.update"}).json()["items"] == []

    def test_split_tool_accepts_category_lines_for_a_waiting_manual_transaction(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        from tests.test_hand_entry_settlement import _connect

        _connect("assets.checking")
        row = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.dining",
                "amount": "-38.40",
                "date": today().isoformat(),
            },
        )
        assert row.status_code == 201, row.text
        (allowed,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "split_transaction",
                    {
                        "transaction_id": row.json()["id"],
                        "lines": [
                            {"category": "expenses.dining", "amount": "-20.00"},
                            {"category": "expenses.dining.restaurants", "amount": "-18.40"},
                        ],
                    },
                )
            ],
        )
        assert len(allowed["lines"]) == 2

    def test_bracket_category_on_a_hand_entry_with_one_feed_is_refused(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#824 round 2: an expected row with no schedule made a transfer to
        an account with no bank feed, from one that has one, would lose a
        side when the bank row settles it; the tool error says what to do."""
        from sqlalchemy import select

        from purser import db
        from purser.models import Account, Connection

        assert (
            client.post(
                "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
            ).status_code
            == 201
        )
        with db.get_sessionmaker()() as session:
            conn = Connection(provider="simplefin")
            session.add(conn)
            session.flush()
            checking = session.execute(
                select(Account).where(Account.path == "assets.checking")
            ).scalar_one()
            checking.connection_id = conn.id
            session.commit()
        resp = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.groceries",
                "amount": "-80.00",
                "date": (today() + timedelta(days=1)).isoformat(),
                "payee": "Monthly savings",
                "status": "expected",
            },
        )
        assert resp.status_code == 201, resp.text
        (refused,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "update_transaction",
                    {"transaction_id": resp.json()["id"], "category": "[assets.savings]"},
                )
            ],
        )
        assert "error" in refused, refused
        assert "Only Checking's bank sends a transaction" in refused["error"]
        assert "Record it as pending" in refused["error"]  # decision 223
        assert client.get(f"/transactions/{resp.json()['id']}").json()["is_transfer"] is False

    def test_bracket_category_converts_to_transfer(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """update_transaction category='[account]' is the transfer sugar."""
        assert (
            client.post(
                "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
            ).status_code
            == 201
        )
        (page,) = _mcp_call(
            live_server.url, seeded_tokens["operator"], [("search_transactions", {"limit": 1})]
        )
        tx_id = page["items"][0]["id"]
        (updated,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [("update_transaction", {"transaction_id": tx_id, "category": "[assets.savings]"})],
        )
        assert "error" not in updated, updated
        (detail,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [("get_transaction", {"transaction_id": updated["id"]})],
        )
        paths = {p["account"] for p in detail["postings"]}
        assert paths == {"assets.checking", "assets.savings"}  # two real legs = transfer

        # The flat search no longer blanks a transfer (#232): with no
        # perspective it shows the payer's leg and the receiving account;
        # under a perspective, that account's leg and the other account.
        (flat, from_checking, from_savings) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("search_transactions", {"status": ["posted"], "limit": 50}),
                ("search_transactions", {"account": "assets.checking", "limit": 50}),
                ("search_transactions", {"account": "assets.savings", "limit": 50}),
            ],
        )
        row = next(r for r in flat["items"] if r["id"] == updated["id"])
        assert row["amount"] is not None and Decimal(row["amount"]) < 0
        assert row["counterparty"] == "assets.savings"
        assert row["category"] is None
        assert "counterparty" not in next(r for r in flat["items"] if r["id"] != updated["id"])
        checking_row = next(r for r in from_checking["items"] if r["id"] == updated["id"])
        savings_row = next(r for r in from_savings["items"] if r["id"] == updated["id"])
        assert Decimal(checking_row["amount"]) == -Decimal(savings_row["amount"])
        assert checking_row["counterparty"] == "assets.savings"
        assert savings_row["counterparty"] == "assets.checking"

    def test_confirm_transfer_books_a_split_loan_payment(
        self,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """Decision 62 over MCP: remainder_category turns the confirm into a
        split loan payment — commit scope, exact bank legs, one interest leg —
        and search_transactions shows the counterparty AND the remainder."""
        from tests.test_matching import _imported

        for endpoint, body in (
            ("/accounts", {"name": "Car Loan", "type": "loan", "path": "liabilities.carloan"}),
            (
                "/categories",
                {
                    "name": "Interest charges",
                    "type": "category_expense",
                    "path": "expenses.fees.interest",
                },
            ),
        ):
            assert client.post(endpoint, json=body).status_code == 201
        out_id = _imported(
            client,
            migrated_engine,
            "assets.checking",
            "-612.40",
            SPLIT_DAY,
            payee="AUTO LOAN PAYMENT",
        )
        in_id = _imported(
            client,
            migrated_engine,
            "liabilities.carloan",
            "540.15",
            SPLIT_DAY,
            payee="PAYMENT RECEIVED",
        )
        args = {
            "outgoing_id": out_id,
            "incoming_id": in_id,
            "remainder_category": "expenses.fees.interest",
        }
        (denied,) = _mcp_call(
            live_server.url, seeded_tokens["reader"], [("confirm_transfer", args)]
        )
        assert "requires scope: write" in denied["error"]

        (confirmed,) = _mcp_call(
            live_server.url, seeded_tokens["operator"], [("confirm_transfer", args)]
        )
        assert "error" not in confirmed, confirmed
        # A split loan payment offers no rule (decision 241): it never repeats.
        assert set(confirmed) == {
            "merged_transaction_id",
            "remainder",
            "remainder_category",
            "repeats",
        }
        assert confirmed["repeats"] is False
        assert Decimal(confirmed["remainder"]) == Decimal("72.25")
        assert confirmed["remainder_category"] == "expenses.fees.interest"
        merged_id = confirmed["merged_transaction_id"]

        (detail, from_checking, from_loan) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [
                ("get_transaction", {"transaction_id": merged_id}),
                ("search_transactions", {"account": "assets.checking", "limit": 50}),
                ("search_transactions", {"account": "liabilities.carloan", "limit": 50}),
            ],
        )
        legs = {p["account"]: Decimal(p["amount"]) for p in detail["postings"]}
        assert legs == {
            "assets.checking": Decimal("-612.40"),
            "liabilities.carloan": Decimal("540.15"),
            "expenses.fees.interest": Decimal("72.25"),
        }
        checking_row = next(r for r in from_checking["items"] if r["id"] == merged_id)
        assert Decimal(checking_row["amount"]) == Decimal("-612.40")
        assert checking_row["counterparty"] == "liabilities.carloan"
        assert checking_row["category"] == "expenses.fees.interest"
        assert Decimal(checking_row["remainder"]) == Decimal("72.25")
        loan_row = next(r for r in from_loan["items"] if r["id"] == merged_id)
        assert Decimal(loan_row["amount"]) == Decimal("540.15")
        assert loan_row["counterparty"] == "assets.checking"
        assert Decimal(loan_row["remainder"]) == Decimal("72.25")
        # Ordinary rows keep the pinned compact shape: no remainder key.
        assert all(
            "remainder" not in r and "counterparty" not in r
            for r in from_checking["items"]
            if r["id"] != merged_id
        )

    def test_multi_posting_row_is_not_reported_as_a_transfer(
        self,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """Two real accounts plus two categories (#245's template shape) is
        not a transfer: no counterparty, no remainder."""
        from tests.test_split_loan_payment import _insert

        assert (
            client.post(
                "/accounts", json={"name": "Savings", "type": "savings", "path": "assets.savings"}
            ).status_code
            == 201
        )
        tx_id = _insert(
            migrated_engine,
            [
                ("assets.checking", "-100.00"),
                ("assets.savings", "60.00"),
                ("expenses.dining", "30.00"),
                ("expenses.groceries", "10.00"),
            ],
        )
        (flat, from_checking) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [
                ("search_transactions", {"limit": 50}),
                ("search_transactions", {"account": "assets.checking", "limit": 50}),
            ],
        )
        for page in (flat, from_checking):
            row = next(r for r in page["items"] if r["id"] == tx_id)
            assert "counterparty" not in row
            assert "remainder" not in row
            assert row["category"] is None
        assert Decimal(next(r for r in from_checking["items"] if r["id"] == tx_id)["amount"]) == (
            Decimal("-100.00")
        )

    def test_split_row_carries_its_line_count(
        self,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        client: TestClient,
        migrated_engine: Engine,
    ) -> None:
        """Decisions 87 and 118: a split transaction (it carries the split
        marker) carries `split: n` and no category; other rows never carry
        the key."""
        from sqlalchemy import text

        from tests.test_split_loan_payment import _insert

        tx_id = _insert(
            migrated_engine,
            [
                ("assets.checking", "-100.00"),
                ("expenses.dining", "70.00"),
                ("expenses.groceries", "30.00"),
            ],
            status="pending",
        )
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE transactions SET split_account_id = "
                    "(SELECT id FROM accounts WHERE path = 'assets.checking') WHERE id = :id"
                ),
                {"id": tx_id},
            )
        (page,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("search_transactions", {"account": "assets.checking", "limit": 50})],
        )
        row = next(r for r in page["items"] if r["id"] == tx_id)
        assert row["split"] == 2
        assert row["category"] is None
        assert Decimal(row["amount"]) == Decimal("-100.00")
        assert all("split" not in r for r in page["items"] if r["id"] != tx_id)
        rest = client.get(f"/transactions/{tx_id}").json()
        assert rest["split_lines"] == 2
        assert rest["category_path"] is None

    def test_search_transactions_item_shape_is_pinned(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """The compact MCP shape includes clearing evidence for the displayed
        side. Running balance requires a selected account."""
        (page,) = _mcp_call(live_server.url, seeded_tokens["reader"], [("search_transactions", {})])
        assert page["items"], "fixture seeds transactions"
        # A row dated ahead has no clearing mark yet; early in a month the newest is one.
        row = next(r for r in page["items"] if r["date"] <= today().isoformat())
        assert set(row) == {
            "id",
            "date",
            "amount",
            "payee",
            "category",
            "status",
            "clearing_status",
            "clearing_date",
        }
        # The account has no bank feed: a person clears the row (decision 461).
        assert row["clearing_status"] == "not_cleared"
        assert row["clearing_date"] is not None

    def test_balance_present_under_a_real_account_perspective(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """#197: the register's Balance column, served to agents. Without it
        an agent asked to chart an account's balance has to walk rows and
        subtract — the cross-row arithmetic guardrail 6 forbids."""
        (page,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("search_transactions", {"account": "assets.checking"})],
        )
        assert page["items"], "fixture seeds transactions"
        assert set(page["items"][0]) == {
            "id",
            "date",
            "amount",
            "payee",
            "category",
            "status",
            "clearing_status",
            "clearing_date",
            "balance",
        }
        posted = [i for i in page["items"] if i["status"] in ("pending", "posted")]
        assert posted, "fixture seeds pending/posted rows"
        assert all(i["balance"] is not None for i in posted)
        # Recorded, not computed: the running balance is the ledger's own
        # number, so it must equal account_balance at that row's date.
        newest = max(posted, key=lambda i: i["date"])
        (point,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("account_balance", {"account": "assets.checking", "as_of": newest["date"]})],
        )
        assert Decimal(newest["balance"]) == Decimal(point["balance"])

    def test_balance_key_absent_for_a_category_perspective(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """Categories are virtual and have no running-balance rows, so they
        get no column at all rather than a column of nulls."""
        (page,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("search_transactions", {"category": "expenses.dining"})],
        )
        assert page["items"], "fixture seeds dining transactions"
        assert all("balance" not in i for i in page["items"])

        # `account` resolves categories too (resolve_account is not
        # real-account-only), so the guard has to be on is_virtual rather than
        # on the parameter name. Use the LEAF category — account_ref matches an
        # exact account, and postings attach to the leaf, so the parent would
        # match nothing and make this assertion vacuous.
        (via_account,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("search_transactions", {"account": "expenses.dining.restaurants"})],
        )
        assert via_account["items"], "a category resolves as an account_ref too"
        assert all("balance" not in i for i in via_account["items"])

    def test_balance_matches_the_rest_twin_byte_for_byte(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """One stored source, one query (balances.balances_for_transactions),
        so the register and the agent can never disagree."""
        (page,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("search_transactions", {"account": "assets.checking", "limit": 50})],
        )
        rest = client.get(
            "/transactions", params={"account": "assets.checking", "limit": 50}
        ).json()
        rest_by_id = {r["id"]: r["balance"] for r in rest["items"]}
        assert page["items"], "fixture seeds transactions"
        for item in page["items"]:
            assert item["balance"] == rest_by_id[item["id"]]

    def test_restaurant_trend_without_paging_rows(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """The dogfood acceptance: a fresh session with ONLY the MCP
        connection answers 'how did restaurant spending trend this year?'"""
        (describe_out, summary) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [
                ("describe", {}),
                (
                    "spending_summary",
                    {"group_by": "month", "category": "expenses.dining"},
                ),
            ],
        )
        # describe orients: categories visible without any other call
        assert "expenses.dining.restaurants" in describe_out["categories"]
        # the trend is served aggregated: one row per month, totals computed
        rows = summary["rows"]
        assert len(rows) == 3
        assert [Decimal(r["total"]) for r in rows] == [
            Decimal("120.00"),
            Decimal("180.00"),
            Decimal("95.00"),
        ]
        # the grand total answers "how much did I spend" without summing rows
        assert Decimal(summary["grand_total"]) == Decimal("395.00")
        assert summary["truncated"] is False
        # no transaction rows were paged to answer this
        assert all("items" not in r for r in rows)

    def test_describe_requires_read_scope(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """describe returns accounts, balances, and the category tree — it
        must enforce read scope like every other read tool (issue #34)."""
        (denied,) = _mcp_call(live_server.url, seeded_tokens["proposer"], [("describe", {})])
        assert "error" in denied
        assert "requires scope: read" in denied["error"]
        (allowed,) = _mcp_call(live_server.url, seeded_tokens["reader"], [("describe", {})])
        assert "accounts" in allowed and "categories" in allowed
        # One word on how Purser is reached (#632); nothing reported here.
        assert allowed["reach"] in ("this_machine", "home_network", "reverse_proxy", "unknown")

    def test_spending_summary_grand_total_survives_truncation(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """With more groups than the limit, rows truncate (flagged) but
        grand_total still sums ALL matching spending (issue #43)."""
        for i in range(1, 25):  # 24 categories > the group limit of 20
            path = f"expenses.trunc.c{i:02d}"
            client.post(
                "/categories",
                json={"name": f"Trunc {i}", "type": "category_expense", "path": path},
            )
            client.post(
                "/transactions",
                json={
                    "account": "assets.checking",
                    "category": path,
                    "amount": "-10.00",
                    "date": today().isoformat(),
                    "status": "posted",
                },
            )
        (summary,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("spending_summary", {"group_by": "category", "category": "expenses.trunc"})],
        )
        assert summary["truncated"] is True
        assert len(summary["rows"]) == 20
        returned_sum = sum(Decimal(r["total"]) for r in summary["rows"])
        assert Decimal(summary["grand_total"]) == Decimal("240.00")
        assert Decimal(summary["grand_total"]) > returned_sum

    def test_responses_fit_token_budget(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """Typical answers target < 500 tokens (~4 chars/token heuristic)."""
        results = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [
                ("list_accounts", {}),
                ("spending_summary", {"group_by": "category"}),
                ("net_worth", {}),
                ("forecast_balance", {"account": "assets.checking", "days": 30}),
                ("list_unmatched", {"direction": "posted"}),
            ],
        )
        for result in results:
            approx_tokens = len(json.dumps(result)) / 4
            assert approx_tokens < 500, f"response too large: {approx_tokens:.0f} tokens"

    def test_write_scope_gets_the_requested_status_via_mcp(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        (created,) = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [
                (
                    "create_transaction",
                    {
                        "account": "assets.checking",
                        "category": "expenses.dining",
                        "amount": "-25.00",
                        "date_": today().isoformat(),
                        "payee": "Chipotle",
                        "status": "posted",  # honoured: the agent acts for the user (#436)
                    },
                )
            ],
        )
        assert created["status"] == "posted"
        detail = client.get(f"/transactions/{created['id']}").json()
        assert detail["origin"] == "agent"

    def test_read_only_token_cannot_write(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        (result,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [
                (
                    "create_transaction",
                    {
                        "account": "assets.checking",
                        "category": "expenses.dining",
                        "amount": "-25.00",
                        "date_": today().isoformat(),
                    },
                )
            ],
        )
        assert "error" in result
        assert "requires scope: write" in result["error"]

    def test_an_agent_proposal_carries_its_note_and_no_confidence(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#250 over MCP: create_schedule(propose=true) keeps the agent's
        note as evidence and claims no confidence; a note past 200
        characters, or a payee the account already has a schedule for, is
        refused and lands nothing."""
        internet = {
            "name": "Internet",
            "account": "assets.checking",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
            "amount": "-80.00",
            "payee": "Example Fiber",
        }
        note = "Statement 2026-09: 80.00 due on the 3rd"
        proposed, too_long, listed = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [
                ("create_schedule", {**internet, "note": note, "propose": True}),
                (
                    "create_schedule",
                    {**internet, "payee": "Example Water", "note": "x" * 201, "propose": True},
                ),
                ("list_suggestions", {"kind": "schedule"}),
            ],
        )
        assert proposed["status"] == "proposed", proposed
        assert "note must be 200 characters or fewer" in too_long["error"]
        (item,) = listed["items"]
        assert (item["id"], item["source"], item["confidence"]) == (
            proposed["suggestion_id"],
            "agent",
            None,
        )
        assert item["evidence_summary"]["note"] == note

        # Once a schedule covers the payee, proposing it again is refused.
        decided = client.post(
            f"/suggestions/{proposed['suggestion_id']}/decide", json={"decision": "accept"}
        )
        assert decided.status_code == 200, decided.text
        schedule_id = decided.json()["schedule"]["id"]
        (refused,) = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [("create_schedule", {**internet, "name": "Fiber again", "propose": True})],
        )
        assert f"'Internet' (active, id {schedule_id})" in refused["error"]
        assert client.get("/suggestions").json() == []

    def test_schedule_instance_tools_round_trip(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """create_schedule (dtstart persisted) -> override/skip instances ->
        update/end the rule, all over MCP (#231)."""
        anchor = (today() - timedelta(days=3)).isoformat()
        (created,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "create_schedule",
                    {
                        "name": "Gym",
                        "account": "assets.checking",
                        "rrule": "FREQ=WEEKLY",
                        "dtstart": anchor,
                        "amount": "-60.00",
                        "category": "expenses.dining",
                    },
                )
            ],
        )
        assert created["status"] == "active"
        detail = client.get(f"/schedules/{created['id']}").json()
        assert detail["dtstart"] == anchor
        first, second = detail["instances"][0], detail["instances"][1]

        overridden, skipped, updated = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "override_instance",
                    {"transaction_id": first["transaction_id"], "amount": "-75.00"},
                ),
                ("skip_instance", {"transaction_id": second["transaction_id"]}),
                ("update_schedule", {"schedule_id": created["id"], "amount": "-65.00"}),
            ],
        )
        assert overridden["pinned"] is True
        assert skipped["status"] == "void"
        assert updated["status"] == "active"
        live = {
            i["transaction_id"]: i
            for i in client.get(f"/schedules/{created['id']}").json()["instances"]
        }
        assert live[first["transaction_id"]]["amount"] == "-75.0000"  # pinned: untouched
        assert second["transaction_id"] not in live  # skipped: gone and its slot stays filled
        assert all(
            i["amount"] == "-65.0000" for tid, i in live.items() if tid != first["transaction_id"]
        )

        # end_schedule also pauses and resumes: since confirm_schedule's
        # retirement (#347) action=resume is the MCP way back to active.
        paused, resumed, unknown = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                ("end_schedule", {"schedule_id": created["id"], "action": "pause"}),
                ("end_schedule", {"schedule_id": created["id"], "action": "resume"}),
                ("end_schedule", {"schedule_id": created["id"], "action": "activate"}),
            ],
        )
        assert (paused["status"], paused["next_due"]) == ("paused", None)
        assert resumed["status"] == "active" and resumed["next_due"] is not None
        assert "action must be pause | resume | end" in unknown["error"]
        resumed_live = client.get(f"/schedules/{created['id']}").json()["instances"]
        assert {i["transaction_id"] for i in resumed_live} >= {first["transaction_id"]}
        assert len(resumed_live) == len(live)  # the dropped instances came back

        (ended,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [("end_schedule", {"schedule_id": created["id"]})],
        )
        assert ended["status"] == "ended"
        # The rule is gone; the user's pinned override is the one row that
        # survives (it is theirs, not the rule's — skip it explicitly).
        remaining = client.get(f"/schedules/{created['id']}").json()["instances"]
        assert [i["transaction_id"] for i in remaining] == [first["transaction_id"]]

        # A read-only token cannot skip (a void); writes need write scope.
        (denied,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("skip_instance", {"transaction_id": first["transaction_id"]})],
        )
        assert "requires scope: write" in denied["error"]

    def test_override_instance_on_a_card_payment(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#350: override_instance on a current-balance card payment —
        amount, date, and both — moves both legs and pins the instance."""
        client.post(
            "/accounts",
            json={"name": "Rewards Card", "type": "credit_card", "path": "liabilities.rewards"},
        )
        client.post(
            "/transactions",
            json={
                "account": "liabilities.rewards",
                "category": "expenses.dining",
                "amount": "-412.00",
                "date": today().isoformat(),
                "status": "posted",
            },
        )
        created = client.post(
            "/schedules",
            json={
                "name": "Rewards Card payment",
                "account": "assets.checking",
                "counterparty_account": "liabilities.rewards",
                "rrule": "FREQ=WEEKLY",
                "dtstart": (today() - timedelta(days=3)).isoformat(),
                "amount_from": "current_balance",
                "amount": "412.00",
            },
        ).json()
        first, second = client.get(f"/schedules/{created['id']}").json()["instances"][:2]
        assert first["amount"] == "-412.0000"
        moved_to = (date.fromisoformat(second["date"]) + timedelta(days=1)).isoformat()

        amount_only, date_only, both, flipped = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [
                (
                    "override_instance",
                    {"transaction_id": first["transaction_id"], "amount": "-8347.00"},
                ),
                (
                    "override_instance",
                    {"transaction_id": second["transaction_id"], "date": moved_to},
                ),
                (
                    "override_instance",
                    {
                        "transaction_id": first["transaction_id"],
                        "amount": "-8350.25",
                        "date": first["date"],
                    },
                ),
                (
                    "override_instance",
                    {"transaction_id": second["transaction_id"], "amount": "412.00"},
                ),
            ],
        )
        assert (amount_only["amount"], amount_only["pinned"]) == ("-8347.0000", True)
        assert (date_only["date"], date_only["amount"], date_only["pinned"]) == (
            moved_to,
            "-412.0000",
            True,
        )
        assert (both["amount"], both["date"]) == ("-8350.2500", first["date"])
        assert "would reverse" in flipped["error"]
        legs = {
            p["account_path"]: p["amount"]
            for p in client.get(f"/transactions/{first['transaction_id']}").json()["postings"]
        }
        assert legs == {"assets.checking": "-8350.2500", "liabilities.rewards": "8350.2500"}

    def test_rename_relabels_and_reset_instance_round_trip(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """#353: update_schedule reports `relabeled`, a description edit does
        not pin, and reset_instance (commit scope) undoes an override."""
        created = client.post(
            "/schedules",
            json={
                "name": "Gym",
                "account": "assets.checking",
                "rrule": "FREQ=WEEKLY",
                "dtstart": (today() - timedelta(days=3)).isoformat(),
                "amount": "-60.00",
                "category": "expenses.dining",
            },
        ).json()
        instances = client.get(f"/schedules/{created['id']}").json()["instances"]
        first, second = instances[0], instances[1]

        labelled, overridden, renamed = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "update_transaction",
                    {"transaction_id": second["transaction_id"], "memo": "My gym"},
                ),
                (
                    "override_instance",
                    {"transaction_id": first["transaction_id"], "amount": "-99.00"},
                ),
                # #534: a name-only bill's name became its payee, so the
                # rename is a payee edit.
                ("update_schedule", {"schedule_id": created["id"], "payee": "Fitness club"}),
            ],
        )
        assert "error" not in labelled
        assert overridden["pinned"] is True
        # Every live instance, the pinned one included; the one with a memo
        # (decision 413) keeps it while its label and payee follow the rule.
        assert renamed["relabeled"] == len(instances)
        live = {
            i["transaction_id"]: i
            for i in client.get(f"/schedules/{created['id']}").json()["instances"]
        }
        assert live[second["transaction_id"]]["pinned"] is False
        kept = client.get(f"/transactions/{second['transaction_id']}").json()
        assert (kept["description"], kept["payee"], kept["memo"]) == (
            "Fitness club",
            "Fitness club",
            "My gym",
        )

        (denied,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("reset_instance", {"transaction_id": first["transaction_id"]})],
        )
        assert "requires scope: write" in denied["error"]
        (reset,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [("reset_instance", {"transaction_id": first["transaction_id"]})],
        )
        assert reset == {
            "transaction_id": first["transaction_id"],
            "status": "expected",
            "date": first["date"],
            "amount": "-60.0000",
            "pinned": False,
        }
        detail = client.get(f"/transactions/{first['transaction_id']}").json()
        assert detail["description"] == "Fitness club"

    def test_suggestions_inbox_round_trip(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """propose-scope create_schedule -> inbox row -> decide over MCP (#233)."""
        (proposed,) = _mcp_call(
            live_server.url,
            seeded_tokens["agent"],
            [
                (
                    "create_schedule",
                    {
                        "name": "Internet",
                        "account": "assets.checking",
                        "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
                        "amount": "-80.00",
                        "payee": "Comcast",
                        "category": "expenses.dining",
                        "propose": True,
                    },
                )
            ],
        )
        assert proposed["status"] == "proposed"
        sid = proposed["suggestion_id"]
        (inbox,) = _mcp_call(live_server.url, seeded_tokens["agent"], [("list_suggestions", {})])
        (denied,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("decide_suggestion", {"suggestion_id": sid, "decision": "accept"})],
        )
        assert inbox["open"] == 1
        assert inbox["items"][0]["id"] == sid
        assert inbox["items"][0]["source"] == "agent"
        assert set(inbox["items"][0]) >= {"headline", "draft", "evidence_summary", "confidence"}
        assert "error" in denied and "requires scope: write" in denied["error"]

        (snoozed, listed) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "decide_suggestion",
                    {
                        "suggestion_id": sid,
                        "decision": "snooze",
                        "snooze_until": (today() + timedelta(days=7)).isoformat(),
                    },
                ),
                ("list_suggestions", {}),
            ],
        )
        assert snoozed["status"] == "open" and snoozed["snooze_until"] is not None
        assert listed["open"] == 0  # hidden until the date

        (edited,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "decide_suggestion",
                    {
                        "suggestion_id": sid,
                        "decision": "edit_then_accept",
                        "edits": {"amount": "-85.00"},
                    },
                )
            ],
        )
        assert edited["status"] == "accepted"
        assert edited["schedule"]["status"] == "active"
        schedule = client.get(f"/schedules/{edited['schedule']['id']}").json()
        assert Decimal(schedule["amount"]) == Decimal("-85.00")
        assert schedule["instances"]

    def test_detect_schedules_tool_lands_suggestions(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """The fixture's three monthly restaurant rows are a pattern (#234);
        detection over MCP lands it in the inbox with propose scope."""
        (denied,) = _mcp_call(live_server.url, seeded_tokens["reader"], [("detect_schedules", {})])
        assert "error" in denied
        (result,) = _mcp_call(live_server.url, seeded_tokens["agent"], [("detect_schedules", {})])
        assert result["created"] >= 1 and result["open"] >= 1
        item = next(i for i in result["items"] if i["draft"]["payee"] == "Various Restaurants")
        assert item["draft"]["rrule"].startswith("FREQ=MONTHLY")
        assert item["evidence_summary"]["count"] == 3
        (again,) = _mcp_call(live_server.url, seeded_tokens["agent"], [("detect_schedules", {})])
        assert again["created"] == 0 and again["refreshed"] >= 1

    def test_forecast_coverage_and_honest_headline(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """Zero schedules is said out loud (#235); with one, the horizon is
        honoured and projected events are flagged."""
        (flat,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("forecast_balance", {"account": "assets.checking", "days": 30})],
        )
        assert flat["coverage"]["schedules_active"] == 0 and flat["events"] == []
        client.post(
            "/schedules",
            json={
                "name": "Rent",
                "account": "assets.checking",
                "rrule": "FREQ=MONTHLY;BYMONTHDAY=28",
                "amount": "-1800.00",
                "category": "expenses.dining",
            },
        )
        (long,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("forecast_balance", {"account": "assets.checking", "days": 365})],
        )
        assert long["horizon_days"] == 365
        assert long["coverage"]["schedules_active"] == 1
        assert long["coverage"]["projected"] >= 9
        assert any(e.get("projected") for e in long["events"])
        # Flags ride only when true (guardrail 6): an instance event has neither.
        instance_event = next(e for e in long["events"] if e["transaction_id"])
        assert "projected" not in instance_event and "overdue" not in instance_event

    def test_forecast_names_the_schedules_that_end(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, client: TestClient
    ) -> None:
        """The same list as /forecast (#1903), sent only when one ends; a
        withheld payee or description is withheld in it."""
        ask = {"account": "assets.checking", "days": 30}
        reader = seeded_tokens["reader"]
        (none,) = _mcp_call(live_server.url, reader, [("forecast_balance", ask)])
        assert "schedules_ending" not in none
        for count in (1, 2):  # the two share a name, so they are one entry
            made = client.post(
                "/schedules",
                json={
                    "payee": "Example Payroll",
                    "account": "assets.checking",
                    "rrule": f"FREQ=WEEKLY;COUNT={count + 1}",
                    "dtstart": (today() + timedelta(days=1)).isoformat(),
                    "amount": "900.00",
                    "category": "expenses.dining",
                },
            )
            assert made.status_code == 201, made.text
        fc, *withheld = _mcp_call(
            live_server.url,
            reader,
            [
                ("forecast_balance", ask),
                ("forecast_balance", {**ask, "withhold": ["payee"]}),
                ("forecast_balance", {**ask, "withhold": ["description"]}),
            ],
        )
        last = (today() + timedelta(days=15)).isoformat()
        assert fc["schedules_ending"] == [
            {
                "schedule_id": made.json()["id"],
                "name": "Example Payroll (2 schedules)",
                "last_date": last,
            }
        ]
        rest = client.get("/forecast", params=ask).json()
        assert fc["schedules_ending"] == rest["schedules_ending"]
        for answer in withheld:
            (row,) = answer["schedules_ending"]
            assert row["last_date"] == last and "Example Payroll" not in json.dumps(answer)

    def test_net_worth_and_forecast_composed(
        self, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        (nw, fc) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("net_worth", {}), ("forecast_balance", {"account": "assets.checking"})],
        )
        # The day-15 restaurant charge this month may be future-dated relative
        # to today; net worth (postings <= today) excludes it in that case.
        assert Decimal(nw["net_worth"]) in (Decimal("-600.0000"), Decimal("-695.0000"))
        assert fc["account"] == "assets.checking"
        # Forecast starts from the full current balance (all pending+posted).
        assert Decimal(fc["start_balance"]) == Decimal("-695.00")


def test_llms_txt_generated_from_tool_source(clean_db: None, client: TestClient) -> None:
    resp = client.get("/llms.txt")
    assert resp.status_code == 200
    text = resp.text
    # Generated from the live tool registry — every tool documented.
    for tool in ("describe", "spending_summary", "forecast_balance", "trigger_sync"):
        assert f"**{tool}**" in text
    assert "read + write" in text


def test_tool_schemas_unchanged_by_audit_wrapper() -> None:
    """The audited_tool wrapper must be schema-transparent: tools/list output
    is pinned to the pre-wrapper snapshot (issue #122), with each tool's
    title and behaviour hints, in the order tools/list returns them: by name
    (#718)."""
    from pathlib import Path

    from purser.mcp.server import mcp

    async def dump() -> list[dict[str, Any]]:
        out = []
        for t in await mcp.list_tools():
            wire = t.to_mcp_tool().model_dump(by_alias=True, exclude_none=True, mode="json")
            out.append({k: wire.get(k) for k in SNAPSHOT_KEYS})
        return out

    live = asyncio.run(dump())
    assert [t["name"] for t in live] == sorted(t["name"] for t in live)
    snapshot = json.loads((Path(__file__).parent / "fixtures/mcp_tools_snapshot.json").read_text())
    assert live == snapshot


SNAPSHOT_KEYS = ("name", "title", "description", "annotations", "inputSchema")


def test_no_tool_description_reads_as_an_html_event_handler() -> None:
    """A gateway that screens tool text for script patterns (ContextForge
    does) refuses a tool whose description holds the shape of an HTML event
    handler, ``on<word>=``. "once=true" was one: the gateway dropped the
    schedule tools at its next refresh. Such an argument is written
    "once: true"."""
    from pathlib import Path

    snapshot = json.loads((Path(__file__).parent / "fixtures/mcp_tools_snapshot.json").read_text())
    handler = re.compile(r"\bon[a-z]+\s*=", re.IGNORECASE)
    assert [t["name"] for t in snapshot if handler.search(t["description"] or "")] == []


# OpenClaw gives its model the first 1,200 characters of a tool's description
# and nothing after them (#1957); other clients may cut too, and none promises
# a length. So a longer description opens with what an agent must know to use
# the tool correctly, then "Details:" on a line of its own, then the rest.
DESCRIPTION_SEEN = 1200
DETAILS = "\n\nDetails:"
# What the registry adds to the tools that take withhold and include. It is
# the same text on each of them, and ``describe`` explains it.
DISCLOSURE = ("\n\nwithhold: fields to leave out", '\n\ninclude: ["external_ids"]')

# Each tool whose description is longer than that, with the words its opening
# has to hold: the arguments that are easy to get wrong and the rule an agent
# must not break. A tool whose description grows past the limit is added here.
OPENING_WORDS: dict[str, tuple[str, ...]] = {
    "asset_mix": ("as_of", "asset_class", "location", "never guess", "never say what to buy"),
    "balance_history": ("period", "start and end", "END-OF-DAY", "Never reconstruct"),
    "budget_status": ("period", "scheduled_remaining", "yearly_lines", "truncated", "status_uri"),
    "categorize_transactions": ("rows=[", "transaction_ids", "dry_run=true", "refused"),
    "confirm_transfer": ("outgoing_id", "incoming_id", "remainder_category", "create_rule=true"),
    "create_schedule": (
        "propose=true",
        "counterparty_account",
        "never write UNTIL",
        "negative = money out",
        "payee_match_texts",
        "tags",
    ),
    "decide_suggestion": ("edit_then_accept", "edits", "snooze_until", "reject_scope", "durable"),
    "feed_status": ("needs_login", "not_connected", "map_feed_accounts", "Never ask"),
    "forecast_balance": ("days", "omitted", "daily_uri", "schedules_active", "materiality"),
    "get_transaction": ("split_transaction takes", "unbacked", "no_counterpart", "unmerge"),
    "get_transaction_history": ("limit 1-50", "next_cursor", "may_be_incomplete"),
    "investment_performance": ("money_added", "your_return", "investment_return", "by=account"),
    "list_accounts": ("negative when owed", "net_worth", "investment_kind", "value_stale"),
    "list_awards": ("award", "never in net worth", "unvested_known false", "next_cursor"),
    "list_holdings": ("next_cursor", "no_price", "unpriceable", "never add positions up"),
    "list_lots": ("unallocated", "null unless every share", "status", "next_cursor"),
    "list_rules": ("EVALUATION order", "state='draft'", "tags to add"),
    "list_schedules": ("next due dates", "payee_match_texts", "amount_from", "tags"),
    "list_suggestions": ("decide_suggestion", "kind", "failed", "open_by_kind", "offset"),
    "list_unmatched": ("direction=posted", "late=true", "proposed_posted_id", "payment_candidates"),
    "map_feed_accounts": ("no arguments first", "their yes", "TYPE CANNOT BE CHANGED", "account ("),
    "mark_cleared": ("cleared=false", "account names", "no bank feed"),
    "match": ("expected_id", "posted_id", "add_payee_match_text", "only when the person said so"),
    "merge_split_entries": ("entries: [", "row_ids", "equal exactly", "dry_run=true", "unmerge"),
    "needs_attention": ("actions: [", "needs", "late_bills", "payment_candidates", "Never change"),
    "payment_candidates": ("Compare payee, date and amount", "match(", "wider_days"),
    "propose_rule": (
        "activate=true when the user asked",
        "send tags alone",
        "match_field='payee'",
        "match_text",
        "past_transactions",
    ),
    "recategorize_with_ai": ("only when the person asks", "dry_run=true", "daily limit"),
    "reconcile_account": (
        "AS THE STATEMENT SHOWS IT",
        "dry_run=true",
        "included_ids",
        'component="cash" is REQUIRED',
    ),
    "record_buy": ("funded_from='cash'", "cash_already_recorded", "pass lot", "dry_run=true"),
    "record_position": ("as_of", "TOTAL basis", "moves no cash", "BTC-USD"),
    "record_position_events": ("dry_run=true is the default", "expect_hash=plan_hash", "award"),
    "record_sale": ("proceeds_to='none'", "cash_already_recorded", "'unallocated'", "lot_method"),
    "record_split": ("NEW:OLD", "cash_in_lieu", "reverse_position_event"),
    "record_statement_balance": ("positive", "due_date", "statement_date", "override_instance"),
    "record_value_change": ("the CHANGE", "reconcile_account", 'kind="capital"', "reference"),
    "record_vest": ("withheld_quantity is REQUIRED", "Never infer", "pass lot", "dry_run=true"),
    "save_budget": ("starts_on", "activate=true only", "FROM THE CURRENT MONTH", "effective_from"),
    "search_transactions": (
        "amount:>100",
        "tag:",
        "date:2026-10",
        "status",
        "spending_summary",
        "never derive one by summing",
    ),
    "sell_estimate": ("records nothing", "method", "'unallocated'", "1099-B", "lots_next_offset"),
    "set_starting_balance": ("never a figure", "remove=true", "reset=true", "dry_run=true"),
    "set_symbol_settings": ("exactly 100", "Never guess", "coinbase", "skip_providers"),
    "spending_summary": ("tag (", "group_by='tag'", "baseline=last_year", "period", "never add up"),
    "split_transaction": ("WHOLE split", "exactly", "in brackets", "tags", "dry_run=true"),
    "suggest_budget": ("lookback_months", "never add a parent", "omitted", "save_budget"),
    "tax_summary": ("section", "1099-B", "_next_offset", "without_gain", "feed_accounts"),
    "update_account": ("min_balance", "credit_limit", "statement_close_day", "admin token"),
    "update_occurrence_certainty": ("schedule_id plus occurrence_date", "Confirm only", "clear"),
    "update_schedule": (
        "only the fields sent change",
        "add_payee_match_text",
        "ALL the split lines",
        "WHOLE list",
        "override_instance",
    ),
    "update_transaction": ("category='[account path]'", "account='the side", "only change"),
    "upsert_lots": (
        "dry_run=true is the default",
        "expect_hash=plan_hash",
        "complete only when",
        "never 0",
        "never invent one",
    ),
    "void_transaction": ("update_transaction", "never void a row to hide", "restore=true"),
    "whats_new": ("since_cursor", "materiality", "change nothing yourself"),
}


def _opening(description: str) -> str:
    """A description up to its details, or up to what the registry adds."""
    for end in (DETAILS, *DISCLOSURE):
        description = description.partition(end)[0]
    return description


def test_a_long_tool_description_opens_with_what_an_agent_must_know() -> None:
    """Only the first 1,200 characters reach an agent on OpenClaw (#1957):
    the live tag evals failed because search_transactions explained
    ``amount:>100`` from character 1,674 on. This pins that each opening ends
    (at a full stop) inside them and holds its tool's words; whether those
    are the right words, and read well, is for the reviewer."""
    from pathlib import Path

    snapshot = json.loads((Path(__file__).parent / "fixtures/mcp_tools_snapshot.json").read_text())
    long = {
        t["name"]: t["description"] for t in snapshot if len(t["description"]) > DESCRIPTION_SEEN
    }
    assert set(OPENING_WORDS) == set(long)
    for name, words in OPENING_WORDS.items():
        opening = _opening(long[name])
        # "Details:" itself is seen too, so an agent knows there was more.
        marker = len(DETAILS) if DETAILS in long[name] else 0
        assert len(opening) + marker <= DESCRIPTION_SEEN, (name, len(opening) + marker)
        assert opening.endswith("."), (name, opening[-60:])
        flat = " ".join(opening.split())
        assert [w for w in words if w not in flat] == [], name


def test_search_docs_tool(
    live_server: LiveServer, seeded_tokens: dict[str, str], migrated_engine: Engine
) -> None:
    """search_docs answers from the bundled index (issue #156, decision 41):
    reader gets ranked sections, proposer is scope-denied, and the call lands
    a kind='read' audit row with entity_type='docs'."""
    from sqlalchemy import select
    from sqlalchemy.orm import Session as OrmSession

    from purser.models import AuditLog

    (result,) = _mcp_call(
        live_server.url,
        seeded_tokens["reader"],
        [("search_docs", {"query": "encryption key"})],
    )
    assert result["results"], result
    first = result["results"][0]
    assert set(first) == {"title", "section", "url", "snippet"}
    # No PURSER_DOCS_URL in the test env -> site-relative links.
    assert first["url"].startswith("/")

    (denied,) = _mcp_call(
        live_server.url, seeded_tokens["proposer"], [("search_docs", {"query": "anything"})]
    )
    assert "error" in denied

    with OrmSession(migrated_engine) as session:
        rows = list(
            session.execute(
                select(AuditLog).where(AuditLog.action == "mcp.search_docs").order_by(AuditLog.at)
            ).scalars()
        )
    ok_rows = [r for r in rows if r.detail and r.detail.get("ok") is True]
    assert ok_rows
    row = ok_rows[-1]
    assert row.kind == "read"
    assert row.entity_type == "docs"
    assert row.detail["args"]["query"] == "encryption key"
    denied_rows = [r for r in rows if r.detail and r.detail.get("ok") is False]
    assert denied_rows and "read" in (denied_rows[-1].detail.get("error") or "")


def test_tool_calls_write_audit_call_rows(
    live_server: LiveServer, seeded_tokens: dict[str, str], migrated_engine: Engine
) -> None:
    """A read tool writes one kind='read' call row with actor + clipped args;
    a scope-denied call records ok=false and the error (issue #122)."""
    from sqlalchemy import select
    from sqlalchemy.orm import Session as OrmSession

    from purser.models import AuditLog

    _mcp_call(
        live_server.url,
        seeded_tokens["agent"],
        [("list_accounts", {"include_balances": False})],
    )
    # proposer lacks read: the tool raises, MCP surfaces the error result
    (denied,) = _mcp_call(live_server.url, seeded_tokens["proposer"], [("list_accounts", {})])
    assert "error" in denied

    with OrmSession(migrated_engine) as session:
        rows = list(
            session.execute(
                select(AuditLog).where(AuditLog.action == "mcp.list_accounts").order_by(AuditLog.at)
            ).scalars()
        )
    assert len(rows) >= 2
    ok_rows = [r for r in rows if r.detail and r.detail.get("ok") is True]
    denied_rows = [r for r in rows if r.detail and r.detail.get("ok") is False]
    assert ok_rows and denied_rows
    good = ok_rows[-1]
    assert good.kind == "read"
    assert good.entity_type == "account"
    assert good.actor_token_id is not None
    assert good.request_id is not None
    assert good.detail["tool"] == "list_accounts"
    assert good.detail["args"] == {"include_balances": "False"}
    bad = denied_rows[-1]
    assert "read" in (bad.detail.get("error") or "")


# --------------------------------------------------------------------------
# Holdings tools (#390, decisions 88/89)
# --------------------------------------------------------------------------


def _mcp_raw(url: str, token: str, tool: str, args: dict[str, Any]) -> Any:
    """One call, returned whole: the content blocks matter here (C6)."""

    async def run() -> Any:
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
            return await session.call_tool(tool, args)

    return asyncio.run(run())


class TestHoldingsTools:
    @pytest.fixture
    def broker(self, seeded_tokens: dict[str, str], admin_client: TestClient) -> str:
        resp = admin_client.post(
            "/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.broker"}
        )
        account_id = resp.json()["id"]
        resp = admin_client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
        assert resp.status_code == 200, resp.text
        return account_id

    def test_an_empty_account_still_answers_with_a_text_block(
        self, broker: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """C6: an empty answer must carry a content block, or a gateway drops
        structuredContent and the call fails."""
        result = _mcp_raw(
            live_server.url, seeded_tokens["reader"], "list_holdings", {"account": "assets.broker"}
        )
        assert not result.is_error
        assert result.content and result.content[0].type == "text"
        assert "holds no positions" in result.content[0].text
        assert result.structured_content == {
            "accounts": [
                {
                    "account": "assets.broker",
                    "source": "manual",
                    "as_of": None,
                    "market_value": "0.00",
                    "positions": 0,
                    "stale_price": 0,
                    "no_price": 0,
                    "value_out_of_range": 0,
                    "unpriceable": 0,
                    "top": [],
                }
            ],
            "totals": {"market_value": "0.00"},
            "truncated": False,
            "next_cursor": None,
        }

    def test_the_source_is_the_rows_not_the_account_setting(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        """Just switched to manual, the account's newest set is still the
        feed's: list_holdings says where the figures come from."""
        from purser import db
        from purser.models import HoldingsSnapshot

        account_id = admin_client.post(
            "/accounts", json={"name": "Switched", "type": "brokerage", "path": "assets.switched"}
        ).json()["id"]
        with db.get_sessionmaker()() as session:
            session.add(
                HoldingsSnapshot(
                    account_id=uuid.UUID(account_id),
                    as_of=today() - timedelta(days=1),
                    symbol="ACME",
                    quantity=Decimal("3"),
                    market_value=Decimal("30.00"),
                    source="feed",
                )
            )
            session.commit()
        resp = admin_client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
        assert resp.status_code == 200, resp.text
        (listed,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("list_holdings", {"account": "assets.switched"})],
        )
        (entry,) = listed["accounts"]
        assert entry["source"] == "feed" and entry["market_value"] == "30.00"

    def test_a_value_too_large_says_check_the_share_count(
        self, broker: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """A close exists but the value does not fit an amount (a share-count
        typo): record_position and list_holdings say to check the share
        count, never that the price is missing or to record one."""
        from purser import db
        from purser.models import SecurityPrice

        symbol = f"V{uuid.uuid4().hex[:6].upper()}"
        with db.get_sessionmaker()() as session:
            session.add(
                SecurityPrice(
                    symbol=symbol, price_date=today(), source="manual", close=Decimal("25000")
                )
            )
            session.commit()
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "record_position",
            {
                "account": "assets.broker",
                "symbol": symbol,
                "quantity": "1000000000000",
                "as_of": today().isoformat(),
            },
        )
        assert not result.is_error
        payload = result.structured_content
        assert payload["value_out_of_range"] is True and payload["market_value"] is None
        assert payload["price"] == "25000"
        assert "check the share count" in payload["warning"]
        for text in (payload["warning"], result.content[0].text):
            assert "record_price" not in text and "no price" not in text
        listed = _mcp_raw(
            live_server.url, seeded_tokens["reader"], "list_holdings", {"account": "assets.broker"}
        )
        (entry,) = listed.structured_content["accounts"]
        assert entry["value_out_of_range"] == 1 and entry["no_price"] == 0
        (line,) = [p for p in entry["top"] if p["symbol"] == symbol]
        assert line["value_out_of_range"] is True
        assert "check the share count" in listed.content[0].text
        assert "no price" not in listed.content[0].text

    def test_record_position_needs_write_and_answers_in_three_tiers(
        self, broker: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        symbol = f"M{uuid.uuid4().hex[:6].upper()}"
        args = {
            "account": "assets.broker",
            "symbol": symbol,
            "quantity": "412.5",
            "as_of": today().isoformat(),
            "source_note": "broker holdings page",
        }
        (denied,) = _mcp_call(live_server.url, seeded_tokens["reader"], [("record_position", args)])
        assert "requires scope: write" in denied["error"]  # a tool error, never a draft
        result = _mcp_raw(live_server.url, seeded_tokens["operator"], "record_position", args)
        assert not result.is_error
        payload = result.structured_content
        assert payload["created"] is True and payload["quantity"] == "412.5"
        assert payload["market_value"] is None and "no price yet" in payload["warning"]
        assert "no price yet" in result.content[0].text

        (priced,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "record_price",
                    {"symbol": symbol.lower(), "date": today().isoformat(), "close": "10"},
                )
            ],
        )
        assert priced["accounts_revalued"] == 1 and priced["symbol"] == symbol
        (listed,) = _mcp_call(live_server.url, seeded_tokens["reader"], [("list_holdings", {})])
        (entry,) = [a for a in listed["accounts"] if a["account"] == "assets.broker"]
        assert entry["market_value"] == "4125.00" and entry["no_price"] == 0
        assert entry["top"] == [
            {
                "symbol": symbol,
                "quantity": "412.5",
                "market_value": "4125.00",
                "price": "10",
                "price_as_of": today().isoformat(),
            }
        ]

    def test_a_sold_out_position_is_never_on_a_stale_close(
        self, broker: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """Zero shares are valued on nothing: their old close is not stale,
        and the answer does not say it is."""
        symbol = f"Z{uuid.uuid4().hex[:6].upper()}"
        old = (today() - timedelta(days=30)).isoformat()
        _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [
                (
                    "record_position",
                    {"account": "assets.broker", "symbol": symbol, "quantity": "4", "as_of": old},
                ),
                ("record_price", {"symbol": symbol, "date": old, "close": "10"}),
            ],
        )
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "record_position",
            {
                "account": "assets.broker",
                "symbol": symbol,
                "quantity": "0",
                "as_of": today().isoformat(),
            },
        )
        assert not result.is_error
        assert result.structured_content["stale_price"] is False
        assert "stale" not in result.content[0].text

    def test_forty_symbols_stay_inside_the_budget(
        self, broker: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        from purser import db
        from purser.holdings import prices as price_service
        from purser.holdings import service as holdings_service

        with db.get_sessionmaker()() as session:
            for n in range(40):
                symbol = f"B{n:02d}{uuid.uuid4().hex[:5].upper()}"
                holdings_service.record_position(
                    session,
                    account_ref="assets.broker",
                    symbol=symbol,
                    quantity=Decimal(f"{n + 1}.123456"),
                    as_of=today(),
                    cost_basis=Decimal("100.00"),
                    token=None,
                )
                price_service.record_price(
                    session,
                    symbol=symbol,
                    price_date=today() - timedelta(days=n % 12),
                    close=Decimal(f"{n + 10}.654321"),
                    token=None,
                )
            session.commit()
        result = _mcp_raw(live_server.url, seeded_tokens["reader"], "list_holdings", {})
        payload = result.structured_content
        assert len(json.dumps(payload)) / 4 < 500, len(json.dumps(payload))
        (entry,) = payload["accounts"]
        assert entry["positions"] == 40
        assert payload["truncated"] is True and 0 < len(entry["top"]) < 40
        # The largest positions are the ones listed.
        values = [Decimal(p["market_value"]) for p in entry["top"]]
        assert values == sorted(values, reverse=True)
        assert entry["stale_price"] > 0
        assert result.content[0].type == "text"

        # One named account is complete through paging, and every page stays
        # inside the budget too (guardrail 6). Each row carries its basis.
        seen: list[dict] = []
        cursor: str | None = None
        pages = 0
        while pages == 0 or cursor is not None:
            args = {"account": "assets.broker"} | ({"cursor": cursor} if cursor else {})
            result = _mcp_raw(live_server.url, seeded_tokens["reader"], "list_holdings", args)
            payload = result.structured_content
            assert len(json.dumps(payload)) / 4 < 500, len(json.dumps(payload))
            (entry,) = payload["accounts"]
            assert entry["top"], "a page always lists something while positions remain"
            assert payload["truncated"] is (payload["next_cursor"] is not None)
            assert payload["totals"] == {"market_value": entry["market_value"]}
            seen.extend(entry["top"])
            cursor = payload["next_cursor"]
            pages += 1
            if pages == 1:
                # A write between two pages (the agent corrects the first
                # page's close): keyset paging neither repeats nor skips.
                with db.get_sessionmaker()() as session:
                    price_service.record_price(
                        session,
                        symbol=entry["top"][0]["symbol"],
                        price_date=today(),
                        close=Decimal("99999.5"),
                        token=None,
                    )
                    session.commit()
        assert pages > 1 and len(seen) == 40
        assert len({p["symbol"] for p in seen}) == 40  # each position exactly once
        assert {p["cost_basis"] for p in seen} == {"100.00"}
        symbols = [p["symbol"] for p in seen]
        assert symbols == sorted(symbols)  # symbol order, across pages
        assert (
            "call again with cursor"
            in _mcp_raw(
                live_server.url,
                seeded_tokens["reader"],
                "list_holdings",
                {"account": "assets.broker"},
            )
            .content[0]
            .text
        )

    def test_paging_cursors_are_checked(
        self, broker: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """A cursor without an account is a tool error; a cursor past the
        last symbol is an empty last page."""
        result = _mcp_raw(
            live_server.url, seeded_tokens["reader"], "list_holdings", {"cursor": "ACME"}
        )
        assert result.is_error
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["reader"],
            "list_holdings",
            {"account": "assets.broker", "cursor": "ZZZZ"},
        )
        assert not result.is_error
        payload = result.structured_content
        assert payload["accounts"][0]["top"] == [] and payload["next_cursor"] is None

    def test_a_named_closed_account_is_marked_and_left_out_of_totals(
        self, seeded_tokens: dict[str, str], live_server: LiveServer, admin_client: TestClient
    ) -> None:
        """A closed account's last set no longer counts in net worth, so the
        single-account answer says it is closed and leaves it out of totals."""
        from purser import db
        from purser.models import HoldingsSnapshot

        account_id = admin_client.post(
            "/accounts", json={"name": "Old Plan", "type": "brokerage", "path": "assets.oldplan"}
        ).json()["id"]
        with db.get_sessionmaker()() as session:
            session.add(
                HoldingsSnapshot(
                    account_id=uuid.UUID(account_id),
                    as_of=today() - timedelta(days=3),
                    symbol="ACME",
                    quantity=Decimal("10"),
                    market_value=Decimal("1234.5600"),
                    source="feed",
                )
            )
            session.commit()
        resp = admin_client.post(f"/accounts/{account_id}/close", json={})
        assert resp.status_code == 200, resp.text
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["reader"],
            "list_holdings",
            {"account": "assets.oldplan"},
        )
        assert not result.is_error
        payload = result.structured_content
        (entry,) = payload["accounts"]
        assert entry["closed"] is True and entry["market_value"] == "1234.56"
        assert payload["totals"] == {"market_value": "0.00"}
        assert "closed" in result.content[0].text

    def test_categories_never_list_the_securities_account(
        self,
        broker: str,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        client: TestClient,
    ) -> None:
        """equity.securities is virtual but not a category (decision 103):
        list_categories and describe leave it out once a trade booked to it."""
        resp = client.post(
            f"/accounts/{broker}/positions",
            json={
                "symbol": "ACME",
                "quantity": "5",
                "as_of": (today() - timedelta(days=30)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        sale_day = today() - timedelta(days=10)
        while sale_day.weekday() >= 4:
            sale_day -= timedelta(days=1)
        resp = client.post(
            f"/positions/{resp.json()['id']}/events",
            json={
                "kind": "sell",
                "occurred_on": sale_day.isoformat(),
                "quantity": "1",
                "price": "9",
            },
        )
        assert resp.status_code == 201, resp.text
        categories, described = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("list_categories", {}), ("describe", {})],
        )
        listed = json.dumps(categories)
        assert "expenses.dining" in listed and "equity.securities" not in listed
        assert "equity.securities" not in described["categories"]


class TestRecordSale:
    """record_sale (#390 phase 1b, decision 103): the MCP twin of REST
    POST /positions/{id}/events kind sell — the same service path, so the
    same validation, double-count refusal, link and audit row. Synthetic
    data only."""

    SYMBOL = "ACMEX"

    @staticmethod
    def _trade_day(days: int) -> date:
        """A Monday-to-Thursday date about ``days`` ago, so T+1 is the next day."""
        day = today() - timedelta(days=days)
        while day.weekday() >= 4:
            day -= timedelta(days=1)
        return day

    @pytest.fixture
    def plan(self, seeded_tokens: dict[str, str], admin_client: TestClient) -> str:
        """A hand-tracked brokerage account holding 40 shares."""
        resp = admin_client.post(
            "/accounts", json={"name": "Plan", "type": "brokerage", "path": "assets.saleplan"}
        )
        account_id = resp.json()["id"]
        resp = admin_client.patch(f"/accounts/{account_id}", json={"holdings_source": "manual"})
        assert resp.status_code == 200, resp.text
        resp = admin_client.post(
            f"/accounts/{account_id}/positions",
            json={
                "symbol": self.SYMBOL,
                "quantity": "40",
                "as_of": (today() - timedelta(days=60)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        return account_id

    def _args(self, **over: Any) -> dict[str, Any]:
        return {
            "account": "assets.saleplan",
            "symbol": self.SYMBOL.lower(),
            "quantity": "10",
            "price": "100",
            "trade_date": self._trade_day(10).isoformat(),
            **over,
        }

    @staticmethod
    def _footprint() -> dict[str, int]:
        """Rows a sale writes: everything but MCP's own per-call audit row."""
        from sqlalchemy import func, select

        from purser import db
        from purser.models import (
            AuditLog,
            Event,
            HoldingsSnapshot,
            PositionEvent,
            Posting,
            Transaction,
        )

        with db.get_sessionmaker()() as session:

            def count(model: Any, *where: Any) -> int:
                return int(
                    session.execute(
                        select(func.count()).select_from(model).where(*where)
                    ).scalar_one()
                )

            return {
                "position_events": count(PositionEvent),
                "transactions": count(Transaction),
                "postings": count(Posting),
                "events": count(Event),
                "snapshots": count(HoldingsSnapshot),
                "audit_changes": count(AuditLog, AuditLog.action.not_like("mcp.%")),
            }

    @staticmethod
    def _feed_row(amount: str, on: date) -> str:
        """The broker's own copy of the sale's cash, imported from the feed."""
        from purser import db, ledger
        from purser.core import ledger as core

        with db.get_sessionmaker()() as session:
            groceries = ledger.account_by_path(session, "expenses.groceries")
            row = ledger.create_flat_transaction(
                session,
                account_ref="assets.saleplan",
                category_ref=str(groceries.id),
                amount=Decimal(amount),
                date=on,
                description="SOLD SHARES",
                requested_status=core.Status.POSTED,
                origin=core.Origin.IMPORT,
                token=None,
                content_hash=f"test-{uuid.uuid4().hex}",
            )
            session.commit()
            return str(row.id)

    def test_a_sale_posts_its_proceeds_and_answers_in_three_tiers(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        trade = self._trade_day(10)
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "record_sale",
            self._args(fees="4.95", note="sold to fund a transfer"),
        )
        assert not result.is_error, result.content
        payload = result.structured_content
        settle = trade  # the cash posts on the trade date
        assert payload["position"] == {
            "position_id": payload["position"]["position_id"],
            "symbol": self.SYMBOL,
            "quantity_before": "40",
            "quantity_after": "30",
        }
        assert uuid.UUID(payload["position"]["position_id"])
        assert payload["cash"]["amount"] == "995.05"
        assert payload["cash"]["settle_on"] == settle.isoformat()
        assert payload["cash"]["transaction_id"] is not None
        assert payload["linked"] is False and payload["dry_run"] is False
        assert payload["event_id"] is not None and "already_recorded" not in payload
        assert result.content[0].text.startswith(f"Sold 10 {self.SYMBOL} on assets.saleplan")
        assert len(json.dumps(payload)) / 4 < 500  # guardrail 6

        from purser import db, ledger
        from purser.models import AuditLog

        with db.get_sessionmaker()() as session:
            cash = ledger.get_transaction(session, uuid.UUID(payload["cash"]["transaction_id"]))
            legs = {p.account.path: Decimal(p.amount) for p in cash.postings}
            assert legs == {
                "assets.saleplan": Decimal("995.0500"),
                "equity.securities": Decimal("-995.0500"),
            }
            assert cash.origin == "system" and cash.date == settle
            # The service's own audit row, as over REST (before_after is
            # encrypted at rest, so it is read back, not queried).
            from sqlalchemy import select

            rows = session.execute(
                select(AuditLog).where(AuditLog.action == "position.record")
            ).scalars()
            (sold,) = [r for r in rows if (r.before_after or {})["after"].get("kind") == "sell"]
            assert sold.before_after["after"]["cash_transaction_id"] == str(cash.id)

    def test_a_dry_run_answers_and_writes_nothing(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        trade = self._trade_day(10)
        before = self._footprint()
        result = _mcp_raw(
            live_server.url, seeded_tokens["operator"], "record_sale", self._args(dry_run=True)
        )
        assert not result.is_error, result.content
        payload = result.structured_content
        assert payload == {
            "position": {
                "position_id": payload["position"]["position_id"],
                "symbol": self.SYMBOL,
                "quantity_before": "40",
                "quantity_after": "30",
            },
            "cash": {
                "amount": "1000.00",
                "settle_on": trade.isoformat(),
                "transaction_id": None,
            },
            "linked": False,
            "dry_run": True,
            "event_id": None,
            "already_recorded": None,
            "cash_probe_overridden": None,
        }
        assert result.content[0].text.startswith("Dry run, nothing written")
        assert self._footprint() == before

    def test_the_cash_already_recorded_refusal_names_the_row_and_a_dry_run_reports_it(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        trade = self._trade_day(10)
        row = self._feed_row("1000.00", trade + timedelta(days=1))
        before = self._footprint()
        (refused,) = _mcp_call(
            live_server.url, seeded_tokens["operator"], [("record_sale", self._args())]
        )
        assert "cash_already_recorded" in refused["error"] and row in refused["error"]
        assert self._footprint() == before

        result = _mcp_raw(
            live_server.url, seeded_tokens["operator"], "record_sale", self._args(dry_run=True)
        )
        assert not result.is_error, result.content
        payload = result.structured_content
        assert payload["already_recorded"] == {
            "transaction_id": row,
            "date": (trade + timedelta(days=1)).isoformat(),
            "amount": "1000.00",
        }
        # The shares-only effect, and the cash the sale itself would move.
        assert payload["position"]["quantity_after"] == "30"
        assert payload["cash"]["amount"] == "1000.00" and payload["cash"]["transaction_id"] is None
        assert row in result.content[0].text and "would be refused" in result.content[0].text
        assert self._footprint() == before

    def test_transaction_id_links_the_row_the_account_already_shows(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        trade = self._trade_day(10)
        row = self._feed_row("998.00", trade + timedelta(days=2))
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "record_sale",
            self._args(transaction_id=row, fees="2"),  # 10 x 100 - 2: the row exactly
        )
        assert not result.is_error, result.content
        payload = result.structured_content
        assert payload["linked"] is True
        # The bank's amount and date: the linked row is the sale's cash.
        assert payload["cash"]["amount"] == "998.00"
        assert payload["cash"]["settle_on"] == (trade + timedelta(days=2)).isoformat()
        replacement = payload["cash"]["transaction_id"]
        assert replacement == row

        from purser import db, ledger, transaction_identity

        with db.get_sessionmaker()() as session:
            linked = ledger.get_transaction(
                session, transaction_identity.resolve(session, uuid.UUID(replacement))
            )
            assert {p.account.path for p in linked.postings} == {
                "assets.saleplan",
                "equity.securities",
            }

    def test_force_cash_posts_over_a_different_payment_of_that_amount(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        trade = self._trade_day(10)
        row = self._feed_row("1000.00", trade + timedelta(days=1))
        (refused,) = _mcp_call(
            live_server.url, seeded_tokens["operator"], [("record_sale", self._args())]
        )
        assert "cash_already_recorded" in refused["error"]
        assert "force_cash=true" in refused["error"] and f"transaction_id={row}" in refused["error"]
        overridden = {
            "transaction_id": row,
            "date": (trade + timedelta(days=1)).isoformat(),
            "amount": "1000.00",
        }
        # The dry run shows the row it would post over, as the call does.
        dry = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "record_sale",
            self._args(force_cash=True, dry_run=True),
        )
        assert not dry.is_error, dry.content
        assert dry.structured_content["cash_probe_overridden"] == overridden
        assert dry.structured_content["already_recorded"] is None
        assert row in dry.content[0].text and "force_cash" in dry.content[0].text
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "record_sale",
            self._args(force_cash=True),
        )
        assert not result.is_error, result.content
        cash = result.structured_content["cash"]
        assert cash["amount"] == "1000.00" and cash["transaction_id"] not in (None, row)
        assert result.structured_content["cash_probe_overridden"] == overridden
        assert row in result.content[0].text

    def test_a_read_token_is_refused(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        before = self._footprint()
        (denied,) = _mcp_call(
            live_server.url, seeded_tokens["reader"], [("record_sale", self._args())]
        )
        assert "requires scope: write" in denied["error"]  # a tool error, never a draft
        assert self._footprint() == before

    def test_reverse_position_event_undoes_a_wrong_sale(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """An agent that recorded a wrong sale undoes it over MCP: the shares
        come back and the sale's cash is corrected to zero."""
        sold = _mcp_raw(live_server.url, seeded_tokens["operator"], "record_sale", self._args())
        assert not sold.is_error, sold.content
        event_id = sold.structured_content["event_id"]
        cash_id = sold.structured_content["cash"]["transaction_id"]
        (denied,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("reverse_position_event", {"event_id": event_id})],
        )
        assert "requires scope: write" in denied["error"]
        result = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "reverse_position_event",
            {"event_id": event_id, "note": "recorded on the wrong date"},
        )
        assert not result.is_error, result.content
        payload = result.structured_content
        assert payload["reverses_id"] == event_id and payload["reversal_id"]
        assert payload["position"] == {
            "position_id": sold.structured_content["position"]["position_id"],
            "symbol": self.SYMBOL,
            "quantity_after": "40",
        }
        assert payload["cash"]["transaction_id"] == cash_id
        assert payload["cash"]["undone_by"] == cash_id
        assert result.content[0].text.startswith(f"Reversed the sell of 10 {self.SYMBOL}")
        cash_revision = live_revision_id(cash_id)
        assert cash_revision != cash_id and cash_revision not in result.content[0].text
        assert len(json.dumps(payload)) / 4 < 500  # guardrail 6

        from purser import db, ledger

        with db.get_sessionmaker()() as session:
            account = ledger.account_by_path(session, "assets.saleplan")
            assert ledger.account_balances(session, [account.id]).get(account.id) == 0
        (again,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [("reverse_position_event", {"event_id": event_id})],
        )
        assert "already reversed" in again["error"]

    def test_an_agent_reopens_a_closed_position_to_correct_its_last_sale(
        self,
        plan: str,
        seeded_tokens: dict[str, str],
        live_server: LiveServer,
        admin_client: TestClient,
    ) -> None:
        """A sale of every share, then the position closed: the reverse names
        the position and reopen_position, which reopens it over MCP."""
        sold = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "record_sale",
            self._args(quantity="40"),
        )
        assert not sold.is_error, sold.content
        position_id = sold.structured_content["position"]["position_id"]
        assert (
            admin_client.patch(f"/positions/{position_id}", json={"closed": True}).status_code
            == 200
        )
        event_id = sold.structured_content["event_id"]
        (refused,) = _mcp_call(
            live_server.url,
            seeded_tokens["operator"],
            [("reverse_position_event", {"event_id": event_id})],
        )
        assert position_id in refused["error"] and "reopen_position" in refused["error"]
        (denied,) = _mcp_call(
            live_server.url,
            seeded_tokens["reader"],
            [("reopen_position", {"position_id": position_id})],
        )
        assert "requires scope: write" in denied["error"]
        reopened = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "reopen_position",
            {"position_id": position_id},
        )
        assert not reopened.is_error, reopened.content
        assert reopened.structured_content == {
            "position_id": position_id,
            "symbol": self.SYMBOL,
            "account": "assets.saleplan",
            "quantity": "0",
        }
        reversed_ = _mcp_raw(
            live_server.url,
            seeded_tokens["operator"],
            "reverse_position_event",
            {"event_id": event_id},
        )
        assert not reversed_.is_error, reversed_.content
        assert reversed_.structured_content["position"]["position_id"] == position_id

    def test_the_call_and_its_dry_run_refuse_an_oversell_alike(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        """The share history is checked before the cash: with the feed's
        copy of the proceeds already on the account, the call used to answer
        cash_already_recorded and the dry run the oversell."""
        trade = self._trade_day(10)
        self._feed_row("5000.00", trade + timedelta(days=1))  # 50 x 100
        errors = []
        for dry_run in (False, True):
            (refused,) = _mcp_call(
                live_server.url,
                seeded_tokens["operator"],
                [("record_sale", self._args(quantity="50", dry_run=dry_run))],
            )
            errors.append(refused["error"])
        assert errors[0] == errors[1]
        assert trade.isoformat() in errors[0] and "cash_already_recorded" not in errors[0]

    def test_over_selling_is_refused_naming_the_date(
        self, plan: str, seeded_tokens: dict[str, str], live_server: LiveServer
    ) -> None:
        trade = self._trade_day(10)
        for dry_run in (False, True):
            (refused,) = _mcp_call(
                live_server.url,
                seeded_tokens["operator"],
                [("record_sale", self._args(quantity="50", dry_run=dry_run))],
            )
            assert trade.isoformat() in refused["error"] and "-10" in refused["error"]


def test_loan_tools_require_scopes_and_summarize_the_payoff(
    admin_client: TestClient,
    live_server: LiveServer,
    seeded_tokens: dict[str, str],
) -> None:
    result = admin_client.post(
        "/accounts",
        json={
            "name": "Example loan",
            "type": "loan",
            "path": "liabilities.example_loan",
        },
    )
    assert result.is_success, result.text
    account_id = result.json()["id"]
    opened = today() - timedelta(days=10)
    balance = admin_client.post(
        f"/accounts/{account_id}/value-changes",
        json={
            "as_of": opened.isoformat(),
            "amount": "-10000",
        },
    )
    assert balance.is_success, balance.text
    args = {
        "account": "liabilities.example_loan",
        "original_amount": "10000",
        "started_on": opened.isoformat(),
        "annual_rate": "6.25",
        "term_months": 36,
    }
    url = live_server.url
    reader, writer = seeded_tokens["reader"], seeded_tokens["proposer"]
    (denied,) = _mcp_call(url, reader, [("set_loan_terms", args)])
    assert "error" in denied
    (saved, changed) = _mcp_call(
        url,
        writer,
        [
            ("set_loan_terms", args),
            (
                "record_rate_change",
                {
                    "account": args["account"],
                    "annual_rate": "6.75",
                    "effective_on": (today() + timedelta(days=90)).isoformat(),
                },
            ),
        ],
    )
    assert saved["terms_set"] is True and changed["rate_recorded"] is True
    (no_read,) = _mcp_call(url, writer, [("loan_payoff", {"account": args["account"]})])
    assert "error" in no_read
    payoff, accounts, not_a_loan = _mcp_call(
        url,
        reader,
        [
            ("loan_payoff", {"account": args["account"], "extra": "50"}),
            ("list_accounts", {}),
            ("loan_payoff", {"account": "assets.checking"}),
        ],
    )
    assert payoff["what_if"]["interest_less"] != "0.00"
    assert payoff["projected_payoff_on"]
    assert "curves" not in payoff
    assert "error" in not_a_loan
    listed = accounts["result"] if isinstance(accounts, dict) else accounts
    loan = next(row for row in listed if row["id"] == account_id)
    assert Decimal(loan["loan_annual_rate"]) == Decimal("6.25")
    assert loan["loan_projected_payoff_on"] == payoff["projected_payoff_on"]


def test_loan_payoff_warns_when_the_balance_grows(
    admin_client: TestClient,
    live_server: LiveServer,
    seeded_tokens: dict[str, str],
) -> None:
    account = "liabilities.example_loan"
    opened = today() - timedelta(days=15)
    loan = admin_client.post(
        "/accounts", json={"type": "loan", "name": "Example loan", "path": account}
    )
    assert loan.is_success, loan.text
    root = f"/accounts/{loan.json()['id']}"
    assert admin_client.post(
        root + "/value-changes",
        json={
            "as_of": opened.isoformat(),
            "amount": "-10000",
        },
    ).is_success
    assert admin_client.put(
        root + "/loan-terms",
        json={
            "started_on": opened.isoformat(),
            "original_amount": "10000",
            "annual_rate": "12",
            "term_months": 36,
            "required_payment": "50",
        },
    ).is_success
    (result,) = _mcp_call(
        live_server.url, seeded_tokens["reader"], [("loan_payoff", {"account": account})]
    )
    (comparison,) = result["comparison"]
    assert comparison["balance_grows"] is True
    assert "projected_payoff_on" not in result


def test_list_accounts_reads_a_consistent_payoff_during_a_date_edit(
    admin_client: TestClient,
    live_server: LiveServer,
    seeded_tokens: dict[str, str],
    pinned_clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from purser import balances

    pinned_clock.set(datetime(2026, 12, 12, 12, tzinfo=UTC))
    account = "liabilities.example_loan"
    loan = admin_client.post(
        "/accounts", json={"type": "loan", "name": "Example loan", "path": account}
    )
    assert loan.is_success, loan.text
    loan_id = loan.json()["id"]
    root = f"/accounts/{loan_id}"
    assert admin_client.post(
        root + "/value-changes",
        json={
            "as_of": "2026-12-01",
            "amount": "-1500",
        },
    ).is_success
    assert admin_client.put(
        root + "/loan-terms",
        json={
            "started_on": "2026-12-01",
            "first_payment_on": "2027-01-01",
            "original_amount": "1500",
            "annual_rate": "0",
            "term_months": 3,
            "required_payment": "500",
        },
    ).is_success
    transfer = admin_client.post(
        "/transactions/transfer",
        json={
            "from_account": "assets.checking",
            "to_account": account,
            "amount": "500",
            "date": today().isoformat(),
            "status": "pending",
        },
    )
    assert transfer.is_success, transfer.text
    tx_id = transfer.json()["id"]
    original_asof = balances.balance_asof
    changed = False

    def move_payment_after_read(session, account_id, as_of):
        nonlocal changed
        value = original_asof(session, account_id, as_of)
        if str(account_id) == loan_id and not changed:
            changed = True
            edit = admin_client.patch(f"/transactions/{tx_id}", json={"date": "2026-12-20"})
            assert edit.is_success, edit.text
        return value

    monkeypatch.setattr(balances, "balance_asof", move_payment_after_read)
    (accounts,) = _mcp_call(live_server.url, seeded_tokens["reader"], [("list_accounts", {})])
    listed = accounts["result"] if isinstance(accounts, dict) else accounts
    row = next(row for row in listed if row["id"] == loan_id)
    assert changed
    assert row["loan_projected_payoff_on"] == "2027-02-01"


def test_shared_payee_correction_over_mcp(
    seeded_tokens: dict[str, str], live_server: LiveServer
) -> None:
    (found,) = _mcp_call(
        live_server.url, seeded_tokens["reader"], [("find_payees", {"q": "various"})]
    )
    [payee] = found["items"]
    assert payee["payee"] == "Various Restaurants"
    change = {"payee_id": payee["id"], "expected": payee["payee"], "payee": "Various Dining"}
    (denied,) = _mcp_call(
        live_server.url, seeded_tokens["reader"], [("correct_payee_display_name", change)]
    )
    assert "requires scope: write" in denied["error"]
    edited, private_edit, shown = _mcp_call(
        live_server.url,
        seeded_tokens["agent"],
        [
            ("correct_payee_display_name", change),
            ("correct_payee_display_name", {**change, "withhold": ["payee"]}),
            ("find_payees", {"q": "various", "withhold": ["payee"]}),
        ],
    )
    assert edited == {"id": payee["id"], "payee": "Various Dining", "aliases": 0, "corrected": True}
    assert private_edit["payee"] == shown["items"][0]["payee"]
    assert private_edit["withheld"] == ["payee"]
    assert shown["items"][0]["payee"].startswith("py_")
    assert "Various" not in str(shown)
