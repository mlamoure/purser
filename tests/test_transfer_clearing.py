"""Account-side clearing for recorded transfers (#1883)."""

from contextlib import contextmanager
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event

from tests import test_mcp
from tests.conftest import today
from tests.test_bank_snapshot import _token
from tests.test_feed import FeedHarness, _serve_accounts
from tests.test_splits_feed import (
    CHECKING,
    PAYROLL,
    RETIREMENT,
    SALARY,
    _balance,
    _categories,
    _lines,
    _map,
    _row,
)
from tests.test_splits_feed import _connect as connect_feed
from tests.test_splits_feed import _live as register_rows

live_server = test_mcp.live_server


def _history():
    return _row("bank-history", 24, "41.17", "EXAMPLE BANK HISTORY")


def _connect(harness: FeedHarness, accounts: dict[str, list[dict]]) -> str:
    return connect_feed(harness, {key: [*rows, _history()] for key, rows in accounts.items()})


def _live(client: TestClient, path: str) -> list[dict]:
    return [row for row in register_rows(client, path) if row["payee"] != "EXAMPLE BANK HISTORY"]


def test_cleared_paycheck_names_the_waiting_transfer_at_seven_days(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    connection = _connect(
        harness, {"Demo Checking": [_row("pay", 7, "2500.00", PAYROLL)], "Demo 401k": []}
    )
    harness.sync(connection)
    (pay,) = _live(client, CHECKING)
    response = client.put(f"/transactions/{pay['id']}/split", json={"lines": _lines([])})
    assert response.status_code == 200, response.text
    (row,) = _live(client, CHECKING)
    detail = client.get(f"/transactions/{row['id']}").json()
    clearing = row["transfer_clearing"]
    assert clearing["label"] == "Waiting on 1 transfer to clear"
    assert clearing["overdue_count"] == 1
    assert detail["transfer_clearing"] == clearing
    assert clearing["summary"] == "Not all transfers confirmed"
    own, line = clearing["sides"]
    assert (own["state"], own["cleared_by"], own["overdue"]) == ("cleared", "bank", False)
    assert (line["account_name"], line["line"], line["state"], line["overdue"]) == (
        "Demo 401k",
        3,
        "waiting",
        True,
    )
    (receiving,) = _live(client, RETIREMENT)
    assert receiving["transfer_clearing"] == clearing


def _split(client: TestClient, row_id: str, lines: list[dict]) -> None:
    response = client.put(f"/transactions/{row_id}/split", json={"lines": lines})
    assert response.status_code == 200, response.text


def _projection(client: TestClient, row_id: str) -> dict:
    return client.get(f"/transactions/{row_id}").json()["transfer_clearing"]


def test_split_marks_an_investment_side_and_still_matches_its_bank_transaction(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    pay = [_row("pay", 8, "2500.00", PAYROLL)]
    _serve_accounts(harness, {"Demo Checking": pay, "Example Stock Plan": [_history()]})
    connection = harness.connect()
    _categories(client)
    _map(harness, connection, "Demo Checking", CHECKING, "checking")
    _map(harness, connection, "Example Stock Plan", RETIREMENT, "brokerage")
    harness.sync(connection)
    (original,) = _live(client, CHECKING)
    _split(client, original["id"], _lines([]))
    (row,) = _live(client, CHECKING)
    row_id = row["id"]
    waiting = _projection(client, row_id)
    assert waiting["sides"][1]["action"] == "mark_cleared"
    balance_before = _balance(client, RETIREMENT)

    def mark(cleared: bool) -> dict:
        response = client.put(
            f"/transactions/{row_id}/cleared",
            json={"account": RETIREMENT, "cleared": cleared},
        )
        assert response.status_code == 200, response.text
        return response.json()["transfer_clearing"]

    marked = mark(True)
    assert marked["label"] is None
    assert marked["summary"] == "All transfers confirmed"
    assert marked["sides"][1]["cleared_by"] == "marked"
    assert marked["sides"][1]["cleared_on"] == today().isoformat()
    assert marked["sides"][1]["action"] == "undo_mark_cleared"
    assert _balance(client, RETIREMENT) == balance_before
    assert _live(client, CHECKING)[0]["split_unbacked"] is True
    assert mark(False) == waiting
    mark(True)

    _serve_accounts(
        harness, {"Demo Checking": pay, "Example Stock Plan": [_row("fund", 5, "600.00", "FUND")]}
    )
    harness.sync(connection)
    confirmed = _projection(client, row_id)
    assert confirmed["sides"][1]["cleared_by"] == "bank"
    assert confirmed["sides"][1]["cleared_on"] == (today() - timedelta(days=5)).isoformat()
    assert confirmed["sides"][1]["action"] is None
    assert confirmed["label"] is None


def test_split_counts_each_line_and_keep_stops_one_wait(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    plan = "assets.stock_plan"
    offline = "assets.offline"
    connection = _connect(
        harness,
        {"Demo Checking": [_row("pay", 9, "2500.00", PAYROLL)], "Demo 401k": [], "Stock Plan": []},
    )
    _map(harness, connection, "Stock Plan", plan, "savings")
    new = client.post("/accounts", json={"name": "Offline", "type": "savings", "path": offline})
    assert new.status_code == 201, new.text
    harness.sync(connection)
    (pay,) = _live(client, CHECKING)
    _split(
        client,
        pay["id"],
        [
            {"category": SALARY, "amount": "3450.00"},
            {"category": f"[{RETIREMENT}]", "amount": "-200.00"},
            {"category": f"[{plan}]", "amount": "-300.00"},
            {"category": f"[{offline}]", "amount": "-450.00"},
        ],
    )
    (row,) = _live(client, CHECKING)
    row_id = row["id"]
    projection = _projection(client, row_id)
    assert projection["label"] == "Waiting on 2 transfers to clear"
    assert projection["sides"][3]["reason"] == "no_bank_connection"

    kept = client.post(
        "/merges/keep", json={"account": plan, "entries": [{"transaction_id": row_id}]}
    )
    assert kept.status_code == 200, kept.text
    projection = _projection(client, row_id)
    assert projection["label"] == "Waiting on 1 transfer to clear"
    assert projection["sides"][2]["cleared_by"] == "kept"
    result = client.put(
        f"/transactions/{row_id}/cleared", json={"account": RETIREMENT, "cleared": True}
    )
    assert result.status_code == 200, result.text
    assert result.json()["transfer_clearing"]["summary"] == "All tracked transfers confirmed"


def test_two_waiting_sides_of_a_plain_transfer_count_once(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    connection = _connect(harness, {"Demo Checking": [], "Demo 401k": []})
    harness.sync(connection)
    made = client.post(
        "/transactions/transfer",
        json={
            "from_account": CHECKING,
            "to_account": RETIREMENT,
            "date": (today() - timedelta(days=7)).isoformat(),
            "amount": "200.00",
            "status": "pending",
        },
    )
    assert made.status_code == 201, made.text
    projection = made.json()["transfer_clearing"]
    assert projection["overdue_count"] == 1
    assert [side["overdue"] for side in projection["sides"]] == [True, True]
    assert [side["direction"] for side in projection["sides"]] == ["out", "in"]


def test_mcp_and_rest_share_the_projection_and_write_only_gets_the_receipt(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    live_server: test_mcp.LiveServer,
) -> None:
    harness = FeedHarness(client, monkeypatch)
    connection = _connect(
        harness, {"Demo Checking": [_row("pay", 8, "2500.00", PAYROLL)], "Demo 401k": []}
    )
    harness.sync(connection)
    (pay,) = _live(client, CHECKING)
    _split(client, pay["id"], _lines([]))
    (row,) = _live(client, CHECKING)
    transaction = {"transaction_id": row["id"]}
    args = {**transaction, "account": RETIREMENT, "cleared": True}
    token = _token(client, ["read", "write"])
    detail, register, marked = test_mcp._mcp_call(
        live_server.url,
        token,
        [
            ("get_transaction", transaction),
            ("search_transactions", {"account": CHECKING}),
            ("mark_cleared", args),
        ],
    )
    assert detail["transfer_clearing"] == row["transfer_clearing"]
    assert register["items"][0]["transfer_clearing"] == row["transfer_clearing"]
    assert marked["transfer_clearing"]["overdue_count"] == 0
    (receipt,) = test_mcp._mcp_call(
        live_server.url,
        _token(client, ["write"]),
        [
            ("mark_cleared", {**args, "cleared": False}),
        ],
    )
    assert "error" not in receipt and "transfer_clearing" not in receipt


def test_register_queries_do_not_grow_with_the_number_of_split_lines(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, migrated_engine: Engine
) -> None:
    harness = FeedHarness(client, monkeypatch)
    accounts = {
        "Demo Checking": [_row(f"pay{i}", i + 9, "2500.00", PAYROLL) for i in range(3)],
        "Demo 401k": [],
        "Rainy Day": [],
        "Stock Plan": [],
    }
    connection = _connect(harness, accounts)
    _map(harness, connection, "Rainy Day", "assets.rainy_day", "savings")
    _map(harness, connection, "Stock Plan", "assets.stock_plan", "savings")
    harness.sync(connection)
    for row, destination in zip(
        _live(client, CHECKING), (RETIREMENT, "assets.rainy_day", "assets.stock_plan"), strict=True
    ):
        split_lines = _lines([])
        split_lines[2]["category"] = f"[{destination}]"
        _split(client, row["id"], split_lines)

    counts: list[int] = []
    for limit in (1, 3):
        with read_queries(migrated_engine) as queries:
            response = client.get("/transactions", params={"account": CHECKING, "limit": limit})
        assert response.status_code == 200, response.text
        rows = response.json()["items"]
        assert len(rows) == limit
        assert all(row["transfer_clearing"]["overdue_count"] == 1 for row in rows)
        counts.append(len(queries))
    assert counts[0] == counts[1]


@contextmanager
def read_queries(engine: Engine):
    queries: list[str] = []

    def capture(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_repeated_split_lines_share_one_account_mark_and_own_side_is_quiet(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    connection = _connect(harness, {"Demo Checking": [], "Demo 401k": []})
    harness.sync(connection)
    made = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": SALARY,
            "payee": PAYROLL,
            "status": "pending",
            "amount": "2500.00",
            "date": (today() - timedelta(days=9)).isoformat(),
        },
    )
    assert made.status_code == 201, made.text
    row_id = made.json()["id"]
    _split(
        client,
        row_id,
        [
            {"category": SALARY, "amount": "3100.00"},
            {"category": f"[{RETIREMENT}]", "amount": "-200.00"},
            {"category": f"[{RETIREMENT}]", "amount": "-400.00"},
        ],
    )
    waiting = _projection(client, row_id)
    assert [side["overdue"] for side in waiting["sides"]] == [False, True, True]
    assert waiting["sides"][0]["state"] == "waiting"
    assert waiting["overdue_count"] == 2
    marked = client.put(
        f"/transactions/{row_id}/cleared", json={"account": RETIREMENT, "cleared": True}
    )
    assert marked.status_code == 200, marked.text
    projection = marked.json()["transfer_clearing"]
    assert projection["summary"] == "Not all transfers confirmed"
    assert projection["label"] is None
    assert [side["cleared_by"] for side in projection["sides"]] == [None, "marked", "marked"]
