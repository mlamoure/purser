# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Tool titles and behaviour hints (issue #718, decision 147).

Every tool publishes a title and all four MCP hints from one table,
``purser/mcp/toolmeta.py``. These tests pin the table to the registry, the
import-time error for a tool without an entry, the wire form, and the two
claims a host acts on without asking:

- read-only: every ``kind="read"`` tool is called against a seeded instance,
  and no table changes except the tool's own audit call row (and the token's
  ``last_used_at`` and the agent last-heard checkpoint);
- idempotent: every tool published idempotent is called twice with the same
  arguments, and the second call changes no table but the audit log. Two
  need a bank feed and are proven where the feed harness lives
  (``FEED_PROVEN``).
"""

import asyncio
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser.mcp import toolmeta
from tests.conftest import MCP_HTTP_TIMEOUT, today
from tests.test_agent_requests import create_request
from tests.test_mcp import LiveServer, live_server  # noqa: F401 (fixture re-export)
from tests.test_privacy import (  # noqa: F401 (fixture re-export)
    SPLIT_CASH,
    _call_all,
    _read_calls,
    payee_display_edit,
    seeded,
)

# Idempotent tools whose repeat needs a bank feed: proven by these tests.
FEED_PROVEN = {
    "disconnect_bank_feed": (
        "tests/test_mcp.py::TestMcpServer::test_bank_feed_tools_explain_and_confirm_disconnection"
    ),
    "set_starting_balance": (
        "tests/test_starting_balance.py::TestMcp::test_the_tool_sets_repeats_and_removes"
    ),
    "map_feed_accounts": "tests/test_feed_mapping.py::TestMcp::test_plan_then_apply_over_mcp",
    "mark_cleared": "tests/test_clearing_marks.py::TestMcp::test_mark_cleared_over_mcp",
}


# A token with read scope can participate in the conversation (decision 282).
# These writes change the request, so MCP clients still see readOnlyHint=False.
READ_SCOPED_MUTATIONS = {
    "claim_agent_request",
    "post_agent_activity",
    "answer_agent_request",
    "release_agent_request",
}


def _registry() -> dict[str, Any]:
    from purser.mcp.server import mcp

    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def _hints(name: str) -> dict[str, Any]:
    wire = _registry()[name].to_mcp_tool().model_dump(by_alias=True, exclude_none=True)
    return dict(wire["annotations"])


def _fingerprint(engine: Engine, *, skip_audit: bool) -> dict[str, str]:
    """One digest per public table, order-independent. Left out: audit
    receipts, the audit log's call rows (``mcp.*``; the whole log when
    ``skip_audit``), the token's last_used_at, and agent presence."""
    out: dict[str, str] = {}
    with engine.connect() as conn:
        tables = conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).scalars()
        for table in list(tables):
            if table == "audit_receipts" or (skip_audit and table == "audit_log"):
                continue
            where = ""
            if table == "audit_log":
                where = " WHERE action NOT LIKE 'mcp.%'"
            elif table == "app_settings":
                where = " WHERE key <> 'agent_ui_last_heard'"
            row = "(to_jsonb(x) - 'last_used_at')" if table == "api_tokens" else "x"
            out[table] = conn.execute(
                text(
                    f"SELECT md5(coalesce(string_agg(md5({row}::text), '' "
                    f"ORDER BY md5({row}::text)), '')) FROM \"{table}\" x{where}"
                )
            ).scalar_one()
    return out


def _changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(t for t in after if after[t] != before.get(t))


class TestTable:
    def test_every_tool_has_an_entry_and_every_entry_a_tool(self) -> None:
        assert set(toolmeta.TOOLS) == set(_registry())

    def test_titles_are_distinct_display_names(self) -> None:
        titles = [meta.title for meta in toolmeta.TOOLS.values()]
        assert len(set(titles)) == len(titles)
        assert all(t and t[0].isupper() and len(t) <= 40 for t in titles), titles

    def test_a_tool_without_an_entry_fails_at_import(self) -> None:
        from purser.mcp._registry import EMITS, audited_tool
        from purser.privacy import NOTHING

        async def not_in_the_table() -> dict[str, Any]:
            return {}

        with pytest.raises(LookupError) as err:
            audited_tool(kind="write", entity="system", scope="write", emits=NOTHING)(
                not_in_the_table
            )
        message = str(err.value)
        assert "'not_in_the_table'" in message
        assert "tests/test_mcp_toolmeta.py" in message  # the file that declares it
        assert "purser/mcp/toolmeta.py" in message
        assert '"not_in_the_table": write("<Title>", destructive=<bool>' in message
        assert "not_in_the_table" not in EMITS and "not_in_the_table" not in _registry()

    def test_an_entry_of_the_other_kind_fails_at_import(self) -> None:
        from purser.mcp._registry import tool_annotations

        with pytest.raises(TypeError, match=r"is kind='read'.*make it read\(\.\.\.\)"):
            tool_annotations("trigger_sync", "read", "purser/mcp/tools_write.py")
        with pytest.raises(TypeError, match=r"is kind='write'.*make it write\(\.\.\.\)"):
            tool_annotations("describe", "write", "purser/mcp/tools_read.py")

    def test_no_write_tool_is_published_read_only(self) -> None:
        from purser.mcp._registry import SCOPES

        # Importing the server registers every tool: do it before reading
        # SCOPES, or the first _hints call grows it mid-loop when this test is
        # the first in its worker to import the server.
        _registry()
        for name, scope in SCOPES.items():
            hints = _hints(name)
            if name in READ_SCOPED_MUTATIONS:
                assert scope == "read"
            assert hints["readOnlyHint"] is (
                scope == "read" and name not in READ_SCOPED_MUTATIONS
            ), name
            if hints["readOnlyHint"]:
                assert hints["destructiveHint"] is False and hints["idempotentHint"] is True


class TestWire:
    def test_tools_list_carries_title_and_all_four_hints_in_name_order(
        self, live_server: LiveServer, admin_client: TestClient
    ) -> None:
        token = admin_client.post("/tokens", json={"name": "lister", "scopes": ["read"]}).json()[
            "token"
        ]

        async def run() -> tuple[Any, list[Any]]:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client

            async with (
                httpx2.AsyncClient(
                    headers={"Authorization": f"Bearer {token}"}, timeout=MCP_HTTP_TIMEOUT
                ) as http,
                streamable_http_client(f"{live_server.url}/mcp", http_client=http) as (r, w),
                ClientSession(r, w) as session,
            ):
                init = await session.initialize()
                return init.server_info, (await session.list_tools()).tools

        server_info, tools = asyncio.run(run())
        assert server_info.title == "Purser"
        assert [i.mime_type for i in server_info.icons] == ["image/svg+xml", "image/png"]
        assert all(i.src.startswith("data:image/") for i in server_info.icons)
        names = [t.name for t in tools]
        assert names == sorted(names) and set(names) == set(toolmeta.TOOLS)
        for tool in tools:
            meta = toolmeta.TOOLS[tool.name]
            assert tool.title == meta.title
            hints = tool.annotations
            assert hints is not None and hints.title == meta.title
            for hint in ("read_only_hint", "destructive_hint", "idempotent_hint"):
                assert isinstance(getattr(hints, hint), bool), (tool.name, hint)
            assert hints.open_world_hint is meta.open_world


def _extra_read_calls(seeded: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The read tools the privacy canary does not call."""
    return [
        ("feed_status", {}),
        ("account_balance", {"account": "assets.checking"}),
        ("account_equity", {"account": "assets.house"}),
        ("list_categories", {}),
        ("list_tags", {}),
        ("search_docs", {"query": "budget"}),
        ("present", {"transaction_ids": seeded["tx_ids"][:2], "note": "two rows"}),
        ("list_holdings", {}),
        ("list_holdings", {"account": "assets.broker"}),
        ("realized_gains", {"account": "assets.broker", "year": today().year}),
        ("read_skill", {"name": "budgets"}),
        ("get_transaction_history", {"transaction_id": seeded["tx_ids"][0]}),
        ("preview_link_rule", {"transaction_ids": seeded["tx_ids"][:2]}),
        ("investment_performance", {"by": "account"}),
        ("asset_mix", {"location": "group"}),
        ("sell_estimate", {"account": "assets.broker", "symbol": "CNRB", "quantity": "1"}),
    ]


class TestReadOnly:
    def test_read_tools_write_nothing_but_their_audit_row(
        self,
        seeded: dict[str, Any],
        live_server: LiveServer,
        migrated_engine: Engine,
        admin_client: TestClient,
    ) -> None:
        token = seeded["token"]
        agent_request_id = create_request(admin_client)["id"]
        calls = [
            (tool, args)
            for tool, args in _read_calls(seeded) + _extra_read_calls(seeded)
            if _hints(tool)["readOnlyHint"]
        ]
        # read_series reads what another call hands out.
        [forecast] = _call_all(
            live_server.url,
            token,
            [("forecast_balance", {"account": "assets.checking", "days": 30})],
        )
        calls.extend(
            [
                ("read_series", {"uri": forecast["structured"]["daily_uri"]}),
                ("list_agent_requests", {}),
                ("agent_request_changes", {"id": agent_request_id}),
            ]
        )
        read_only = {name for name in toolmeta.TOOLS if _hints(name)["readOnlyHint"]}
        assert {tool for tool, _ in calls} == read_only

        for tool, args in calls:
            before = _fingerprint(migrated_engine, skip_audit=False)
            [answer] = _call_all(live_server.url, token, [(tool, args)])
            assert not answer["error"], (tool, answer["text"])
            assert _changed(before, _fingerprint(migrated_engine, skip_audit=False)) == [], tool


Step = tuple[str, dict[str, Any] | Callable[[], dict[str, Any]]]


class TestIdempotent:
    def test_a_repeat_changes_nothing_more(
        self,
        seeded: dict[str, Any],
        live_server: LiveServer,
        migrated_engine: Engine,
        admin_client: TestClient,
    ) -> None:
        token = seeded["token"]
        url = live_server.url
        got: dict[str, Any] = {}

        def call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            [answer] = _call_all(url, token, [(tool, args)])
            assert not answer["error"], (tool, answer["text"])
            structured = answer["structured"]
            return structured if structured is not None else json.loads(answer["text"][0])

        # Setup the repeats need, through tools that are not under test.
        call(
            "split_transaction",
            {
                "transaction_id": seeded["tx_ids"][3],
                "lines": [
                    {"category": "expenses.dining", "amount": "-60.00"},
                    {"category": "expenses.groceries", "amount": "-1.29"},
                ],
            },
        )
        # A split entry on the card, for keep_split_entries and unmerge (#1042).
        call(
            "split_transaction",
            {
                "transaction_id": seeded["tx_ids"][6],
                "lines": [
                    {"category": "expenses.dining", "amount": "-50.00"},
                    {"category": "[liabilities.card]", "amount": "-43.17"},
                ],
            },
        )
        recount = call(
            "record_position",
            {
                "account": "assets.broker",
                "symbol": "CNRY",
                "quantity": "12",
                "as_of": (today() - timedelta(days=5)).isoformat(),
            },
        )
        emptied = call(
            "record_position",
            {
                "account": "assets.broker",
                "symbol": "CNRZ",
                "quantity": "0",
                "as_of": (today() - timedelta(days=5)).isoformat(),
            },
        )
        resp = admin_client.patch(f"/positions/{emptied['position_id']}", json={"closed": True})
        assert resp.status_code == 200, resp.text
        second = admin_client.get(f"/schedules/{seeded['schedules'][1]}").json()
        lots = {
            "account": "assets.broker",
            "as_of": (today() - timedelta(days=3)).isoformat(),
            "completeness": "partial",
            "captured_at": "2026-11-01T15:00:00+00:00",
            "source_note": "synthetic holdings page",
            "positions": [
                {
                    "symbol": "CNRY",
                    "lots": [
                        {
                            "external_ref": "SYN-LOT-1",
                            "acquired_on": (today() - timedelta(days=200)).isoformat(),
                            "quantity": "4",
                            "basis_per_share": "9.50",
                            "acquisition": "buy",
                        }
                    ],
                }
            ],
        }
        awards = {
            "account": "assets.broker",
            "as_of": (today() - timedelta(days=3)).isoformat(),
            "captured_at": "2026-11-01T16:00:00+00:00",
            "completeness": "complete",
            "awards": [
                {
                    "grant_ref": "SYN-GRANT-1",
                    "symbol": "CNRY",
                    "granted_on": "2025-02-01",
                    "granted_quantity": "20",
                    "plan": "Synthetic award plan",
                    "schedule": [
                        {
                            "vest_date": (today() - timedelta(days=2)).isoformat(),
                            "quantity": "10",
                        },
                        {
                            "vest_date": (today() + timedelta(days=120)).isoformat(),
                            "quantity": "10",
                        },
                    ],
                }
            ],
        }

        def commit(tool: str, capture: dict[str, Any]) -> Callable[[], dict[str, Any]]:
            """Previewed just before the commit: earlier steps move the holdings."""

            def args() -> dict[str, Any]:
                plan = call(tool, capture)
                return {**capture, "dry_run": False, "expect_hash": plan["plan_hash"]}

            return args

        def closed_lot() -> dict[str, Any]:
            """A closed lot of its own, recorded by a closed-only capture."""
            from sqlalchemy import text

            # Closed lots are a feed account's record of a sale (decision 366).
            made = admin_client.post(
                "/accounts",
                json={"name": "Feed broker", "type": "brokerage", "path": "assets.cnr_feed"},
            )
            assert made.status_code == 201, made.text
            capture = {
                "account": "assets.cnr_feed",
                "as_of": (today() - timedelta(days=3)).isoformat(),
                "completeness": "partial",
                "captured_at": "2026-11-01T17:00:00+00:00",
                "positions": [
                    {
                        "symbol": "CNRC",
                        "lots": [],
                        "closed": [
                            {
                                "acquired_on": (today() - timedelta(days=500)).isoformat(),
                                "sold_on": (today() - timedelta(days=30)).isoformat(),
                                "quantity": "2",
                                "proceeds": "30.00",
                                "cost_basis": "20.00",
                            }
                        ],
                    }
                ],
            }
            plan = call("upsert_lots", capture)
            call("upsert_lots", {**capture, "dry_run": False, "expect_hash": plan["plan_hash"]})
            with migrated_engine.connect() as conn:
                found = conn.execute(
                    text(
                        "SELECT id FROM lot_dispositions WHERE capture_id IS NOT NULL "
                        "ORDER BY created_at DESC LIMIT 1"
                    )
                ).scalar()
            return {"disposition_id": str(found)}

        def lot_id() -> dict[str, Any]:
            page = call("list_lots", {"account": "assets.broker", "symbol": "CNRY"})
            return {"lot_id": page["lots"][0]["lot_id"]}

        def future_vest() -> dict[str, Any]:
            page = call("list_awards", {"account": "assets.broker", "award": "SYN-GRANT-1"})
            vest = next(v for v in page["vests"] if v["status"] == "scheduled")
            return {"vest_id": vest["vest_id"], "status": "forfeited"}

        # Setup: reconcile_account is not idempotent (a repeat records the
        # reconciliation and its event again, decision 215), but its adjustment
        # is what accept_reconciliation_adjustment repeats on.
        reconciled = call(
            "reconcile_account",
            {
                "account": "assets.checking",
                "as_of": today().isoformat(),
                "statement_balance": "4000.00",
            },
        )

        # Four planned one-time payments for the late-bill tools (#1188).
        planned = []
        for n in range(4):
            made = admin_client.post(
                "/schedules",
                json={
                    "account": "assets.checking",
                    "category": "expenses.groceries",
                    "once": True,
                    "dtstart": (today() - timedelta(days=2)).isoformat(),
                    "amount": f"-{n + 11}.00",
                    "payee": f"Example Planned {n}",
                    "autopost_policy": "wait_for_match",
                },
            )
            assert made.status_code == 201, made.text
            (instance,) = admin_client.get(f"/schedules/{made.json()['id']}").json()["instances"]
            planned.append(instance["transaction_id"])

        to_answer = create_request(admin_client)["id"]
        to_release = create_request(admin_client)["id"]
        release_claim = call("claim_agent_request", {"id": to_release})

        terms = {
            "account": "liabilities.example_loan",
            "started_on": (today() - timedelta(days=20)).isoformat(),
            "original_amount": "10000.00",
            "annual_rate": "6.25",
            "term_months": 48,
        }
        steps: list[Step] = [
            ("set_loan_terms", terms),
            (
                "record_rate_change",
                {
                    "account": terms["account"],
                    "annual_rate": "6.50",
                    "effective_on": (today() + timedelta(days=60)).isoformat(),
                },
            ),
            ("claim_agent_request", {"id": to_answer}),
            (
                "answer_agent_request",
                lambda: {
                    "id": to_answer,
                    "claim_id": got["claim_agent_request"]["claim_id"],
                    "text": "I checked the ledger.",
                },
            ),
            ("release_agent_request", {"id": to_release, "claim_id": release_claim["claim_id"]}),
            # A repeat is refused: the row is no longer open (decision 231).
            ("settle_expected", {"transaction_id": planned[0], "amount": "-11.40"}),
            # A repeat moves nothing: the row already has that date.
            (
                "reschedule_expected",
                {
                    "transaction_id": planned[1],
                    "date": (today() + timedelta(days=1)).isoformat(),
                },
            ),
            # A repeat writes nothing: the reminder is already for tomorrow.
            ("remind_tomorrow", {"transaction_id": planned[2]}),
            ("enter_instance", {"transaction_id": planned[3]}),
            (
                "accept_reconciliation_adjustment",
                {"transaction_id": reconciled["adjustment_tx_id"]},
            ),
            ("reverse_value_change", {"transaction_id": seeded["value_change"]}),
            # A repeat writes nothing: the memo is already that text (#1487).
            ("set_memo", {"transaction_id": seeded["tx_ids"][0], "memo": "Synthetic note"}),
            # A repeat is refused: the name is taken (#1728).
            ("create_tag", {"name": "Maine trip"}),
            # A repeat writes nothing: the transactions already have it.
            ("set_tags", {"transaction_ids": seeded["tx_ids"][:2], "add": ["Maine trip"]}),
            ("match", {"expected_id": seeded["late_bill"], "posted_id": seeded["tx_ids"][5]}),
            ("unsplit_transaction", {"transaction_id": seeded["tx_ids"][3]}),
            # A repeat is refused: the entry is already kept, then the keep
            # already ended (#1042).
            ("keep_split_entries", {"entries": [{"transaction_id": seeded["tx_ids"][6]}]}),
            ("unmerge", lambda: {"merge_id": got["keep_split_entries"]["merge_id"]}),
            # A repeat answers unchanged (pending) or refused (a corrected
            # posted row): nothing more is written (#797).
            (
                "categorize_transactions",
                {"transaction_ids": seeded["tx_ids"][1:3], "category": "expenses.groceries"},
            ),
            # A repeat is refused: the row is already voided (decision 174).
            (
                "void_transaction",
                {"transaction_id": seeded["tx_ids"][7], "note": "test row"},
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
            ("skip_instance", {"transaction_id": second["instances"][1]["transaction_id"]}),
            ("update_schedule", {"schedule_id": seeded["schedules"][1], "amount": "-25.00"}),
            ("end_schedule", {"schedule_id": seeded["schedules"][0], "action": "pause"}),
            ("end_schedule", {"schedule_id": seeded["schedules"][0], "action": "resume"}),
            ("end_schedule", {"schedule_id": seeded["schedules"][0], "action": "end"}),
            ("update_account", {"account": "assets.checking", "name": "Everyday", "hidden": True}),
            ("set_symbol_settings", {"symbol": "SYNCOIN", "kind": "crypto", "coinbase": ""}),
            ("set_target_mix", {"group": "other", "mix": {"us_stocks": "60", "bonds": "40"}}),
            ("reverse_position_event", {"event_id": recount["event_id"]}),
            ("reopen_position", {"position_id": emptied["position_id"]}),
            (
                "record_position_events",
                commit(
                    "record_position_events",
                    {
                        "account": "assets.broker",
                        "symbol": "CNBT",
                        "note": "synthetic history",
                        "events": [
                            {
                                "kind": "buy",
                                "occurred_on": (today() - timedelta(days=9)).isoformat(),
                                "quantity": "3",
                            },
                            {
                                "kind": "sell",
                                "occurred_on": (today() - timedelta(days=4)).isoformat(),
                                "quantity": "1",
                                "proceeds_to": "none",
                            },
                        ],
                    },
                ),
            ),
            ("upsert_lots", commit("upsert_lots", lots)),
            ("void_lot", lot_id),
            ("void_closed_lot", closed_lot),
            ("upsert_awards", commit("upsert_awards", awards)),
            (
                "record_vest",
                {
                    "account": "assets.broker",
                    "award": "SYN-GRANT-1",
                    "vest_date": (today() - timedelta(days=2)).isoformat(),
                    "gross_quantity": "10",
                    "withheld_quantity": "3",
                    "fmv": "11.00",
                },
            ),
            ("update_award_vest", future_vest),
            (
                "dispose_asset",
                {"account": "assets.house", "as_of": today().isoformat()},
            ),  # The sale closed it. A repeat is refused: the account is open.
            ("reopen_account", {"account": "assets.house"}),
            ("correct_payee_display_name", payee_display_edit(admin_client)),
        ]
        idempotent_writes = {
            name
            for name in toolmeta.TOOLS
            if not _hints(name)["readOnlyHint"] and _hints(name)["idempotentHint"]
        }
        assert {tool for tool, _ in steps} | set(FEED_PROVEN) == idempotent_writes

        for tool, spec in steps:
            args = spec() if callable(spec) else spec
            got[tool] = call(tool, args)
            before = _fingerprint(migrated_engine, skip_audit=True)
            [again] = _call_all(url, token, [(tool, args)])  # refused or a no-op
            after = _fingerprint(migrated_engine, skip_audit=True)
            assert _changed(before, after) == [], (tool, again["text"])

    def test_the_feed_tools_are_proven_where_the_feed_harness_lives(self) -> None:
        from pathlib import Path

        root = Path(__file__).parent.parent
        for tool, where in FEED_PROVEN.items():
            path, cls, test = where.split("::")
            source = (root / path).read_text()
            assert f"class {cls}" in source and f"def {test}(" in source, where
            assert f'"{tool}"' in source, where
