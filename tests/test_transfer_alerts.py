"""Account transfer reminders (#1884), including the register and Needs attention."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event

from purser import db, transfer_alerts, webhooks
from purser.models import AppSetting, Connection, Event, Transaction
from purser.transfer_alerts import SPLIT_START_KEY
from tests.conftest import now, today
from tests.test_feed import FeedHarness, _serve_accounts
from tests.test_splits_feed import PAYROLL, SALARY, _categories, _live, _map, _row
from tests.test_transfer_clearing import _split, read_queries

OUT, IN = "assets.everyday", "assets.stock_plan"


def account(client: TestClient, path: str, name: str, kind: str = "checking") -> str:
    reply = client.post("/accounts", json={"path": path, "name": name, "type": kind})
    assert reply.status_code == 201, reply.text
    return reply.json()["id"]


def items(client: TestClient, **params) -> list[dict]:
    response = client.get("/attention/late-transfers", params=params)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == len(data["items"])
    return data["items"]


def make_transfer(client: TestClient, age: int, *, status: str = "pending") -> dict:
    response = client.post(
        "/transactions/transfer",
        json={
            "from_account": OUT,
            "to_account": IN,
            "status": status,
            "date": (today() - timedelta(days=age)).isoformat(),
            "amount": "450.00",
            "payee": "Acme Payroll",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_manual_account_reminder_starts_on_the_same_day_as_the_label(
    admin_client: TestClient,
) -> None:
    account(admin_client, OUT, "Everyday Checking")
    destination = account(admin_client, IN, "Stock Plan", "brokerage")
    saved = admin_client.patch(f"/accounts/{destination}", json={"transfer_alert_days": 3})
    assert saved.status_code == 200, saved.text
    assert saved.json()["transfer_alert"]["days"] == 3
    assert saved.json()["transfer_alert"]["is_default"] is False
    quiet = make_transfer(admin_client, 2)
    due = make_transfer(admin_client, 3)
    assert quiet["transfer_clearing"]["label"] is None
    assert quiet["transfer_clearing"]["sides"][1]["state"] == "waiting"
    assert due["transfer_clearing"]["label"] == "Waiting on 1 transfer to clear"
    (alert,) = items(admin_client)
    assert alert["transaction_id"] == due["id"]
    assert alert["headline"] == "Did $450.00 arrive in Stock Plan?"
    assert alert["find_transaction"] is None


def test_setting_choices_and_strict_patch(admin_client: TestClient) -> None:
    for i, kind in enumerate(("checking", "brokerage", "loan", "property")):
        account_id = account(admin_client, f"assets.transfer_setting_{i}", "Example account", kind)
        initial = admin_client.get(f"/accounts/{account_id}").json()["transfer_alert"]
        assert initial["days"] == 0 and initial["is_default"]
        assert [choice["days"] for choice in initial["choices"]] == [3, 7, 14, 30, 0]
        for days in (3, 7, 14, 30, 0):
            response = admin_client.patch(
                f"/accounts/{account_id}", json={"transfer_alert_days": days}
            )
            assert response.status_code == 200, response.text
            assert response.json()["transfer_alert"]["days"] == days
            assert response.json()["transfer_alert"]["is_default"] is (days == 0)
        for invalid in (True, "7", None, 8):
            assert (
                admin_client.patch(
                    f"/accounts/{account_id}", json={"transfer_alert_days": invalid}
                ).status_code
                == 422
            )
        reset = admin_client.patch(
            f"/accounts/{account_id}", json={"transfer_alert_days": "default"}
        )
        assert reset.json()["transfer_alert"] == initial


def _configure(client: TestClient, target: str, days) -> dict:
    account_id = next(row["id"] for row in client.get("/accounts").json() if row["path"] == target)
    response = client.patch(f"/accounts/{account_id}", json={"transfer_alert_days": days})
    assert response.status_code == 200, response.text
    return response.json()["transfer_alert"]


def _connect_accounts(harness, rows):
    _serve_accounts(harness, rows)
    connection = harness.connect()
    _map(harness, connection, "Everyday Checking", OUT, "checking")
    _map(harness, connection, "Stock Plan", IN, "savings")
    harness.sync(connection)
    return connection


def _state(client: TestClient, transaction: str) -> dict:
    response = client.get(f"/transactions/{transaction}")
    assert response.status_code == 200, response.text
    return response.json()["transfer_clearing"]


def test_upgrade_cutoff_excludes_old_posted_transfers_from_attention_and_events(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    _connect_accounts(
        harness,
        {
            "Everyday Checking": [
                _row("before", 18, "-120.00", "EXAMPLE BEFORE"),
                _row("after", 10, "-235.00", "EXAMPLE AFTER"),
            ],
            "Stock Plan": [_row("prior", 26, "38.19", "EXAMPLE BANK ENTRY")],
        },
    )
    with db.get_sessionmaker().begin() as session:
        session.merge(
            AppSetting(key=SPLIT_START_KEY, value=(today() - timedelta(days=14)).isoformat())
        )
    posted = {}
    for bank_row in _live(client, OUT):
        converted = client.patch(f"/transactions/{bank_row['id']}", json={"category": f"[{IN}]"})
        assert converted.status_code == 200, converted.text
        row = converted.json()
        posted[row["payee"]] = row["id"]
    before, after = posted["EXAMPLE BEFORE"], posted["EXAMPLE AFTER"]
    pending = make_transfer(client, 21)["id"]
    for tx_id in (before, after):
        state = _state(client, tx_id)
        assert [side["state"] for side in state["sides"]] == ["cleared", "waiting"]
        assert state["overdue_count"] == 1

    listed = {item["transaction_id"] for item in items(client)}
    assert listed == {after, pending}, {"before": before, "after": after, "pending": pending}
    summary = client.get("/attention/summary")
    assert summary.status_code == 200, summary.text
    (group,) = [group for group in summary.json()["types"] if group["key"] == "late_transfers"]
    assert group["count"] == group["counted"] == 2
    with db.get_sessionmaker().begin() as session:
        assert webhooks.emit_late_bills(session) == 2
        assert webhooks.emit_late_bills(session) == 0
    emitted = client.get("/events", params={"type": "bill.late"})
    assert emitted.status_code == 200, emitted.text
    assert {row["entity_id"] for row in emitted.json()} == {after, pending}


def test_cleared_transfer_history_is_not_loaded_by_late_items(
    clean_db: None,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    harness = FeedHarness(client, monkeypatch)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    _connect_accounts(
        harness,
        {
            name: [
                _row(f"history-{i}", 30 + i, f"{sign}{10 + i}.00", "EXAMPLE SAVINGS")
                for i in range(12)
            ]
            for name, sign in (("Everyday Checking", "-"), ("Stock Plan", ""))
        },
    )
    due = make_transfer(client, 8, status="posted")["id"]

    def read() -> tuple[set[str], int]:
        loaded = set()

        def track(_session, row):
            if isinstance(row, Transaction):
                loaded.add(str(row.stable_id))

        with db.get_sessionmaker()() as session, read_queries(migrated_engine) as queries:
            event.listen(session, "loaded_as_persistent", track)
            assert [item.transaction_id for item in transfer_alerts.late_items(session)] == [
                UUID(due)
            ]
        return loaded, len(queries)

    before = read()
    outgoing = {row["amount"]: row["id"] for row in _live(client, OUT) if row["id"] != due}
    incoming = {row["amount"]: row["id"] for row in _live(client, IN) if row["id"] != due}
    assert len(outgoing) == len(incoming) == 12
    for index, (amount, source) in enumerate(outgoing.items()):
        target = incoming[amount.lstrip("-")]
        if index % 2 == 0:
            edited = client.patch(f"/transactions/{target}", json={"payee": "EXAMPLE RESERVE"})
            assert edited.status_code == 200, edited.text
        linked = client.post(
            "/matching/confirm-transfer",
            json={"outgoing_id": source, "incoming_id": target},
        )
        assert linked.status_code == 200, linked.text
    assert before[0] == {due}
    assert read() == before


def test_fed_side_needs_history_an_included_success_and_no_current_failure(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    source = [_row("known-source", 20, "41.17", "EXAMPLE BANK ENTRY")]
    fed = {"Everyday Checking": source, "Stock Plan": []}
    connection = _connect_accounts(harness, fed)
    assert (
        next(
            row["transfer_alert"]["days"]
            for row in client.get("/accounts").json()
            if row["path"] == IN
        )
        == 7
    )
    assert not _configure(client, OUT, 0)["is_default"]
    assert _configure(client, OUT, 7)["is_default"]
    assert not _configure(client, OUT, 0)["is_default"]
    made = make_transfer(client, 7)
    row_id = made["id"]
    assert _state(client, row_id)["sides"][1]["state"] == "waiting"
    assert _state(client, row_id)["label"] is None
    assert items(client) == []

    receipt = _row("known-destination", 1, "38.19", "EXAMPLE BANK ENTRY")
    fed["Stock Plan"] = [receipt]
    _serve_accounts(harness, fed)
    harness.sync(connection)
    assert _state(client, row_id)["overdue_count"] == 1
    assert items(client)[0]["headline"] == "$450.00 hasn't arrived in Stock Plan"

    with db.get_sessionmaker().begin() as session:
        row = session.get_one(Connection, UUID(connection))
        row.last_fetch_at = now() - timedelta(days=1)
    assert _state(client, row_id)["label"] is None
    assert items(client) == []

    _serve_accounts(harness, {"Everyday Checking": source})
    harness.sync(connection)
    assert _state(client, row_id)["label"] is None
    assert items(client) == []

    _serve_accounts(harness, fed)
    harness.sync(connection)
    assert _state(client, row_id)["overdue_count"] == 1
    with db.get_sessionmaker().begin() as session:
        row = session.get_one(Connection, UUID(connection))
        session.add(
            Event(
                type="sync.failed",
                entity_type="connection",
                entity_id=row.id,
                at=datetime.now(UTC) + timedelta(minutes=1),
                payload={"error": "Example outage"},
            )
        )
    assert _state(client, row_id)["label"] is None
    assert items(client) == []


def test_plain_transfer_chooses_receiving_side_and_a_mark_can_be_undone(
    admin_client: TestClient,
) -> None:
    source = account(admin_client, OUT, "Everyday Checking")
    destination = account(admin_client, IN, "Stock Plan", "property")
    _configure(admin_client, OUT, 3)
    _configure(admin_client, IN, 7)
    early = make_transfer(admin_client, 3)
    both = make_transfer(admin_client, 9)
    assert both["transfer_clearing"]["overdue_count"] == 1
    assert [side["overdue"] for side in both["transfer_clearing"]["sides"]] == [True, True]
    older, newer = items(admin_client)
    assert (older["transaction_id"], older["account_id"]) == (both["id"], destination)
    assert (newer["transaction_id"], newer["account_id"]) == (early["id"], source)
    assert newer["headline"] == "Did $450.00 leave Everyday Checking?"

    path = f"/transactions/{both['id']}/cleared"
    for affected in (source, destination):
        assert (
            admin_client.put(path, json={"account": affected, "cleared": True}).status_code == 200
        )
    assert [item["id"] for item in items(admin_client)] == [early["id"]]
    assert (
        admin_client.put(path, json={"account": destination, "cleared": False}).status_code == 200
    )
    assert items(admin_client)[0]["id"] == both["id"]


def test_upgrade_preserves_split_badge_and_own_account_item_takes_precedence(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    _connect_accounts(
        harness,
        {
            "Everyday Checking": [_row("pay", 10, "2500.00", PAYROLL)],
            "Stock Plan": [_row("prior", 20, "22.43", "EXAMPLE BANK ENTRY")],
        },
    )
    _categories(client)
    (pay,) = _live(client, OUT)
    lines = [
        {"category": SALARY, "amount": "2950.00"},
        {"category": f"[{IN}]", "amount": "-450.00"},
    ]
    _split(client, pay["id"], lines)
    assert _state(client, pay["id"])["overdue_count"] == 1
    assert items(client)[0]["line"] == 2
    with db.get_sessionmaker().begin() as session:
        session.merge(AppSetting(key=SPLIT_START_KEY, value=today().isoformat()))
    assert items(client) == []
    assert _state(client, pay["id"])["overdue_count"] == 1

    with db.get_sessionmaker().begin() as session:
        session.merge(
            AppSetting(key=SPLIT_START_KEY, value=(today() - timedelta(days=30)).isoformat())
        )
    own = client.post(
        "/transactions",
        json={
            "account": OUT,
            "category": SALARY,
            "amount": "2500.00",
            "date": (today() - timedelta(days=11)).isoformat(),
            "status": "pending",
        },
    ).json()
    _split(client, own["id"], lines)
    assert _state(client, own["id"])["overdue_count"] == 1
    assert _state(client, own["id"])["sides"][0]["overdue"] is False
    assert [item["transaction_id"] for item in items(client)] == [pay["id"]]
    old_report = client.get("/matching/unmatched", params={"direction": "expected"}).json()
    assert any(
        row["transaction_id"] == own["id"] and row["attention"] == "unmatched_entry"
        for row in old_report
    )


@pytest.mark.parametrize("count", [1, 2])
def test_fitting_bank_receipt_quiets_single_and_combined_split_lines(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    harness = FeedHarness(client, monkeypatch)
    paychecks = [_row(f"pay{i}", 9 + i, "2500.00", PAYROLL) for i in range(count)]
    prior = _row("prior", 24, "22.43", "EXAMPLE BANK ENTRY")
    fed = {"Everyday Checking": paychecks, "Stock Plan": [prior]}
    connection = _connect_accounts(harness, fed)
    _categories(client)
    response = client.put("/config", json={"auto_match": "recommend"})
    assert response.status_code == 200, response.text
    ids = [row["id"] for row in _live(client, OUT)]
    for transaction in ids:
        _split(
            client,
            transaction,
            [
                {"category": SALARY, "amount": "2950.00"},
                {"category": f"[{IN}]", "amount": "-450.00"},
            ],
        )
    assert len(items(client)) == count
    fed["Stock Plan"].append(
        _row("combined", 3, "450.00" if count == 1 else "900.00", "CONTRIBUTION")
    )
    _serve_accounts(harness, fed)
    harness.sync(connection)
    assert items(client) == []
    for transaction in ids:
        clearing = _state(client, transaction)
        assert clearing["label"] is None
        assert clearing["sides"][1]["state"] == "waiting"


def test_mcp_can_reset_the_account_default_and_withhold_reminder_amount(
    admin_client: TestClient,
) -> None:
    from tests.test_attention import _attention
    from tests.test_mcp import LiveServer, _mcp_call

    account(admin_client, OUT, "Everyday Checking")
    destination = account(admin_client, IN, "Stock Plan")
    token = admin_client.post(
        "/tokens", json={"name": "Transfer reminders", "scopes": ["read", "write"]}
    ).json()["token"]
    server = LiveServer()
    server.start()
    try:
        (saved,) = _mcp_call(
            server.url,
            token,
            [
                ("update_account", {"account": destination, "transfer_alert_days": 3}),
            ],
        )
        assert saved["transfer_alert"]["days"] == 3
        date_due = make_transfer(admin_client, 3)
        _, report = _attention(server.url, token, kind="late_transfers")
        (item,) = report["groups"][0]["items"]
        assert item["transaction_id"] == date_due["id"]
        assert "$450.00" in item["headline"]
        assert {action["tool"] for action in item["actions"]} == {"mark_cleared", "update_account"}
        hidden, report = _attention(server.url, token, kind="late_transfers", withhold=["amount"])
        (item,) = report["groups"][0]["items"]
        assert "450.00" not in hidden and "450.00" not in item["headline"]
        assert "amount" not in item
        rest = admin_client.get("/attention/late-transfers", params={"withhold": "amount"})
        assert rest.json()["total"] == 1 and "450.00" not in rest.text
        (reset,) = _mcp_call(
            server.url,
            token,
            [
                ("update_account", {"account": destination, "transfer_alert_days": 0}),
            ],
        )
        assert reset["transfer_alert"]["is_default"] is True
        assert items(admin_client) == []
    finally:
        server.stop()


def test_late_transfer_event_follows_the_reminder_and_only_emits_once(
    admin_client: TestClient,
) -> None:
    account(admin_client, OUT, "Everyday Checking")
    destination = account(admin_client, IN, "Stock Plan")
    due = make_transfer(admin_client, 3)
    with db.get_sessionmaker().begin() as session:
        assert webhooks.emit_late_bills(session) == 0
    _configure(admin_client, IN, 3)
    assert items(admin_client)[0]["account_id"] == destination
    with db.get_sessionmaker().begin() as session:
        assert webhooks.emit_late_bills(session) == 1
        assert webhooks.emit_late_bills(session) == 0
    (event,) = admin_client.get("/events", params={"type": "bill.late"}).json()
    assert event["entity_id"] == due["id"]


def test_default_follows_the_connection_and_explicit_never_stays(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    source = account(client, OUT, "Everyday Checking")
    destination = account(client, IN, "Stock Plan")
    assert client.get(f"/accounts/{source}").json()["transfer_alert"]["days"] == 0
    _serve_accounts(harness, {"Everyday Checking": [], "Stock Plan": []})
    connection = harness.connect()
    for name, account_id in (("Everyday Checking", source), ("Stock Plan", destination)):
        mapped = client.post(
            f"/connections/{connection}/map",
            json={"external_id": name, "account_id": account_id},
        )
        assert mapped.status_code == 200, mapped.text
        setting = client.get(f"/accounts/{account_id}").json()["transfer_alert"]
        assert setting["is_default"] and setting["days"] == 7
    _configure(client, IN, 0)
    response = client.post(f"/connections/{connection}/remove", json={"confirm": True})
    assert response.status_code == 200, response.text
    first = client.get(f"/accounts/{source}").json()["transfer_alert"]
    second = client.get(f"/accounts/{destination}").json()["transfer_alert"]
    assert first["days"] == second["days"] == 0
    assert first["is_default"] and not second["is_default"]


def test_a_wider_transfer_proposal_takes_precedence_until_rejected(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    fed = {
        "Everyday Checking": [_row("known-source", 20, "41.17", "EXAMPLE BANK ENTRY")],
        "Stock Plan": [_row("known-destination", 21, "38.19", "EXAMPLE BANK ENTRY")],
    }
    connection = _connect_accounts(harness, fed)
    assert client.put("/config", json={"auto_match": "recommend"}).status_code == 200
    _configure(client, OUT, 0)
    transfer = make_transfer(client, 8, status="posted")
    assert _state(client, transfer["id"])["overdue_count"] == 1

    fed["Stock Plan"].append(_row("receipt", 2, "450.00", "EXAMPLE TRANSFER"))
    _serve_accounts(harness, fed)
    harness.sync(connection)
    cards = client.get("/suggestions", params={"kind": "transfer_pair"}).json()
    (card,) = [card for card in cards if card["draft"]["outgoing_id"] == transfer["id"]]
    assert _state(client, transfer["id"])["overdue_count"] == 0
    assert items(client) == []
    rejected = client.post(f"/suggestions/{card['id']}/decide", json={"decision": "reject"})
    assert rejected.status_code == 200, rejected.text
    assert _state(client, transfer["id"])["overdue_count"] == 1
    assert items(client)[0]["transaction_id"] == transfer["id"]


def test_remapping_to_an_account_without_history_keeps_existing_transfers_quiet(
    clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = FeedHarness(client, monkeypatch)
    fed = {
        "Everyday Checking": [_row("known-source", 20, "41.17", "EXAMPLE BANK ENTRY")],
        "Stock Plan": [_row("known-destination", 21, "38.19", "EXAMPLE BANK ENTRY")],
        "New Savings": [],
    }
    connection = _connect_accounts(harness, fed)
    _configure(client, OUT, 0)
    transfer = make_transfer(client, 7)
    assert _state(client, transfer["id"])["overdue_count"] == 1
    destination = next(row["id"] for row in client.get("/accounts").json() if row["path"] == IN)
    for bank_account, expected in (("Stock Plan", 1), ("New Savings", 0)):
        mapped = client.post(
            f"/connections/{connection}/map",
            json={"external_id": bank_account, "account_id": destination},
        )
        assert mapped.status_code == 200, mapped.text
        harness.sync(connection)
        assert _state(client, transfer["id"])["overdue_count"] == expected
        assert len(items(client)) == expected
    fed["New Savings"].append(_row("first-row", 1, "42.17", "EXAMPLE BANK ENTRY"))
    _serve_accounts(harness, fed)
    harness.sync(connection)
    assert _state(client, transfer["id"])["overdue_count"] == 1
    assert items(client)[0]["transaction_id"] == transfer["id"]
