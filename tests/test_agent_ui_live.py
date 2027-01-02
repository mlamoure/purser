"""WebSocket transport and committed PostgreSQL fan-out for #1271 (and the
row notices ``/live`` carries since #1331)."""

import asyncio
import io
import json
import logging
import socket
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, select, text, update
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from purser import audit
from purser.admin.auth import SESSION_COOKIE
from purser.agent_ui import live_listener, live_presence, live_routes, requests, settings
from purser.agent_ui.live_listener import Listener
from purser.api.app import create_app
from purser.feed import service
from purser.holdings import prices, projection
from purser.live import hub as live_hub
from purser.live import routes as client_live_routes
from purser.models import AgentRequest, ApiToken, AppSetting, AuditLog, SecurityPrice
from tests import test_lots_api, test_mcp_feed, test_prices
from tests.conftest import now, today
from tests.people import add_person
from tests.test_agent_requests import _account, _transaction, claim, create_request

bridge = test_mcp_feed.bridge
broker = test_lots_api.broker
connected = test_mcp_feed.connected


def _token(client: TestClient, name: str, scopes: list[str] | None = None) -> dict[str, str]:
    result = client.post("/tokens", json={"name": name, "scopes": scopes or ["read"]})
    assert result.status_code == 201, result.text
    return dict(result.json())


def _bearer(token: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {token['token']}"}


def _browser(client: TestClient, origin: str = "http://testserver") -> dict[str, str]:
    return {"Origin": origin, "Cookie": f"{SESSION_COOKIE}={client.cookies[SESSION_COOKIE]}"}


@pytest.fixture
def agent_timers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quick pings and clock ticks. The pong limit stays the product's: it is
    also how long the agent counts as connected, so a short one ends the
    agent's presence under a test that a loaded runner holds up (#1450)."""
    monkeypatch.setattr(live_routes, "_PING_SECONDS", 0.15)
    monkeypatch.setattr(live_hub, "CLOCK_SECONDS", 0.15)


# /live frames that are not row notices.
_SUBSCRIPTION_FRAMES = ("ready", "snapshot", "update", "unchanged")


def _await_close(socket: Any, code: int) -> None:
    with pytest.raises(WebSocketDisconnect) as closed:
        while True:
            assert socket.receive_json()["type"] in ("ping", "hello", *_SUBSCRIPTION_FRAMES)
    assert closed.value.code == code


def _subscribe(socket: Any, sub_id: str, path: str) -> Any:
    """Subscribe on /live and return the snapshot body."""
    socket.send_json({"type": "subscribe", "id": sub_id, "path": path})
    for _ in range(40):
        frame = socket.receive_json()
        # The first answer is a snapshot, or a burst's update from a later run.
        if frame.get("id") == sub_id and frame["type"] in ("snapshot", "update"):
            break
    assert frame["id"] == sub_id and frame["status"] == 200, frame
    return frame["body"]


def _next_update(socket: Any, sub_id: str) -> dict[str, Any]:
    for _ in range(40):
        frame = socket.receive_json()
        if frame["type"] == "update" and frame["id"] == sub_id:
            return dict(frame["body"])
    pytest.fail(f"No update for {sub_id} in the next 40 messages")


def _next_ping(receive: Callable[[], dict[str, Any]]) -> None:
    frame = receive()
    if frame["type"] == "hello":
        frame = receive()
    assert frame == {"type": "ping"}


def _next_changed(socket: Any) -> dict[str, Any]:
    frame = socket.receive_json()
    while frame["type"] in _SUBSCRIPTION_FRAMES:
        frame = socket.receive_json()
    assert frame["type"] == "changed"
    return frame


def test_agent_slot_and_revocation_across_apps(
    admin_client: TestClient, agent_timers: None, db_session: Session
) -> None:
    agent = _token(admin_client, "Example Agent")
    other = _token(admin_client, "Example Observer")
    with (
        TestClient(create_app()) as app_a,
        TestClient(create_app()) as app_b,
        app_a.websocket_connect("/agent-ui/socket", headers=_bearer(agent)) as older,
    ):
        _next_ping(older.receive_json)
        older.send_json({"type": "pong"})
        with app_b.websocket_connect("/agent-ui/socket", headers=_bearer(other)) as refused:
            _await_close(refused, 4009)
        with app_b.websocket_connect("/agent-ui/socket", headers=_bearer(agent)) as current:
            _next_ping(current.receive_json)
            _await_close(older, 1000)
            assert admin_client.delete(f"/tokens/{agent['id']}").is_success
            _await_close(current, 4401)

    log = db_session.execute(
        select(AuditLog.action, AuditLog.request_id).where(
            AuditLog.actor_token_id == UUID(agent["id"]),
            AuditLog.entity_type == "agent_ui",
        )
    ).all()
    assert len(log) == 4
    for generation in {request_id for _, request_id in log}:
        assert {action for action, request_id in log if request_id == generation} == {
            "agent_ui.socket_open",
            "agent_ui.socket_close",
        }


def test_first_frame_and_pong_timeout(
    admin_client: TestClient, agent_timers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_routes, "_PONG_SECONDS", 1.4)
    token = _token(admin_client, "Example Agent")
    with TestClient(create_app()) as client, client.websocket_connect("/agent-ui/socket") as agent:
        agent.send_json({"type": "auth", "token": token["token"]})
        _next_ping(agent.receive_json)
        agent.send_json({"type": "pong"})
        _next_ping(agent.receive_json)
        _await_close(agent, 1008)


def test_first_frame_timeout(admin_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_routes, "_AUTH_SECONDS", 0.05)
    with TestClient(create_app()) as client, client.websocket_connect("/agent-ui/socket") as agent:
        _await_close(agent, 4401)


def test_agent_rejects_url_cookie_scope_and_disallowed_frames(
    admin_client: TestClient,
    agent_timers: None,
) -> None:
    agent = _token(admin_client, "Example Agent")
    session = admin_client.cookies[SESSION_COOKIE]
    writer = _token(admin_client, "Example Writer", ["write"])
    with TestClient(create_app()) as client:
        refusals = [
            (f"/agent-ui/socket?token={agent['token']}", {}),
            ("/agent-ui/socket", _bearer(writer)),
            ("/agent-ui/socket", {"Authorization": f"Bearer {session}"}),
            ("/agent-ui/socket", {**_browser(admin_client), **_bearer(agent)}),
        ]
        for path, headers in refusals:
            with (
                pytest.raises(WebSocketDisconnect) as closed,
                client.websocket_connect(
                    path,
                    headers=headers,
                ),
            ):
                pytest.fail("invalid authentication admitted")
            assert closed.value.code == 4401
        for data, code in [(b"x" * 4097, 1009), (b"small", 1008)]:
            with client.websocket_connect("/agent-ui/socket", headers=_bearer(agent)) as socket:
                _next_ping(socket.receive_json)
                socket.send_bytes(data)
                _await_close(socket, code)


def test_browser_origin_and_sign_out(admin_client: TestClient) -> None:
    with TestClient(create_app()) as client:
        missing_origin = {"Cookie": _browser(admin_client)["Cookie"]}
        invalid = [
            (missing_origin, 4403),
            (_browser(admin_client, "http://foreign.example"), 4403),
            (_browser(admin_client, "http://testserver/path"), 4403),
        ]
        for headers, code in invalid:
            with (
                pytest.raises(WebSocketDisconnect) as closed,
                client.websocket_connect(
                    "/live",
                    headers=headers,
                ),
            ):
                pytest.fail("invalid browser authentication admitted")
            assert closed.value.code == code
        with client.websocket_connect("/live", headers=_browser(admin_client)) as session:
            assert session.receive_json()["type"] == "ready"
            assert admin_client.post("/auth/logout").is_success
            _await_close(session, 4401)


def test_browser_uses_public_origin_and_enforces_expiry(
    admin_client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from purser.config import get_settings

    monkeypatch.setattr(get_settings(), "public_url", "https://purser.example")
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client, "https://purser.example:443"),
        ) as socket,
    ):
        # The open socket rechecks the database without advancing last_used_at.
        db_session.execute(
            update(ApiToken)
            .where(ApiToken.kind == "session")
            .values(
                expires_at=now() - timedelta(seconds=1),
            )
        )
        _change(db_session, "user", uuid4())
        db_session.commit()
        _await_close(socket, 4401)


def _change(db: Session, kind: str, entity_id: UUID, actor: UUID | None = None) -> None:
    audit.record(
        db,
        actor_token_id=actor,
        action=f"{kind}.update",
        entity_type=kind,
        entity_id=entity_id,
        after={"private_example": "Example Payee", "amount": "12.34"},
    )


def _changed(kind: str, entity_id: UUID | str, **extra: Any) -> dict[str, Any]:
    return {"type": "changed", "entities": [{"type": kind, "id": str(entity_id)}], **extra}


def test_two_listeners_receive_one_committed_change_and_bulk(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    original, after_savepoint, discarded = uuid4(), uuid4(), uuid4()
    with (
        TestClient(create_app()) as app_a,
        TestClient(create_app()) as app_b,
        app_a.websocket_connect("/live", headers=_browser(admin_client)) as first,
        app_b.websocket_connect("/live", headers=_browser(admin_client)) as second,
    ):
        _change(db_session, "account", discarded)
        db_session.rollback()
        _change(db_session, "account", original)
        savepoint = db_session.begin_nested()
        _change(db_session, "account", discarded)
        savepoint.rollback()
        with db_session.begin_nested():
            _change(db_session, "transaction", after_savepoint)
        _change(db_session, "account", original)
        db_session.commit()
        for browser in (first, second):
            assert _next_changed(browser) == {
                "type": "changed",
                "entities": [
                    {"type": "account", "id": str(original)},
                    {"type": "transaction", "id": str(after_savepoint)},
                ],
            }

        for _ in range(101):
            _change(db_session, "transaction", uuid4())
        db_session.commit()
        for browser in (first, second):
            assert _next_changed(browser) == {"type": "changed", "bulk": True}
        marker = uuid4()
        _change(db_session, "transaction", marker)
        db_session.commit()
        for browser in (first, second):
            assert _next_changed(browser) == _changed("transaction", marker)


def test_entity_projection_preserves_audit_actor_and_withholds_identity_changes(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    actor = _token(admin_client, "Example Agent")
    token_id = UUID(actor["id"])
    imported, manual = uuid4(), uuid4()
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as socket,
    ):
        _change(db_session, "user", uuid4(), token_id)
        _change(db_session, "api_token", token_id, token_id)
        db_session.commit()
        assert _next_changed(socket) == {"type": "changed", "bulk": True}

        _change(db_session, "transaction", imported)
        _change(db_session, "transaction", manual, token_id)
        db_session.commit()
        frames = [_next_changed(socket), _next_changed(socket)]
        assert _changed("transaction", imported) in frames
        assert _changed("transaction", manual, token_id=str(token_id)) in frames


def test_ledger_correction_uses_public_transaction_identity(admin_client: TestClient) -> None:
    account = admin_client.post(
        "/accounts",
        json={"name": "Sample Checking", "type": "checking", "path": "assets.checking"},
    )
    assert account.status_code == 201, account.text
    category = admin_client.post(
        "/categories",
        json={"name": "Sample Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    assert category.status_code == 201, category.text
    budget = admin_client.post(
        "/budgets",
        json={
            "name": "Sample Budget",
            "starts_on": today().replace(day=1).isoformat(),
            "lines": [{"category": "expenses.groceries", "amount": "50.00"}],
        },
    )
    assert budget.status_code == 201, budget.text
    created = admin_client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "amount": "-14.00",
            "date": today().isoformat(),
            "status": "posted",
        },
    )
    assert created.status_code == 201, created.text
    public_id = created.json()["id"]
    token = _token(admin_client, "Example Agent", ["read", "write"])
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as socket,
    ):
        for amount in ("-15.00", "-16.00"):
            corrected = client.patch(
                f"/transactions/{public_id}",
                headers=_bearer(token),
                json={"amount": amount},
            )
            assert corrected.is_success, corrected.text
            assert _next_changed(socket) == _changed("transaction", public_id, token_id=token["id"])
            accounts = admin_client.get("/accounts", params={"include_balances": True}).json()
            checking = next(row for row in accounts if row["id"] == account.json()["id"])
            assert Decimal(checking["balance"]) == Decimal(amount)
            lines = admin_client.get(f"/budgets/{budget.json()['id']}/status").json()["lines"]
            groceries = next(line for line in lines if line["category"] == "expenses.groceries")
            assert Decimal(groceries["actual"]) == -Decimal(amount)


def test_listener_loss_keeps_the_socket_and_resumes(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    def listener_pids() -> set[int]:
        pids = set(
            db_session.scalars(
                text("SELECT pid FROM pg_stat_activity WHERE query = 'LISTEN purser_agent_ui'")
            )
        )
        db_session.rollback()
        return pids

    # A live socket waits for its serving app's listener. Establish the
    # baseline before the second app starts its own connection.
    with admin_client.websocket_connect("/live", headers=_browser(admin_client)) as baseline:
        assert baseline.receive_json()["type"] == "ready"
    previous = listener_pids()
    with (
        TestClient(create_app()) as client,
        client.websocket_connect("/live", headers=_browser(admin_client)) as socket,
    ):
        (pid,) = listener_pids() - previous
        assert db_session.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        deadline = time.monotonic() + 10
        while not (listener_pids() - previous - {pid}) and time.monotonic() < deadline:
            time.sleep(0.05)
        # The hub resubscribes and refreshes every subscription; the socket
        # stays open and later notices arrive on it.
        time.sleep(0.3)
        changed = uuid4()
        _change(db_session, "transaction", changed)
        db_session.commit()
        assert _next_changed(socket) == _changed("transaction", changed)


def test_slow_subscriber_does_not_hold_up_listener(migrated_engine: Engine) -> None:
    async def dispatch() -> None:
        listener = Listener()
        listener._ready.set()
        with listener.subscribe() as slow, listener.subscribe() as current:
            listener._dispatch('{"type":"summary"}')
            assert current.empty()
            summary = live_listener._seal({"type": "summary"}).decode()
            for _ in range(slow.maxsize + 1):
                listener._dispatch(summary)
                assert current.get_nowait() == {"type": "summary"}
            assert slow.get_nowait() is None

    asyncio.run(dispatch())


def test_member_does_not_receive_other_actors_or_password_reset_details(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    credentials = {"email": "reader@example.com", "password": "example-reader-passphrase"}
    add_person(**credentials)
    other = add_person("other@example.com", "example-other-passphrase")
    actor = _token(admin_client, "Example Agent")
    actor_id = UUID(actor["id"])
    with TestClient(create_app()) as member:
        assert member.post("/auth/login", json=credentials).is_success
        with member.websocket_connect("/live", headers=_browser(member)) as browser:
            assert admin_client.post(f"/users/{other}/password-reset").status_code == 201
            assert _next_changed(browser) == {"type": "changed", "bulk": True}
            entity_id = uuid4()
            _change(db_session, "transaction", entity_id, actor_id)
            db_session.commit()
            assert _next_changed(browser) == _changed("transaction", entity_id)
            assert admin_client.delete(f"/tokens/{actor_id}").is_success
            assert _next_changed(browser) == {"type": "changed", "bulk": True}


def test_scheduled_sync_sends_system_change(
    admin_client: TestClient,
    connected: str,
    bridge: test_mcp_feed.StubBridge,
) -> None:
    bridge.rows = [test_mcp_feed._row(2, "-9.00", "Example Market")]
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        service.sync_all_active()
        items = admin_client.get("/transactions", params={"account": test_mcp_feed.PATH}).json()[
            "items"
        ]
        assert len(items) == 1
        frame = _next_changed(browser)
        assert {"type": "transaction", "id": items[0]["id"]} in frame["entities"]
        assert "token_id" not in frame
        assert "Example Market" not in str(frame)


def test_skipped_socket_cleanup_does_not_hold_the_slot(
    admin_client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = _token(admin_client, "Example Agent")
    other = _token(admin_client, "Example Replacement")
    owner_now = datetime.now(UTC)

    class OwnerClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return owner_now.astimezone(tz) if tz is not None else owner_now.replace(tzinfo=None)

    monkeypatch.setattr(live_presence, "datetime", OwnerClock)
    monkeypatch.setattr(live_routes, "_PING_SECONDS", 0.05)
    # Time enough to be admitted and pinged on a loaded machine: the count
    # starts before the socket is admitted.
    monkeypatch.setattr(live_routes, "_PONG_SECONDS", 3.0)
    # Model the listener surviving as the release transaction times out.
    monkeypatch.setattr(live_presence, "release", lambda _: None)
    with (
        TestClient(create_app()) as client,
        client.websocket_connect("/live", headers=_browser(admin_client)) as browser,
    ):
        with client.websocket_connect("/agent-ui/socket", headers=_bearer(agent)) as older:
            _next_ping(older.receive_json)
            _await_close(older, 1008)
        # The stream uses a monotonic timer. Advance the separate owner clock
        # only after disconnect, while the skipped cleanup still holds the slot.
        assert live_presence.active_agent(db_session) == UUID(agent["id"])
        owner_now += timedelta(seconds=4)
        assert live_presence.active_agent(db_session) is None
        with client.websocket_connect("/agent-ui/socket", headers=_bearer(other)) as current:
            _next_ping(current.receive_json)
        changed = uuid4()
        _change(db_session, "transaction", changed)
        db_session.commit()
        assert _next_changed(browser) == _changed("transaction", changed)


@pytest.mark.parametrize("root_path", ["", "/live-prefix"])
def test_real_upgrade_does_not_log_credentials_and_caps_utf8_frames(
    admin_client: TestClient,
    agent_timers: None,
    root_path: str,
) -> None:
    token = _token(admin_client, "Example Agent")
    other = _token(admin_client, "Example Observer")
    captured = io.StringIO()
    handler = logging.StreamHandler(captured)
    logger = logging.getLogger("uvicorn.error")
    access_logger = logging.getLogger("uvicorn.access")
    previous_level = logger.level
    previous_access_level = access_logger.level
    logger.addHandler(handler)
    access_logger.addHandler(handler)
    query_marker = "synthetic-url-credential"
    try:
        with socket.socket() as bound:
            bound.bind(("127.0.0.1", 0))
            url = f"ws://127.0.0.1:{bound.getsockname()[1]}/agent-ui/socket"
            server = uvicorn.Server(
                uvicorn.Config(
                    "purser.api.app:create_app",
                    factory=True,
                    log_config=None,
                    log_level="debug",
                    root_path=root_path,
                    ws_max_size=client_live_routes.MAX_SOCKET_FRAME_BYTES,
                )
            )
            thread = threading.Thread(target=server.run, kwargs={"sockets": [bound]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert server.started

                for socket_url in (url, url.replace("/agent-ui/socket", "/live")):
                    with (
                        pytest.raises(InvalidStatus) as rejected,
                        connect(f"{socket_url}?token={query_marker}", open_timeout=3),
                    ):
                        pytest.fail("URL credential admitted")
                    assert rejected.value.response.status_code == 403
                    http_url = socket_url.replace("ws://", "http://")
                    no_upgrade = httpx.get(f"{http_url}?token={query_marker}")
                    assert no_upgrade.status_code == 400
                with connect(url, open_timeout=3) as agent:
                    agent.send(json.dumps({"type": "auth", "token": token["token"]}))
                    _next_ping(lambda: json.loads(agent.recv(timeout=3)))
                    with (
                        connect(url, additional_headers=_bearer(other), open_timeout=3) as second,
                        pytest.raises(ConnectionClosed) as refused,
                    ):
                        second.recv(timeout=3)
                    assert refused.value.rcvd is not None and refused.value.rcvd.code == 4009
                    agent.send("é" * 2049)
                    with pytest.raises(ConnectionClosed) as oversized:
                        while True:
                            agent.recv(timeout=3)
                    assert oversized.value.rcvd is not None and oversized.value.rcvd.code == 1009
                # /live under the server's real frame limit: a long query fits,
                # its own 16 KiB limit closes with 1009.
                live_url = url.replace("/agent-ui/socket", "/live")
                with connect(live_url, additional_headers=_bearer(other), open_timeout=3) as live:
                    assert json.loads(live.recv(timeout=3))["type"] == "ready"
                    long_query = {"q": "x" * 8000}
                    live.send(
                        json.dumps(
                            {
                                "type": "subscribe",
                                "id": "s",
                                "path": "/accounts",
                                "query": long_query,
                            }
                        )
                    )
                    # An app's first subscription builds its OpenAPI document:
                    # over 2 s of CPU, and more than 10 s on a loaded runner.
                    frame = json.loads(live.recv(timeout=60))
                    while frame.get("id") != "s":
                        frame = json.loads(live.recv(timeout=60))
                    live.send("x" * (client_live_routes.MAX_MESSAGE_BYTES + 1))
                    with pytest.raises(ConnectionClosed) as oversized:
                        while True:
                            live.recv(timeout=3)
                    assert oversized.value.rcvd is not None and oversized.value.rcvd.code == 1009
                with connect(url, additional_headers=_bearer(token), open_timeout=3) as agent:
                    _next_ping(lambda: json.loads(agent.recv(timeout=3)))
                    assert admin_client.delete(f"/tokens/{token['id']}").is_success
                    with pytest.raises(ConnectionClosed) as revoked:
                        while True:
                            agent.recv(timeout=3)
                    assert revoked.value.rcvd is not None and revoked.value.rcvd.code == 4401
            finally:
                server.should_exit = True
                thread.join(timeout=5)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        access_logger.removeHandler(handler)
        access_logger.setLevel(previous_access_level)
    assert f"WebSocket {root_path}/agent-ui/socket" in captured.getvalue()
    assert f"GET {root_path}/agent-ui/socket HTTP/1.1" in captured.getvalue()
    assert query_marker not in captured.getvalue()
    assert token["token"] not in captured.getvalue()
    assert other["token"] not in captured.getvalue()


def test_notification_byte_limit_falls_back_to_bulk(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    user_id = UUID(admin_client.get("/auth/me").json()["user"]["id"])
    actors = [
        ApiToken(
            user_id=user_id,
            id=uuid4(),
            name=f"Example Writer {idx}",
            token_hash=uuid4().hex,
            scopes=["read", "write"],
        )
        for idx in range(55)
    ]
    db_session.add_all(actors)
    db_session.commit()
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        # These groups fit in plaintext. Encryption puts the notice over 8 kB.
        for actor in actors:
            _change(db_session, "transaction", uuid4(), actor.id)
        db_session.commit()
        assert _next_changed(browser) == {"type": "changed", "bulk": True}


def test_reporting_role_cannot_read_change_attribution(
    admin_client: TestClient,
    db_session: Session,
    migrated_engine: Engine,
) -> None:
    token_id = _token(admin_client, "Example Writer", ["read", "write"])["id"]
    entity = uuid4()
    args, kwargs = migrated_engine.dialect.create_connect_args(migrated_engine.url)
    with (
        psycopg.connect(*args, **kwargs, autocommit=True) as reporting,
        TestClient(create_app()) as client,
        client.websocket_connect("/live", headers=_browser(admin_client)) as browser,
    ):
        reporting.execute("SET ROLE purser_read")
        reporting.execute("LISTEN purser_agent_ui")
        _change(db_session, "transaction", entity, UUID(token_id))
        db_session.commit()
        with closing(reporting.notifies(timeout=3, stop_after=1)) as notices:
            (notice,) = notices
        assert token_id not in notice.payload
        assert str(entity) not in notice.payload
        assert _next_changed(browser) == _changed("transaction", entity, token_id=token_id)


def test_holding_and_lot_writes_name_their_rows(
    admin_client: TestClient,
    broker: str,
) -> None:
    first_date = today() - timedelta(days=3)
    next_date = today() + timedelta(days=30)
    body = {
        "as_of": (first_date - timedelta(days=3)).isoformat(),
        "captured_at": now().isoformat(),
        "completeness": "complete",
        "awards": [
            {
                "symbol": "EXMP",
                "grant_ref": "Example grant",
                "granted_on": (today() - timedelta(days=30)).isoformat(),
                "granted_quantity": "20",
                "schedule": [
                    {"vest_date": first_date.isoformat(), "quantity": "10"},
                    {"vest_date": next_date.isoformat(), "quantity": "10"},
                ],
            }
        ],
    }
    capture = f"/accounts/{broker}/award-captures"
    preview = admin_client.post(capture, json=body)
    assert preview.is_success, preview.text
    applied = admin_client.post(
        capture,
        json={
            **body,
            "dry_run": False,
            "expect_hash": preview.json()["plan_hash"],
        },
    )
    assert applied.is_success, applied.text
    [award] = admin_client.get(f"/accounts/{broker}/awards").json()["awards"]
    path = f"/awards/{award['id']}"
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        vest = admin_client.post(
            f"{path}/vests",
            json={
                "vest_date": first_date.isoformat(),
                "gross_quantity": "10",
                "withheld_quantity": "4",
                "fmv": "120",
            },
        )
        assert vest.is_success, vest.text
        vested, upcoming = admin_client.get(path).json()["vests"]
        assert vested["status"] == "vested"
        # Holding rows are highlight targets (#1341 2c): the vest names its
        # position (the lot it opens is a new row, audited with the event).
        positions = admin_client.get(f"/accounts/{broker}/positions").json()
        position = next(row for row in positions if row["symbol"] == "EXMP")
        frame = _next_changed(browser)
        assert frame["entities"] == [{"type": "position", "id": position["id"]}]

        renamed = admin_client.patch(f"/lots/{vested['lot_id']}", json={"plan": "Example"})
        assert renamed.is_success, renamed.text
        frame = _next_changed(browser)
        assert {"type": "lot", "id": vested["lot_id"]} in frame["entities"]

        updated = admin_client.patch(
            f"/award-vests/{upcoming['id']}",
            json={"status": "forfeited"},
        )
        assert updated.is_success, updated.text
        assert _next_changed(browser) == {"type": "changed", "bulk": True}


def test_manual_close_correction_refreshes_without_holding_ids(
    admin_client: TestClient,
    broker: str,
) -> None:
    test_prices._hold(broker, "EXMP", "2", 3)
    test_prices._hold(broker, "ALT", "3", 3)
    price = {"symbol": "EXMP", "date": today().isoformat(), "close": "10"}
    assert admin_client.post("/prices", json=price).is_success
    path = f"/accounts/{broker}/positions"

    def priced_position() -> dict[str, Any]:
        return next(row for row in admin_client.get(path).json() if row["symbol"] == "EXMP")

    position = priced_position()
    assert Decimal(position["market_value"]) == Decimal("20")
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        assert admin_client.post("/prices", json={**price, "close": "15"}).is_success
        assert _next_changed(browser) == {"type": "changed", "bulk": True}
        assert Decimal(priced_position()["market_value"]) == Decimal("30")


def _next_type(socket: Any, kind: str) -> dict[str, Any]:
    for _ in range(20):
        frame = socket.receive_json()
        if frame["type"] == kind:
            return frame
    pytest.fail(f"No {kind} frame in the next 20 messages")


def test_agent_queue_and_browser_updates_cross_processes(admin_client: TestClient) -> None:
    reader = _token(admin_client, "Example Agent")
    queued = create_request(admin_client, text="Explain this example")
    with (
        TestClient(create_app()) as receiver,
        receiver.websocket_connect("/live", headers=_browser(admin_client)) as browser,
    ):
        assert _subscribe(browser, "summary", "/agent-requests/summary")["queued"] == 1
        with receiver.websocket_connect("/agent-ui/socket", headers=_bearer(reader)) as agent:
            assert agent.receive_json() == {
                "type": "hello",
                "protocol": 1,
                "agent_name": "Agent",
                "queued": 1,
            }
            (rest_item,) = admin_client.get("/agent-requests", headers=_bearer(reader)).json()
            socket_item = agent.receive_json()
            assert socket_item["type"] == "request.queued"
            assert set(rest_item) - set(socket_item["request"]) == {
                "subject",
                "subject_more",
                "last_text",
                "last_from",
                "last_own",
                "last_at",
            }
            assert socket_item["request"] == {key: rest_item[key] for key in socket_item["request"]}

            new = create_request(admin_client, text="Check another example")
            queued_notice = _next_type(agent, "request.queued")
            assert queued_notice["request"]["id"] == new["id"]
            assert queued_notice["request"]["text_preview"] == "Check another example"
            assert _next_update(browser, "summary")["queued"] == 2
            assert _subscribe(browser, "new", f"/agent-requests/{new['id']}")["status"] == "queued"
            taken = claim(admin_client, new["id"], _bearer(reader))
            assert _next_type(agent, "request.updated") == {
                "type": "request.updated",
                "id": new["id"],
                "status": "claimed",
                "reason": "claimed",
            }
            assert _next_update(browser, "new")["status"] == "claimed"
            assert admin_client.post(
                f"/agent-requests/{new['id']}/reply",
                json={"text": "Please check tomorrow too"},
            ).is_success
            assert _next_type(agent, "request.updated")["reason"] == "reply"
            released = admin_client.post(
                f"/agent-requests/{new['id']}/release",
                headers=_bearer(reader),
                json={"claim_id": taken["claim_id"]},
            )
            assert released.is_success, released.text
            again = _next_type(agent, "request.queued")["request"]
            assert again["id"] == new["id"] and again["text_preview"] == "Please check tomorrow too"
            assert again["follow_up"] is True
            assert rest_item["id"] == queued["id"]


def test_live_conversation_reads_follow_the_answer(admin_client: TestClient) -> None:
    queue = "/agent-requests"
    cash = _account(admin_client, "Example checking", "checking")
    before = _account(admin_client, "Materials", "category_expense", category=True)
    after = _account(admin_client, "Equipment", "category_expense", category=True)
    tx = _transaction(admin_client, account=cash["path"], category=before["path"])
    agent = _token(admin_client, "Example Agent", ["read", "write"])
    row = create_request(admin_client, mode="change", text="Move these materials to Equipment.")
    path = f"{queue}/{row['id']}"
    held = claim(admin_client, row["id"], _bearer(agent))
    assert admin_client.patch(
        f"/transactions/{tx['id']}",
        headers=_bearer(agent),
        json={"category": after["path"]},
    ).is_success
    with admin_client.websocket_connect("/live", headers=_browser(admin_client)) as browser:
        (listed,) = _subscribe(browser, "list", queue)
        assert listed["last_own"] is True
        thread = _subscribe(browser, "thread", path)
        assert thread["entries"][0]["own"] is True
        assert thread["working_on"] == thread["entries"][0]["id"]
        changes = _subscribe(browser, "changes", f"{path}/changes")
        assert changes["active_changed"] == 1
        (record,) = changes["record"]
        assert record["answer_id"] is None and record["label"] == "Example Studio"
        assert admin_client.post(
            f"{path}/answer",
            headers=_bearer(agent),
            json={
                "claim_id": held["claim_id"],
                "text": "**Moved to Equipment.**\n\n- Updated the register.",
                "changes": [],
            },
        ).is_success
        updated = {}
        for _ in range(40):
            frame = browser.receive_json()
            if frame["type"] == "update" and frame["id"] in {"list", "thread", "changes"}:
                updated[frame["id"]] = frame["body"]
                if len(updated) == 3:
                    break
        assert set(updated) == {"list", "thread", "changes"}
        answer = updated["thread"]["entries"][-1]
        assert answer["worked_seconds"] is not None
        assert answer["in_reply_to"] == thread["working_on"]
        assert updated["thread"]["working_on"] is None
        assert answer["text"] == "**Moved to Equipment.**\n\n- Updated the register."
        assert updated["list"][0]["last_text"] == "Moved to Equipment. Updated the register."
        assert updated["changes"]["record"][0]["answer_id"] == answer["id"]
        assert updated["changes"]["answer_changed"] == {answer["id"]: 1}
        assert updated["changes"]["active_changed"] == 0
        assert updated["changes"]["overlap_answers"] == []
        for sub_id, url in (("list", queue), ("thread", path), ("changes", f"{path}/changes")):
            assert updated[sub_id] == admin_client.get(url).json()


def test_socket_presence_agrees_with_rest_and_pong_refreshes_contact(
    admin_client: TestClient,
    db_session: Session,
    agent_timers: None,
) -> None:
    token = _token(admin_client, "Example Agent")
    with (
        TestClient(create_app()) as receiver,
        receiver.websocket_connect("/live", headers=_browser(admin_client)) as browser,
    ):
        assert _subscribe(browser, "s", "/agent-requests/summary")["agent"]["state"] == "never"
        with receiver.websocket_connect("/agent-ui/socket", headers=_bearer(token)) as agent:
            assert agent.receive_json()["type"] == "hello"
            # `hello` follows every write of the connection, so REST's answer is
            # final; the socket may first show a state from between those writes.
            rest = admin_client.get("/agent-requests/summary").json()
            assert rest["agent"]["state"] == "connected"
            assert rest["agent"]["token_name"] == "Example Agent"
            connected = _next_update(browser, "s")
            while connected != rest:
                connected = _next_update(browser, "s")
            checkpoint = db_session.get(AppSetting, "agent_ui_last_heard")
            assert checkpoint is not None
            checkpoint.value = {
                **checkpoint.value,
                "at": (now() - timedelta(minutes=2)).isoformat(),
            }
            db_session.commit()
            _next_ping(agent.receive_json)
            agent.send_json({"type": "pong"})
            refreshed = _next_update(browser, "s")
            if refreshed["agent"]["last_heard_at"] < connected["agent"]["last_heard_at"]:
                # A periodic check can see the aged checkpoint before pong reaches the server.
                refreshed = _next_update(browser, "s")
            assert refreshed["agent"]["last_heard_at"] > connected["agent"]["last_heard_at"]
        assert _next_update(browser, "s")["agent"]["state"] == "disconnected"
        assert admin_client.get("/agent-requests", headers=_bearer(token)).is_success
        assert admin_client.get("/agent-requests/summary").json()["agent"]["state"] == "connected"


def test_presentation_change_updates_the_settings_subscription(admin_client: TestClient) -> None:
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        assert _subscribe(browser, "ui", "/config/agent-ui")["agent_ui_enabled"] is True
        assert admin_client.put("/config", json={"agent_ui_enabled": False}).is_success
        assert _next_update(browser, "ui") == admin_client.get("/config/agent-ui").json()


def test_live_change_uses_open_unexpired_claims_only(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    writer = _token(admin_client, "Example Writer", ["read", "write"])
    actor_id = UUID(writer["id"])
    ids = [create_request(admin_client)["id"] for _ in range(3)]
    for request_id in ids:
        claim(admin_client, request_id, _bearer(writer))
    expired = db_session.get(AgentRequest, UUID(ids[-1]))
    assert expired is not None
    expired.lease_until = now() - timedelta(minutes=1)
    db_session.commit()
    entity = uuid4()
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        _change(db_session, "transaction", entity, actor_id)
        db_session.commit()
        assert _next_changed(browser) == _changed(
            "transaction",
            entity,
            token_id=writer["id"],
            request_ids=sorted(ids[:2]),
        )


def test_idle_browser_and_expired_agent_close_without_a_notice(
    admin_client: TestClient,
    db_session: Session,
    agent_timers: None,
) -> None:
    token = _token(admin_client, "Example Agent")
    with (
        TestClient(create_app()) as client,
        client.websocket_connect("/live", headers=_browser(admin_client)) as browser,
        client.websocket_connect("/agent-ui/socket", headers=_bearer(token)) as agent,
    ):
        assert browser.receive_json()["type"] == "ready"
        assert agent.receive_json()["type"] == "hello"
        session = db_session.scalar(select(ApiToken).where(ApiToken.kind == "session"))
        api = db_session.get(ApiToken, UUID(token["id"]))
        assert session is not None and api is not None
        session.last_used_at = now() - timedelta(days=1)
        api.expires_at = now() - timedelta(seconds=1)
        db_session.commit()
        _await_close(browser, 4401)
        _await_close(agent, 4401)


def test_change_keeps_the_claim_window_at_the_audited_write(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    token = _token(admin_client, "Example Writer", ["read", "write"])
    first, second = [create_request(admin_client)["id"] for _ in range(2)]
    original = claim(admin_client, first, _bearer(token))
    entity = uuid4()
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        _change(db_session, "transaction", entity, UUID(token["id"]))
        db_session.flush()
        released = admin_client.post(
            f"/agent-requests/{first}/release",
            headers=_bearer(token),
            json={"claim_id": original["claim_id"]},
        )
        assert released.is_success, released.text
        claim(admin_client, second, _bearer(token))
        db_session.commit()
        assert _next_type(browser, "changed") == _changed(
            "transaction",
            entity,
            token_id=token["id"],
            request_ids=[first],
        )


def test_compact_notice_reads_mode_and_preview_from_one_snapshot(
    admin_client: TestClient,
    db_session: Session,
) -> None:
    request = create_request(admin_client, text="Explain this example")
    target = db_session.connection()
    replied = False

    def reply_between_reads(connection: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        nonlocal replied
        if connection is target and "FROM agent_requests" in sql and not replied:
            replied = True
            updated = admin_client.post(
                f"/agent-requests/{request['id']}/reply",
                json={"text": "Please change this example", "mode": "change"},
            )
            assert updated.is_success, updated.text

    engine = target.engine
    event.listen(engine, "after_cursor_execute", reply_between_reads)
    try:
        before = requests.compact_item(db_session, UUID(request["id"]))
        assert replied and before is not None
        assert (before.mode, before.text_preview) == ("question", "Explain this example")
        after = requests.compact_item(db_session, UUID(request["id"]))
        assert after is not None
        assert (after.mode, after.text_preview) == ("change", "Please change this example")
    finally:
        event.remove(engine, "after_cursor_execute", reply_between_reads)


def test_last_heard_uses_new_socket_token_inside_checkpoint_window(
    admin_client: TestClient,
) -> None:
    first = _token(admin_client, "Example Agent A")
    second = _token(admin_client, "Example Agent B")
    with (
        TestClient(create_app()) as client,
        client.websocket_connect("/live", headers=_browser(admin_client)) as browser,
    ):
        assert _subscribe(browser, "s", "/agent-requests/summary")["agent"]["state"] == "never"
        for token, name in ((first, "Example Agent A"), (second, "Example Agent B")):
            with client.websocket_connect("/agent-ui/socket", headers=_bearer(token)) as agent:
                assert agent.receive_json()["type"] == "hello"
                present = _next_update(browser, "s")["agent"]
                assert (present["state"], present["token_name"]) == ("connected", name)
            absent = _next_update(browser, "s")["agent"]
            assert (absent["state"], absent["token_name"]) == ("disconnected", name)
    assert admin_client.get("/agent-requests/summary").json()["agent"]["token_name"] == (
        "Example Agent B"
    )


def test_ledger_notices_do_not_postpone_the_presence_timer(
    admin_client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = _token(admin_client, "Example Agent")
    token = db_session.get(ApiToken, UUID(agent["id"]))
    assert token is not None
    settings.hear(db_session, token)
    db_session.commit()
    monkeypatch.setattr(live_hub, "CLOCK_SECONDS", 0.25)
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        assert _subscribe(browser, "s", "/agent-requests/summary")["agent"]["state"] == "connected"
        checkpoint = db_session.get(AppSetting, settings.LAST_HEARD)
        assert checkpoint is not None
        checkpoint.value = {**checkpoint.value, "at": (now() - timedelta(minutes=6)).isoformat()}
        db_session.commit()
        disconnected = False
        for _ in range(10):
            entity = uuid4()
            _change(db_session, "transaction", entity)
            db_session.commit()
            frame = browser.receive_json()
            while frame["type"] == "update":
                disconnected = disconnected or frame["body"]["agent"]["state"] == "disconnected"
                frame = browser.receive_json()
            assert frame == _changed("transaction", entity)
            time.sleep(0.05)
        assert disconnected


def test_provider_close_removal_refreshes_without_holding_ids(
    admin_client: TestClient,
    broker: str,
    db_session: Session,
) -> None:
    test_prices._hold(broker, "EXMP", "2", 3)
    before = today() - timedelta(days=1)
    assert admin_client.post(
        "/prices",
        json={"symbol": "EXMP", "date": before.isoformat(), "close": "10"},
    ).is_success
    db_session.add(
        SecurityPrice(
            symbol="EXMP",
            price_date=today(),
            source="tiingo",
            close=Decimal("15"),
        )
    )
    projection.project_account(db_session, projection.lock_account(db_session, UUID(broker)))
    db_session.commit()
    path = f"/accounts/{broker}/positions"
    (position,) = admin_client.get(path).json()
    assert Decimal(position["market_value"]) == Decimal("30")
    with (
        TestClient(create_app()) as client,
        client.websocket_connect(
            "/live",
            headers=_browser(admin_client),
        ) as browser,
    ):
        assert admin_client.delete("/prices/symbols/EXMP/provider-closes").is_success
        assert _next_changed(browser) == {"type": "changed", "bulk": True}
        (repriced,) = admin_client.get(path).json()
        assert Decimal(repriced["market_value"]) == Decimal("20")


@pytest.mark.usefixtures("no_benchmarks")  # one symbol fetched, as counted below
def test_provider_repricing_sends_one_refresh_without_holding_ids(
    admin_client: TestClient,
    broker: str,
    db_session: Session,
) -> None:
    test_prices._tiingo(admin_client)
    test_prices._hold(broker, "EXMP", "2", 3)
    assert admin_client.post(
        "/prices",
        json={"symbol": "EXMP", "date": (today() - timedelta(days=1)).isoformat(), "close": "10"},
    ).is_success
    path = f"/accounts/{broker}/positions"
    (position,) = admin_client.get(path).json()
    assert Decimal(position["market_value"]) == Decimal("20")
    with (
        test_prices._client(
            lambda _: httpx.Response(200, text=test_prices._closes((today(), "15")))
        ) as provider,
        TestClient(create_app()) as client,
        client.websocket_connect("/live", headers=_browser(admin_client)) as browser,
    ):
        assert browser.receive_json()["type"] == "ready"
        assert prices.run_fetch(today=today(), client=provider).fetched == 1
        (repriced,) = admin_client.get(path).json()
        assert Decimal(repriced["market_value"]) == Decimal("30")
        marker = uuid4()
        _change(db_session, "transaction", marker)
        db_session.commit()
        assert browser.receive_json() == {"type": "changed", "bulk": True}
        assert browser.receive_json() == _changed("transaction", marker)
