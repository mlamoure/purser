# ruff: noqa: F811  (pytest fixtures re-exported from sibling modules)
"""Keep names its account when a split's lines book to several (#1478,
decision 408).

A paycheck split on one fed account with account lines to two other fed
accounts waits on each for its bank row. Keep could not say which account's
line the feed will never send: the request had no account, and the refusal
asked for one. Synthetic data only, dated from the pinned clock.
"""

import uuid
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import db, ledger
from purser.models import AuditLog
from tests import test_mcp
from tests.test_bank_snapshot import (
    PATH,
    _token,
    connected,  # noqa: F401 (fixture re-export)
)
from tests.test_clearing_marks import _ok, _row

live_server = test_mcp.live_server
SAVINGS, PLAN = "assets.example_savings", "assets.example_plan"


def _fed(connection_id: uuid.UUID) -> None:
    with db.get_sessionmaker().begin() as session:
        for name, path, external in (
            ("Example savings", SAVINGS, "BANK-SAVINGS-1"),
            ("Example plan", PLAN, "BANK-PLAN-1"),
        ):
            ledger.create_account(
                session,
                name=name,
                type_="savings",
                path=path,
                connection_id=connection_id,
                external_id=external,
                actor_token_id=None,
            )


def _paycheck(client: TestClient) -> str:
    _ok(
        client.post(
            "/categories",
            json={"name": "Salary", "type": "category_income", "path": "income.salary"},
        )
    )
    pay = _row(client, "1000.00", category="income.salary", days=-3)
    _ok(
        client.put(
            f"/transactions/{pay}/split",
            json={
                "lines": [
                    {"category": "income.salary", "amount": "1500.00"},
                    {"category": f"[{SAVINGS}]", "amount": "-300.00"},
                    {"category": f"[{PLAN}]", "amount": "-200.00"},
                ]
            },
        )
    )
    return pay


def _waiting(client: TestClient, account: str) -> list[tuple[str, Any]]:
    page = _ok(client.get("/transactions", params={"account": account, "status": "unmatched"}))
    return [(row["id"], row["unmatched"]) for row in page["items"]]


def test_keep_names_the_account_of_a_split_with_lines_on_several(
    connected: tuple[uuid.UUID, uuid.UUID], admin_client: TestClient
) -> None:
    _, connection_id = connected
    _fed(connection_id)
    pay = _paycheck(admin_client)
    assert _waiting(admin_client, SAVINGS) == [(pay, "split_entry")]
    assert _waiting(admin_client, PLAN) == [(pay, "split_entry")]

    unnamed = admin_client.post("/merges/keep", json={"entries": [{"transaction_id": pay}]})
    assert unnamed.status_code == 422, unnamed.text
    assert "account" in str(unnamed.json()["detail"])

    preview = _ok(
        admin_client.post(
            "/merges/keep",
            json={"entries": [{"transaction_id": pay}], "account": SAVINGS, "dry_run": True},
        )
    )
    assert preview["kind"] == "kept"
    assert _waiting(admin_client, SAVINGS) == [(pay, "split_entry")]

    kept = _ok(
        admin_client.post(
            "/merges/keep", json={"entries": [{"transaction_id": pay}], "account": SAVINGS}
        )
    )
    assert kept["kind"] == "kept"
    with db.get_sessionmaker()() as session:
        (audit,) = session.scalars(select(AuditLog).where(AuditLog.action == "merge.keep"))
        savings = ledger.account_by_path(session, SAVINGS)
        assert audit.before_after["after"]["account_id"] == str(savings.id)
    # A category line is no waiting [Account] line, and the answer says so.
    category = admin_client.post(
        "/merges/keep", json={"entries": [{"transaction_id": pay, "line": 1}]}
    )
    assert category.status_code == 422, category.text
    assert "no entry names a waiting [Account] line" in str(category.json()["detail"])
    # The savings line stops waiting; the plan's line still waits.
    assert _waiting(admin_client, SAVINGS) == [(pay, None)]
    assert _waiting(admin_client, PLAN) == [(pay, "split_entry")]
    assert _waiting(admin_client, PATH) == [(pay, None)]


def test_keep_split_entries_takes_the_account(
    connected: tuple[uuid.UUID, uuid.UUID],
    admin_client: TestClient,
    live_server: test_mcp.LiveServer,
) -> None:
    _, connection_id = connected
    _fed(connection_id)
    pay = _paycheck(admin_client)
    entries = [{"transaction_id": pay}]
    refused, kept = test_mcp._mcp_call(
        live_server.url,
        _token(admin_client, ["read", "write"]),
        [
            ("keep_split_entries", {"entries": entries}),
            ("keep_split_entries", {"entries": entries, "account": PLAN}),
        ],
    )
    assert "name one with account" in refused["error"]
    assert kept["kind"] == "kept"
    assert _waiting(admin_client, PLAN) == [(pay, None)]
    assert _waiting(admin_client, SAVINGS) == [(pay, "split_entry")]
