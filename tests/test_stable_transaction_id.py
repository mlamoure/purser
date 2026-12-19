"""The register's public transaction identity across ledger revisions (#1246)."""

import hashlib
import hmac
import json
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, event, select, text
from sqlalchemy.orm import Session

from purser import transaction_identity, webhook_data, webhooks
from purser.models import Event
from tests.conftest import today
from tests.event_receiver import Receiver as CallbackReceiver
from tests.event_receiver import new_secret
from tests.test_event_subscriptions import ORIGIN, _allow, _poll, _subscribe, _token
from tests.test_feed import (  # noqa: F401 (fixture re-exports)
    FeedHarness,
    _recent_epoch,
    feed_env,
    harness,
    make_transport,
    payload_of,
)
from tests.test_matching import _expected, _imported
from tests.test_mcp import LiveServer, _mcp_raw
from tests.test_transfer_pair_suggestions import CHECKING, _pair, live_server, seeded  # noqa: F401
from tests.test_webhooks import Receiver, _patch_http


def test_posted_reward_keeps_its_id_after_recategorization(admin_client: TestClient) -> None:
    account = admin_client.post("/accounts", json={"name": "Example Card", "type": "credit_card"})
    assert account.status_code == 201, account.text
    income = admin_client.post("/categories", json={"name": "Income", "type": "category_income"})
    assert income.status_code == 201, income.text
    other = admin_client.post(
        "/categories",
        json={"name": "Other Income", "type": "category_income", "parent_id": income.json()["id"]},
    )
    rewards = admin_client.post(
        "/categories",
        json={"name": "Card Rewards", "type": "category_income", "parent_id": income.json()["id"]},
    )
    assert other.status_code == 201, other.text
    assert rewards.status_code == 201, rewards.text
    account_path = account.json()["path"]
    created = admin_client.post(
        "/transactions",
        json={
            "account": account_path,
            "category": other.json()["path"],
            "amount": "25.00",
            "date": today().isoformat(),
            "payee": "Example Card Reward",
            "status": "posted",
        },
    )
    assert created.status_code == 201, created.text
    (before,) = admin_client.get("/transactions", params={"account": account_path}).json()["items"]
    change = admin_client.post(
        "/transactions/categorize",
        json={"transaction_ids": [before["id"]], "category": rewards.json()["path"]},
    )
    assert change.status_code == 200, change.text
    assert change.json()["counts"]["changed"] == 1
    (after,) = admin_client.get("/transactions", params={"account": account_path}).json()["items"]
    assert after["category_path"] == rewards.json()["path"]
    assert after["id"] == before["id"]
    history = admin_client.get(f"/transactions/{before['id']}/history")
    assert history.status_code == 200, history.text
    assert any(item["action"] == "category_changed" for item in history.json()["changes"])


def test_refetch_posted_id_survives_when_sync_later_links_pending(
    harness: FeedHarness,  # noqa: F811 (fixture re-export)
    live_server: LiveServer,  # noqa: F811 (fixture re-export)
) -> None:
    pending = {
        "id": "pending-1",
        "posted": _recent_epoch(3),
        "amount": "-20.00",
        "description": "Example charge",
        "pending": True,
    }
    path = "assets.checking"
    harness.use_payload(payload_of([pending]))
    connection = harness.connect()
    harness.map_new(connection, "Demo Checking", path)
    harness.sync(connection)
    pending_page = harness.client.get(
        "/transactions", params={"account": path, "status": "pending"}
    )
    assert pending_page.status_code == 200, pending_page.text
    (row,) = pending_page.json()["items"]
    pending_id = row["id"]

    posted = {
        "id": "posted-1",
        "posted": _recent_epoch(2),
        "amount": "-20.00",
        "description": "Example charge posted",
    }
    harness.use_payload(payload_of([posted]))
    refetch = harness.client.post(
        f"/connections/{connection}/refetch",
        json={
            "start": (today() - timedelta(days=4)).isoformat(),
            "end": (today() - timedelta(days=1)).isoformat(),
            "accounts": [path],
        },
    )
    assert refetch.status_code == 200, refetch.text
    assert refetch.json()["imported"] == 1
    assert harness.client.get(f"/transactions/{pending_id}").json()["status"] == "pending"
    before = harness.client.get("/transactions", params={"account": path, "status": "posted"})
    assert before.status_code == 200, before.text
    (successor,) = [
        row for row in before.json()["items"] if row["description"] == posted["description"]
    ]

    assert harness.sync(connection)["voided_pendings"] == 1
    by_posted_id = harness.client.get(f"/transactions/{successor['id']}")
    assert by_posted_id.status_code == 200, by_posted_id.text
    assert by_posted_id.json()["status"] == "posted"
    assert by_posted_id.json()["id"] == successor["id"]
    by_pending_id = harness.client.get(f"/transactions/{pending_id}")
    assert by_pending_id.status_code == 200, by_pending_id.text
    assert by_pending_id.json()["status"] == "posted"
    assert by_pending_id.json()["id"] == successor["id"]
    voided = harness.client.post(
        f"/transactions/{successor['id']}/void", json={"reason": "information_only"}
    )
    assert voided.status_code == 200, voided.text
    restore_credential = harness.client.post(
        "/tokens", json={"name": "Example writer", "scopes": ["read", "write"]}
    ).json()["token"]
    for preview in (True, False):
        answer = _mcp_raw(
            live_server.url,
            restore_credential,
            "void_transaction",
            {"transaction_id": pending_id, "restore": True, "dry_run": preview},
        )
        assert not answer.is_error, answer.content
        data = answer.structured_content or json.loads(answer.content[0].text)
        assert data["transaction_id"] == successor["id"]
        assert data["restored_id"] == (None if preview else successor["id"])


@pytest.mark.parametrize("reference_changed", [False, True])
def test_new_posted_successor_keeps_its_pending_id(
    harness: FeedHarness,  # noqa: F811 (fixture re-export)
    reference_changed: bool,
) -> None:
    transaction = {
        "id": "bank-1",
        "posted": _recent_epoch(2),
        "amount": "-20.00",
        "description": "Example charge",
    }
    path = "assets.checking"
    harness.use_payload(payload_of([{**transaction, "pending": True}]))
    connection = harness.connect()
    harness.map_new(connection, "Demo Checking", path)
    harness.sync(connection)
    pending_page = harness.client.get(
        "/transactions", params={"account": path, "status": "pending"}
    )
    assert pending_page.status_code == 200, pending_page.text
    (pending,) = pending_page.json()["items"]

    posted = (
        {
            **transaction,
            "id": "bank-2",
            "posted": _recent_epoch(1),
            "description": "Example posted charge",
        }
        if reference_changed
        else transaction
    )
    harness.use_payload(payload_of([posted]))
    assert harness.sync(connection)["voided_pendings"] == 1
    detail = harness.client.get(f"/transactions/{pending['id']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "posted"
    assert detail.json()["id"] == pending["id"]


def test_linked_transfer_ids_follow_each_side_after_unlink(
    seeded: dict[str, str],  # noqa: F811 (fixture re-export)
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    outgoing, incoming = _pair(client, migrated_engine, "42.00", 2, 2)
    linked = client.post(
        "/matching/confirm-transfer", json={"outgoing_id": outgoing, "incoming_id": incoming}
    )
    assert linked.status_code == 200, linked.text
    for supplied in (outgoing, incoming):
        detail = client.get(f"/transactions/{supplied}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["id"] == outgoing
        assert detail.json()["is_transfer"]

    edit = client.patch(f"/transactions/{incoming}", json={"payee": "Example transfer"})
    assert edit.status_code == 200, edit.text
    assert edit.json()["id"] == outgoing
    restored = client.post(f"/transactions/{incoming}/unlink-transfer")
    assert restored.status_code == 200, restored.text
    assert set(restored.json()["resurrected_ids"]) == {outgoing, incoming}
    for supplied in (outgoing, incoming):
        detail = client.get(f"/transactions/{supplied}").json()
        assert detail["id"] == supplied
        assert not detail["is_transfer"]


def test_expected_id_reopens_and_follows_the_next_settlement(
    seeded: dict[str, str],  # noqa: F811 (fixture re-export)
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    entry = _expected(client, "-23.00", today(), payee="Example service")
    first = _imported(client, migrated_engine, CHECKING, "-23.00", today(), payee="Example first")
    response = client.post("/matching/match", json={"expected_id": entry, "posted_id": first})
    assert response.status_code == 200, response.text
    assert client.get(f"/transactions/{entry}").json()["id"] == first

    undone = client.post(f"/matching/{response.json()['id']}/unmatch")
    assert undone.status_code == 200, undone.text
    assert undone.json()["recreated_expected_id"] == entry
    reopened = client.get(f"/transactions/{entry}").json()
    assert reopened["id"] == entry and reopened["status"] == "pending"
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM audit_log WHERE action = 'match.unmatch'"))

    second = _imported(client, migrated_engine, CHECKING, "-23.00", today(), payee="Example second")
    rematch = client.post("/matching/match", json={"expected_id": entry, "posted_id": second})
    assert rematch.status_code == 200, rematch.text
    assert client.get(f"/transactions/{entry}").json()["id"] == second
    retry = client.post(f"/expected/{entry}/link", json={"posted_id": second})
    assert retry.status_code == 409, retry.text
    detail = retry.json()["detail"]
    assert detail["resolution"]["transaction_id"] == second
    assert entry in detail["message"] and second in detail["message"]


@settings(
    max_examples=8, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(
    amounts=st.lists(
        st.decimals(min_value=Decimal("1"), max_value=Decimal("99"), places=2),
        min_size=1,
        max_size=6,
    )
)
def test_revisions_have_one_live_identity(
    seeded: dict[str, str],  # noqa: F811 (fixture re-export)
    client: TestClient,
    migrated_engine: Engine,
    amounts: list[Decimal],
) -> None:
    first = client.post(
        "/transactions",
        json={
            "account": CHECKING,
            "category": "expenses.utilities",
            "amount": "-25.00",
            "status": "posted",
            "date": today().isoformat(),
            "payee": "Example entry",
        },
    )
    assert first.status_code == 201, first.text
    stable = first.json()["id"]
    for amount in amounts:
        update = client.patch(f"/transactions/{stable}", json={"amount": str(-amount)})
        assert update.status_code == 200, update.text
        assert update.json()["id"] == stable
    with migrated_engine.connect() as connection:
        total, heads = connection.execute(
            text("""
            SELECT count(*), count(*) FILTER (WHERE NOT EXISTS (
                SELECT 1 FROM transactions later WHERE later.reverses_id = row.id
            ))
            FROM transactions row WHERE row.stable_id = :id
        """),
            {"id": stable},
        ).one()
    assert total == 1 + 2 * len(amounts)
    assert heads == 1


def test_void_and_restore_use_a_single_id(
    seeded: dict[str, str],  # noqa: F811 (fixture re-export)
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    stable = _imported(client, migrated_engine, CHECKING, "-17.00", today(), payee="Example charge")
    void = client.post(
        f"/transactions/{stable}/void", json={"reason": "other", "note": "Example correction"}
    )
    assert void.status_code == 200, void.text
    assert void.json()["id"] == void.json()["voided_id"] == stable
    restore = client.post(f"/transactions/{stable}/restore")
    assert restore.status_code == 200, restore.text
    assert restore.json()["id"] == restore.json()["restored_id"] == stable


def test_public_event_and_webhook_use_the_same_id_for_revisions(
    seeded: dict[str, str],  # noqa: F811 (fixture re-export)
    client: TestClient,
    db_session: Session,
    migrated_engine: Engine,
) -> None:
    stable = _imported(client, migrated_engine, CHECKING, "-17.00", today(), payee="Example charge")
    for path, body in [
        ("/void", {"reason": "other", "note": "Example correction"}),
        ("/restore", None),
    ]:
        result = client.post(f"/transactions/{stable}{path}", json=body)
        assert result.status_code == 200, result.text

    api_events = client.get("/events").json()
    kinds = {"transaction.posted", "transaction.voided", "transaction.restored"}
    selected = [row for row in api_events if row["type"] in kinds]
    assert {row["type"] for row in selected} == kinds
    assert {row["entity_id"] for row in selected} == {stable}
    assert {row["correction"]["part"] for row in selected if row["correction"]} == {
        "reversal",
        "replacement",
    }
    for saved_event in db_session.scalars(select(Event).where(Event.type.in_(kinds))):
        body = json.loads(
            webhooks._event_body(
                saved_event, webhook_data.build(db_session, saved_event), session=db_session
            )
        )
        assert body["entity_id"] == body["data"]["transaction_id"] == stable


def test_identity_reads_are_batched_for_a_full_register_page(
    seeded: dict[str, str],  # noqa: F811 (fixture re-export)
    client: TestClient,
    migrated_engine: Engine,
) -> None:
    with migrated_engine.begin() as conn:
        conn.execute(
            text("""
                WITH rows AS (
                    INSERT INTO transactions (date, status, origin)
                    SELECT :on, 'posted', 'import' FROM generate_series(1, 200)
                    RETURNING id
                )
                INSERT INTO postings (transaction_id, account_id, amount, currency)
                SELECT rows.id, a.id, leg.amount, 'USD'
                FROM rows CROSS JOIN (VALUES (:cash, -1), ('expenses.utilities', 1))
                     leg(path, amount)
                JOIN accounts a ON a.path = CAST(leg.path AS ltree)
            """),
            {"on": today(), "cash": CHECKING},
        )

    seen: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _many):
        if "transactions.stable_id" in statement:
            seen.append(statement)

    event.listen(migrated_engine, "before_cursor_execute", record)
    try:
        counts = []
        for size in (1, 200):
            seen.clear()
            result = client.get("/transactions", params={"account": CHECKING, "limit": size})
            assert result.status_code == 200, result.text
            assert len(result.json()["items"]) == size
            counts.append(len(seen))
        assert counts[0] == counts[1] <= 3
    finally:
        event.remove(migrated_engine, "before_cursor_execute", record)


def _assert_no_revisions(body: Any, revisions: set[str]) -> None:
    encoded = json.dumps(body, default=str)
    assert all(revision not in encoded for revision in revisions)


def test_legacy_unlink_replay_omits_purged_pair_key(
    admin_client: TestClient, db_session: Session
) -> None:
    revisions = {str(uuid.uuid4()), str(uuid.uuid4())}
    db_session.add(
        Event(
            type="transfer.unlinked",
            entity_type="transaction",
            entity_id=uuid.uuid4(),
            payload={
                "resurrected": [{"id": row, "content_hash": None} for row in sorted(revisions)],
                "pair_key": ":".join(sorted(revisions)),
            },
        )
    )
    db_session.commit()
    response = admin_client.get("/events", params={"type": "transfer.unlinked"})
    assert response.status_code == 200, response.text
    (record,) = response.json()
    assert record["payload"]["pair_key"] is None
    assert all(row["id"] is None for row in record["payload"]["resurrected"])
    _assert_no_revisions(record, revisions)


def test_sweep_sees_stable_ids_in_openapi_agents_events_and_webhooks(
    seeded: dict[str, str],  # noqa: F811 (fixture re-export)
    client: TestClient,
    db_session: Session,
    live_server: LiveServer,  # noqa: F811 (fixture re-export)
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: dict[str, Any] = {}

    def rest(method: str, path: str, *, status: int = 200, **kwargs: Any) -> Any:
        response = client.request(method, path, **kwargs)
        assert response.status_code == status, (method, path, response.text)
        number = len(answers)
        answers[f"{number}: {method} {path}"] = response.json()
        return response.json()

    event_names = ("transaction.posted", "transaction.voided", "transaction.restored")
    webhook_event_names = (*event_names, "transfer.bank_posted")
    receiver = Receiver()
    webhook_key = "synthetic-register-signing-key"
    rest(
        "POST",
        "/webhooks",
        status=201,
        json={
            "url": "https://register.example/hook",
            "event_types": list(webhook_event_names),
            "include_corrections": True,
            "secret": webhook_key,
        },
    )
    caller = _token(client)
    callback = CallbackReceiver(new_secret())
    callback.install(monkeypatch)
    _allow(client, ORIGIN)
    held = {name: _subscribe(caller, callback.secrets[0], name=name) for name in event_names}

    stable = rest(
        "POST",
        "/transactions",
        status=201,
        json={
            "account": CHECKING,
            "category": "expenses.utilities",
            "amount": "-25.00",
            "status": "posted",
            "date": today().isoformat(),
            "payee": "Example purchase",
        },
    )["id"]
    row_path = f"/transactions/{stable}"
    rest("PATCH", row_path, json={"amount": "-24.00"})
    rest("POST", f"{row_path}/void", json={"reason": "information_only"})
    rest("POST", f"{row_path}/restore")
    rest("POST", f"{row_path}/restore", status=422)
    rest(
        "PUT",
        f"{row_path}/split",
        json={
            "lines": [
                {"category": "expenses.utilities", "amount": "-15"},
                {"category": "[assets.savings]", "amount": "-9"},
            ]
        },
    )
    refused_merge = rest(
        "POST",
        "/merges/keep",
        status=422,
        json={"entries": [{"transaction_id": stable, "line": 2}] * 2},
    )
    assert f"split {stable}" in refused_merge["detail"]
    rest("DELETE", f"{row_path}/split", params={"category": "expenses.utilities"})

    pending = {
        "id": "pending-sweep",
        "posted": _recent_epoch(2),
        "amount": "-11.00001",
        "description": "Example feed charge",
        "pending": True,
    }
    with monkeypatch.context() as mock_feed:
        from tests.test_feed import SETUP_TOKEN, RealHttpxClient, service

        mock_feed.setattr(service, "FIRST_SYNC_DAYS", 40)
        mock_feed.setattr(
            "httpx.Client",
            lambda **kwargs: RealHttpxClient(
                **kwargs, transport=make_transport(payload_of([pending]))
            ),
        )
        connect = rest("POST", "/connections", status=201, json={"setup_token": SETUP_TOKEN})["id"]
        rest(
            "POST",
            f"/connections/{connect}/map",
            json={"external_id": "Demo Checking", "account_id": seeded[CHECKING]},
        )
        rest("POST", f"/connections/{connect}/sync")
        (listed,) = rest("GET", "/transactions", params={"status": "pending", "account": CHECKING})[
            "items"
        ]
        pending = {**pending, "id": "posted-sweep", "pending": False, "posted": _recent_epoch(1)}
        assert rest("POST", f"/connections/{connect}/sync")["voided_pendings"] == 1
        posted = rest("GET", f"/transactions/{listed['id']}")
        assert posted["id"] == listed["id"] and posted["status"] == "posted"

        receipt = {
            "id": "transfer-receipt-sweep",
            "posted": _recent_epoch(1),
            "amount": "-41.00",
            "description": "Example transfer receipt",
            "pending": True,
        }
        pending = receipt
        rest("POST", f"/connections/{connect}/sync")
        (waiting,) = rest(
            "GET", "/transactions", params={"status": "pending", "account": CHECKING}
        )["items"]
        transfer_id = waiting["id"]
        rest("PATCH", f"/transactions/{transfer_id}", json={"category": "[assets.savings]"})
        rest("POST", f"/transactions/{transfer_id}/post")
        pending = {**receipt, "pending": False}
        rest("POST", f"/connections/{connect}/sync")
        (bank_post,) = rest("GET", "/events", params={"type": "transfer.bank_posted"})
        assert bank_post["entity_id"] == transfer_id

    outgoing, incoming = _pair(client, migrated_engine, "32.00", 2, 2)
    rest(
        "POST",
        "/matching/confirm-transfer",
        json={"outgoing_id": outgoing, "incoming_id": incoming},
    )
    rest("GET", f"/transactions/{incoming}")
    rest("POST", f"/transactions/{incoming}/unlink-transfer")

    expected = _expected(client, "-15.00", today())
    bank = _imported(client, migrated_engine, CHECKING, "-15.00", today())
    rest("GET", f"/expected/{expected}/candidates")
    matched = rest("POST", "/matching/match", json={"expected_id": expected, "posted_id": bank})
    rest("GET", f"/expected/{expected}")
    rest("POST", f"/matching/{matched['id']}/unmatch")
    not_cleared = rest("GET", "/transactions", params={"account": CHECKING, "status": "unmatched"})
    assert expected in {row["id"] for row in not_cleared["items"]}
    rest("POST", "/transactions/present", json={"transaction_ids": [stable, incoming, expected]})
    rest("GET", "/transactions/selection", params=[("id", stable), ("id", outgoing)])

    revisions = {
        str(row)
        for row in db_session.scalars(text("SELECT id FROM transactions WHERE id <> stable_id"))
    }
    assert revisions
    for route in (
        "/transactions",
        f"/transactions/{stable}",
        f"/transactions/{outgoing}",
        f"/transactions/{incoming}",
        "/matching/unmatched",
        "/matching/proposed",
        "/matching/auto-confirmed",
        "/matching/transfer-candidates",
        "/transactions/review-batch",
        "/suggestions",
        "/schedules",
        f"/accounts/{seeded[CHECKING]}/balance/series",
        "/events",
    ):
        rest("GET", route)
    token = client.post(
        "/tokens", json={"name": "Example writer", "scopes": ["read", "write"]}
    ).json()["token"]
    for tool, args, refused in (
        ("get_transaction", {"transaction_id": stable}, False),
        ("search_transactions", {}, False),
        ("search_transactions", {"account": CHECKING, "status": ["unmatched"]}, False),
        ("list_unmatched", {}, False),
        ("whats_new", {}, False),
        ("read_series", {"uri": f"purser://balance-history/{CHECKING}/30d"}, False),
        ("void_transaction", {"transaction_id": stable, "restore": True}, True),
        ("update_transaction", {"transaction_id": stable, "payee": "Example receipt"}, False),
    ):
        answer = _mcp_raw(live_server.url, token, tool, args)
        assert bool(answer.is_error) == refused, answer.content
        answers[tool] = answer.model_dump(mode="json")
    for name, subscription in held.items():
        polled = _poll(caller, subscription["cursor"], name=name)["events"]
        assert polled, name
        answers[f"poll {name}"] = polled
    _patch_http(monkeypatch, receiver.transport())
    rest("POST", "/webhooks/deliver")
    assert receiver.received and not callback.unverified
    delivered = [json.loads(request.content) for request in receiver.received]
    assert {body["type"] for body in delivered} == set(webhook_event_names)
    for request in receiver.received:
        expected_signature = hmac.new(
            webhook_key.encode(), request.content, hashlib.sha256
        ).hexdigest()
        assert request.headers["X-Purser-Signature"] == expected_signature
    callbacks = callback.bodies()
    assert {body["name"] for body in callbacks} == set(event_names)
    answers["signed admin deliveries"] = delivered
    answers["signed agent callbacks"] = callbacks
    revisions.update(
        str(row)
        for row in db_session.scalars(text("SELECT id FROM transactions WHERE id <> stable_id"))
    )
    for name, body in answers.items():
        try:
            _assert_no_revisions(body, revisions)
        except AssertionError as exc:
            raise AssertionError(f"revision ID leaked in {name}: {body}") from exc

    project = transaction_identity.projected

    def leak_revision(session: Session, body: Any, **kwargs: Any) -> Any:
        result = project(session, body, **kwargs)
        if isinstance(result, dict) and result.get("id") == stable and "postings" in result:
            result["new_field"] = {"nested": next(iter(revisions))}
        return result

    monkeypatch.setattr(transaction_identity, "projected", leak_revision)
    leaked = rest("GET", row_path)
    assert "new_field" in leaked
    with pytest.raises(AssertionError):
        _assert_no_revisions(leaked, revisions)
