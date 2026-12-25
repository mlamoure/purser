"""``/live``: a subscription is exactly a REST GET (issue #1331)."""

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

from purser import audit
from purser.agent_ui.live_listener import publish
from purser.api.app import create_app
from purser.live import hub as live_hub
from purser.live import routes as live_routes
from purser.live.topics import CLOCK, OPENAPI_KEY
from purser.models import ApiToken, AuditLog
from tests import test_lots_api, test_prices
from tests.conftest import today
from tests.people import add_person
from tests.test_agent_requests import create_request
from tests.test_agent_ui_live import _bearer, _browser, _token

broker = test_lots_api.broker

# Reads whose answer records the read itself (audit rows, a session's last
# use), so a REST call after the snapshot cannot return the same bytes.
SELF_OBSERVING = {
    "/audit",
    "/audit/activity",
    "/audit/options",
    "/audit/sessions",
    "/auth/me",
    "/events",
    "/oauth/grants",
    "/tokens",
    "/users",
}


@pytest.fixture(autouse=True)
def quick_bursts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_hub, "COALESCE_SECONDS", 0.05)


@pytest.fixture
def no_clock_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the hub's 30-second clock tick out of a test that names the topics
    of a burst. Request it before ``live_client``, whose app starts the clock."""
    monkeypatch.setattr(live_hub, "CLOCK_SECONDS", 3600.0)


def _ready(socket: Any) -> dict[str, Any]:
    frame = socket.receive_json()
    assert frame["type"] == "ready", frame
    return dict(frame)


def _frame(socket: Any, sub_id: str, *kinds: str) -> dict[str, Any]:
    for _ in range(200):
        frame = socket.receive_json()
        if frame.get("id") == sub_id and frame["type"] in kinds:
            return dict(frame)
        assert not (frame.get("id") == sub_id and frame["type"] == "error"), frame
    pytest.fail(f"no {kinds} for {sub_id}")


def _subscribe(socket: Any, sub_id: str, path: str, query: dict[str, Any] | None = None) -> Any:
    socket.send_json({"type": "subscribe", "id": sub_id, "path": path, "query": query or {}})
    # The first answer is a snapshot, or a burst's update from a later run.
    frame = _frame(socket, sub_id, "snapshot", "update")
    return frame["body"]


def _settle(hub: live_hub.Hub, session: Session) -> None:
    """Wait until the hub has answered the notices of the writes so far. One
    that arrives as a test subscribes re-runs the read beside its first answer:
    right for a client, but not what a test counting reads or waiting for the
    next write's update means. Notices arrive in commit order, so one of the
    test's own comes last."""
    arrived = threading.Event()
    mark = str(uuid4())
    original = hub.note

    def note(topics: frozenset[str], notice: Any = None) -> None:
        original(topics, notice)
        if notice is not None and notice.get("mark") == mark:
            arrived.set()

    hub.note = note  # type: ignore[method-assign]
    try:
        publish(session, {"type": "tokens", "mark": mark})
        session.commit()
        assert arrived.wait(30), "the notice never reached the hub"
    finally:
        hub.note = original  # type: ignore[method-assign]
    deadline = time.monotonic() + 30
    while not (hub._flusher is None or hub._flusher.done()):
        assert time.monotonic() < deadline, "the hub is still answering"
        time.sleep(0.01)


def _seed(client: TestClient) -> dict[str, str]:
    account = client.post(
        "/accounts",
        json={"name": "Sample Checking", "type": "checking", "path": "assets.checking"},
    )
    assert account.status_code == 201, account.text
    category = client.post(
        "/categories",
        json={"name": "Sample Groceries", "type": "category_expense", "path": "expenses.groceries"},
    )
    assert category.status_code == 201, category.text
    created = client.post(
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
    return {"account": account.json()["id"], "transaction": created.json()["id"]}


@pytest.fixture
def live_client() -> Iterator[TestClient]:
    with TestClient(create_app()) as client:
        yield client


def test_snapshots_are_byte_identical_to_rest(
    admin_client: TestClient, live_client: TestClient
) -> None:
    ids = _seed(admin_client)
    spec = admin_client.app.openapi()  # type: ignore[attr-defined]
    paths = [
        path
        for path, ops in spec["paths"].items()
        if "get" in ops
        and "topics" in ops["get"][OPENAPI_KEY]
        and "{" not in path
        and path not in SELF_OBSERVING
    ]
    paths += [
        f"/accounts/{ids['account']}",
        f"/accounts/{ids['account']}/balance",
        f"/transactions/{ids['transaction']}",
    ]
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        time.sleep(0.3)  # let the seed's notices pass
        for index, path in enumerate(paths):
            sub_id = f"s{index}"
            socket.send_json({"type": "subscribe", "id": sub_id, "path": path})
            while True:
                text = socket.receive_text()
                frame = json.loads(text)
                if frame.get("id") == sub_id:
                    break
            # A burst's update can be the first answer (runs are ordered).
            assert frame["type"] in ("snapshot", "update"), (path, frame)
            rest = admin_client.get(path)
            assert frame["status"] == rest.status_code, path
            if rest.headers.get("content-type", "").startswith("application/json"):
                # The response's own bytes, embedded unchanged.
                assert text.endswith(f',"body":{rest.text}}}'), path
            else:
                assert frame["body"] == rest.text, path
        # A query is part of the GET, and a refused read is refused alike.
        query = {"account": "assets.checking", "limit": 1}
        socket.send_json({"type": "subscribe", "id": "q", "path": "/transactions", "query": query})
        text = socket.receive_text()
        while json.loads(text).get("id") != "q":
            text = socket.receive_text()
        assert text.endswith(f',"body":{admin_client.get("/transactions", params=query).text}}}')


def test_read_authorization_is_the_routes_own(
    admin_client: TestClient, live_client: TestClient
) -> None:
    credentials = {"email": "reader@example.com", "password": "example-reader-passphrase"}
    add_person(**credentials)
    with TestClient(create_app()) as member:
        assert member.post("/auth/login", json=credentials).is_success
        refused = member.get("/users")
        assert refused.status_code == 403
        with live_client.websocket_connect("/live", headers=_browser(member)) as socket:
            _ready(socket)
            socket.send_json({"type": "subscribe", "id": "u", "path": "/users"})
            frame = _frame(socket, "u", "snapshot", "update")
            assert (frame["status"], frame["body"]) == (403, refused.json())


def test_a_write_in_each_topic_updates_its_subscribers(
    admin_client: TestClient, live_client: TestClient, broker: str
) -> None:
    _seed(admin_client)
    test_prices._hold(broker, "EXMP", "2", 3)
    day = today().isoformat()
    assert admin_client.post(
        "/prices", json={"symbol": "EXMP", "date": day, "close": "10"}
    ).is_success
    positions = f"/accounts/{broker}/positions"
    writer = _token(admin_client, "Example Writer", ["read", "write", "admin"])
    headers = _bearer(writer)
    cases: list[tuple[str, str, dict[str, Any], Any]] = [
        (
            "ledger",
            "/transactions",
            {"account": "assets.checking"},
            lambda: live_client.post(
                "/transactions",
                headers=headers,
                json={
                    "account": "assets.checking",
                    "category": "expenses.groceries",
                    "amount": "-3.50",
                    "date": day,
                    "status": "posted",
                },
            ),
        ),
        (
            "schedules",
            "/schedules",
            {},
            lambda: live_client.post(
                "/schedules",
                headers=headers,
                json={
                    "name": "Example Internet",
                    "account": "assets.checking",
                    "rrule": "FREQ=MONTHLY;BYMONTHDAY=3",
                    "amount": "-80.00",
                },
            ),
        ),
        (
            "budgets",
            "/budgets",
            {},
            lambda: live_client.post(
                "/budgets",
                headers=headers,
                json={
                    "name": "Example Budget",
                    "starts_on": today().replace(day=1).isoformat(),
                    "lines": [{"category": "expenses.groceries", "amount": "50.00"}],
                },
            ),
        ),
        (
            "holdings",
            positions,
            {},
            lambda: live_client.post(
                "/prices", headers=headers, json={"symbol": "EXMP", "date": day, "close": "15"}
            ),
        ),
        (
            "settings",
            "/config/agent-ui",
            {},
            lambda: live_client.put(
                "/config", headers=headers, json={"agent_ui_name": "Example Helper"}
            ),
        ),
        (
            "tokens",
            "/tokens",
            {},
            lambda: live_client.post(
                "/tokens", headers=headers, json={"name": "Example Reader", "scopes": ["read"]}
            ),
        ),
        ("agent_requests", "/agent-requests/summary", {}, lambda: create_request(admin_client)),
    ]
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        for topic, path, query, write in cases:
            _subscribe(socket, topic, path, query)
            result = write()
            assert getattr(result, "is_success", True), (topic, result.text)
            frame = _frame(socket, topic, "update")
            rest = admin_client.get(path, params=query).json()
            if topic == "tokens":
                # The REST read itself moves the session's last use.
                frame["body"], rest = [t["name"] for t in frame["body"]], [t["name"] for t in rest]
            assert frame["body"] == rest, topic
            socket.send_json({"type": "unsubscribe", "id": topic})


def test_each_route_reruns_on_exactly_its_declared_topics(
    admin_client: TestClient,
    no_clock_tick: None,
    live_client: TestClient,
    db_session: Session,
) -> None:
    """Wiring for every route at once: a notice in topic T re-runs exactly
    the subscriptions whose routes declared T.

    A notice that arrives while a burst is running joins the next one. On a
    slow runner this test outlasts the clock's 30 seconds, and a tick during
    one topic's burst made the next burst {clock, T}: every route re-ran, but
    never in a burst of T alone."""
    spec = live_client.app.openapi()  # type: ignore[attr-defined]
    declared = {
        path: set(ops["get"][OPENAPI_KEY]["topics"])
        for path, ops in spec["paths"].items()
        if "get" in ops and "topics" in ops["get"][OPENAPI_KEY] and "{" not in path
    }
    hub: live_hub.Hub = live_client.app.state.live_hub  # type: ignore[attr-defined]
    # (the burst's topics, the path re-run): a read with a side effect can
    # start its own burst, which is not the one under test.
    pushed: list[tuple[frozenset[str], str]] = []
    burst = [frozenset[str]()]
    original_run, original_flush = hub.run, hub._flush

    async def recording(key: live_hub.Key, connection: Any, *, push: bool, **kw: Any) -> Any:
        if push:
            pushed.append((burst[0], key.path))
        return await original_run(key, connection, push=push, **kw)

    async def flush(topics: frozenset[str], notices: Any) -> None:
        burst[0] = topics
        await original_flush(topics, notices)

    hub.run = recording  # type: ignore[method-assign]
    hub._flush = flush  # type: ignore[method-assign]
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        for index, path in enumerate(declared):
            socket.send_json({"type": "subscribe", "id": f"s{index}", "path": path})
            _frame(socket, f"s{index}", "snapshot", "update")
        time.sleep(0.3)
        for topic in sorted({t for topics in declared.values() for t in topics} - {CLOCK}):
            pushed.clear()
            publish(db_session, {"type": "changed", "topics": [topic], "bulk": True})
            db_session.commit()
            expected = sorted(path for path, topics in declared.items() if topic in topics)

            def reruns(topic: str = topic) -> list[str]:
                return sorted(path for topics, path in pushed if topics == {topic})

            # The burst before this one finishes first: 30 routes, 4 at a time.
            deadline = time.monotonic() + 60
            while reruns() != expected and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.2)
            assert reruns() == expected, topic


def test_a_burst_reruns_each_path_query_and_principal_once(
    admin_client: TestClient, live_client: TestClient, db_session: Session, monkeypatch: Any
) -> None:
    monkeypatch.setattr(live_hub, "COALESCE_SECONDS", 0.5)
    hub: live_hub.Hub = live_client.app.state.live_hub  # type: ignore[attr-defined]
    with (
        live_client.websocket_connect("/live", headers=_browser(admin_client)) as first,
        live_client.websocket_connect("/live", headers=_browser(admin_client)) as second,
    ):
        for socket in (first, second):
            _ready(socket)
            _subscribe(socket, "a", "/accounts")
            _subscribe(socket, "b", "/accounts")
        time.sleep(0.8)
        before = hub.runs
        for _ in range(3):
            audit.record(
                db_session,
                actor_token_id=None,
                action="transaction.update",
                entity_type="transaction",
                entity_id=uuid4(),
            )
            db_session.commit()
        time.sleep(1.5)
        assert hub.runs - before == 1


def test_resubscribing_with_the_last_etag_answers_unchanged(
    admin_client: TestClient, live_client: TestClient
) -> None:
    _seed(admin_client)
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        socket.send_json({"type": "subscribe", "id": "a", "path": "/accounts"})
        snapshot = _frame(socket, "a", "snapshot", "update")
        again = {"type": "subscribe", "id": "a", "path": "/accounts", "etag": snapshot["etag"]}
        socket.send_json(again)
        assert _frame(socket, "a", "unchanged", "snapshot") == {
            "type": "unchanged",
            "id": "a",
            "etag": snapshot["etag"],
        }
        socket.send_json({**again, "etag": "stale"})
        assert _frame(socket, "a", "unchanged", "snapshot")["etag"] == snapshot["etag"]


def test_native_client_auth_frame_refresh_and_revocation(
    admin_client: TestClient, live_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_routes, "_AUTH_INTERVAL_SECONDS", 0.0)
    first = _token(admin_client, "Example Client")
    second = _token(admin_client, "Example Client Refreshed")
    with live_client.websocket_connect("/live") as socket:
        socket.send_json({"type": "auth", "token": first["token"]})
        ready = _ready(socket)
        assert ready["protocol"] == 1 and ready["max_subscriptions"] == live_hub.MAX_SUBSCRIPTIONS
        _subscribe(socket, "a", "/accounts")
        socket.send_json({"type": "auth", "token": second["token"]})
        assert socket.receive_json()["type"] == "ready"
        # The first token's revocation no longer concerns this socket.
        assert admin_client.delete(f"/tokens/{first['id']}").is_success
        socket.send_json({"type": "subscribe", "id": "b", "path": "/accounts"})
        _frame(socket, "b", "snapshot", "update")
        assert admin_client.delete(f"/tokens/{second['id']}").is_success
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                socket.receive_json()
        assert closed.value.code == 4401


def test_native_client_is_closed_at_expiry_and_refused_without_a_valid_frame(
    admin_client: TestClient, live_client: TestClient, db_session: Session, monkeypatch: Any
) -> None:
    token = _token(admin_client, "Example Client")
    db_session.execute(
        update(ApiToken)
        .where(ApiToken.id == UUID(token["id"]))
        .values(expires_at=datetime.now(UTC) + timedelta(seconds=2))
    )
    db_session.commit()
    with live_client.websocket_connect("/live") as socket:
        socket.send_json({"type": "auth", "token": token["token"]})
        assert _ready(socket)["expires_at"] is not None
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                socket.receive_json()
        assert closed.value.code == 4401
    monkeypatch.setattr(live_routes, "_AUTH_SECONDS", 0.2)
    for frame in ({"type": "auth", "token": "not-a-token"}, {"type": "subscribe"}, None):
        with live_client.websocket_connect("/live") as socket:
            if frame is not None:
                socket.send_json(frame)
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()
            assert closed.value.code == 4401


def test_refusals_and_caps(
    admin_client: TestClient, live_client: TestClient, monkeypatch: Any
) -> None:
    monkeypatch.setattr(live_hub, "MAX_SUBSCRIPTIONS", 2)
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        for sub_id, path, code in (
            ("key", "/auth/encryption-key", "not_live"),
            ("export", "/audit/export", "not_live"),
            ("nowhere", "/nowhere", "not_found"),
            ("relative", "accounts", "bad_request"),
            ("query", "/accounts?x=1", "bad_request"),
            ("network", "/config/network", "not_live"),
            # Matched raw but routed decoded: no encoded separators or dot segments.
            ("encoded", "/accounts%2F..%2Fusers", "bad_request"),
            ("backslash", "/accounts/%5Cx/balance", "bad_request"),
            ("dots", "/accounts/../users", "bad_request"),
            ("encoded-dots", "/accounts/%2e%2e/balance", "bad_request"),
        ):
            socket.send_json({"type": "subscribe", "id": sub_id, "path": path})
            frame = socket.receive_json()
            assert (frame["type"], frame["id"], frame["code"]) == ("error", sub_id, code)
        _subscribe(socket, "a", "/accounts")
        _subscribe(socket, "b", "/categories")
        socket.send_json({"type": "subscribe", "id": "c", "path": "/budgets"})
        assert socket.receive_json()["code"] == "too_many"
        socket.send_json({"type": "unsubscribe", "id": "a"})
        _subscribe(socket, "c", "/budgets")
        socket.send_text("x" * (live_routes.MAX_MESSAGE_BYTES + 1))
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                socket.receive_json()
        assert closed.value.code == 1009


def test_a_slow_client_is_told_to_refetch(monkeypatch: Any) -> None:
    monkeypatch.setattr(live_hub, "MAX_PENDING_BYTES", 100)

    async def drain() -> list[str]:
        connection = live_hub.Connection({}, uuid4(), live_hub.Credential("x", cookie=True))
        connection.push("a", "a" * 60)
        connection.push("a", "A" * 60)  # the newer frame replaces the older
        connection.push("b", "b" * 60)  # over the budget: refetch instead
        connection.push("c", "c" * 30)
        frames = [await connection.next_frame() for _ in range(2)]
        connection.end(1000)
        return [frame or "" for frame in frames]

    refetch, kept = asyncio.run(drain())
    assert json.loads(refetch) == {"type": "refetch", "ids": ["a", "b"]}
    assert kept == "c" * 30


def test_pushes_neither_extend_the_session_nor_record_unsent_reads(
    admin_client: TestClient, live_client: TestClient, db_session: Session
) -> None:
    _seed(admin_client)
    writer = _token(admin_client, "Example Writer", ["read", "write"])

    def session_seen() -> datetime | None:
        db_session.rollback()
        return db_session.scalar(select(ApiToken.last_used_at).where(ApiToken.kind == "session"))

    def socket_reads() -> int:
        db_session.rollback()
        return (
            db_session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.channel == "websocket", AuditLog.action == "GET /accounts")
            )
            or 0
        )

    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        _settle(live_client.app.state.live_hub, db_session)  # type: ignore[attr-defined]
        _subscribe(socket, "a", "/accounts")
        time.sleep(0.3)
        seen, reads = session_seen(), socket_reads()
        assert reads == 1  # the snapshot
        # A ledger change /accounts does not show: re-run, unchanged, unsent.
        audit.record(
            db_session,
            actor_token_id=None,
            action="transaction.update",
            entity_type="transaction",
            entity_id=uuid4(),
        )
        db_session.commit()
        time.sleep(0.5)
        assert socket_reads() == reads
        created = live_client.post(
            "/accounts",
            headers=_bearer(writer),
            json={"name": "Sample Savings", "type": "savings", "path": "assets.savings"},
        )
        assert created.status_code == 201, created.text
        _frame(socket, "a", "update")
        time.sleep(0.2)
        assert socket_reads() == reads + 1
        assert session_seen() == seen


def test_the_revocation_hook_closes_a_credential_ended_another_way(
    admin_client: TestClient, live_client: TestClient, db_session: Session
) -> None:
    """#1330's grants end without ``revoke_token``: its writer calls the hook."""
    token = _token(admin_client, "Example Client")
    with live_client.websocket_connect("/live") as socket:
        socket.send_json({"type": "auth", "token": token["token"]})
        _ready(socket)
        db_session.execute(
            update(ApiToken)
            .where(ApiToken.id == UUID(token["id"]))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        live_hub.notify_revoked(db_session)
        db_session.commit()
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                socket.receive_json()
        assert closed.value.code == 4401


@pytest.mark.parametrize(
    "notice",
    [
        {"type": "access_revoked", "grant_ids": [], "token_ids": []},
        # Over pg_notify's byte limit the ids are gone: still rechecked.
        {"type": "changed", "bulk": True},
    ],
)
def test_grant_revocation_notices_close_browser_and_native_sockets(
    admin_client: TestClient,
    live_client: TestClient,
    db_session: Session,
    notice: dict[str, Any],
) -> None:
    """#1330 publishes ``access_revoked`` when a grant ends; every socket's
    token is rechecked from the database, never trusted from the notice."""
    token = _token(admin_client, "Example Client")
    with (
        live_client.websocket_connect("/live") as native,
        live_client.websocket_connect("/live", headers=_browser(admin_client)) as browser,
    ):
        native.send_json({"type": "auth", "token": token["token"]})
        _ready(native)
        _ready(browser)
        db_session.execute(
            update(ApiToken)
            .where(ApiToken.id.in_([UUID(token["id"])]) | (ApiToken.kind == "session"))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        publish(db_session, notice)
        db_session.commit()
        for socket in (native, browser):
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    socket.receive_json()
            assert closed.value.code == 4401


def test_a_refreshed_token_row_needs_the_new_token_on_the_socket(
    admin_client: TestClient,
    live_client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1330 replaces a device's token hash in place on refresh: a socket is
    bound to the token it sent, so the old one (perhaps leaked) stops working
    while the device that sends the new one keeps its subscriptions."""
    from purser.admin import security

    monkeypatch.setattr(live_routes, "_AUTH_INTERVAL_SECONDS", 0.0)
    hub: live_hub.Hub = live_client.app.state.live_hub  # type: ignore[attr-defined]
    token = _token(admin_client, "Example Device")
    refreshed = "synthetic-refreshed-access-token"
    with (
        live_client.websocket_connect("/live") as device,
        live_client.websocket_connect("/live") as leaked,
    ):
        # Both auth frames first: each socket has _AUTH_SECONDS from its
        # upgrade to send one, and a slow runner can spend that on the other's
        # handshake.
        for socket in (device, leaked):
            socket.send_json({"type": "auth", "token": token["token"]})
        for socket in (device, leaked):
            _ready(socket)
            _subscribe(socket, "a", "/accounts")
        db_session.execute(
            update(ApiToken)
            .where(ApiToken.id == UUID(token["id"]))
            .values(token_hash=security.hash_token(refreshed))
        )
        audit.record(
            db_session,
            actor_token_id=UUID(token["id"]),
            action="token.refresh",
            entity_type="api_token",
            entity_id=UUID(token["id"]),
        )
        db_session.commit()
        for socket in (device, leaked):
            frame = socket.receive_json()
            while frame["type"] != "auth_required":
                frame = socket.receive_json()
        device.send_json({"type": "auth", "token": refreshed})
        while device.receive_json()["type"] != "ready":
            pass
        # The device had the whole grace to answer in, however slow the runner.
        # Only now does the other socket's grace end; the next burst rechecks it.
        (waiting,) = [c for c in hub.connections if c.reauth_by is not None]
        waiting.reauth_by = datetime.now(UTC)
        publish(db_session, {"type": "tokens"})
        db_session.commit()
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                leaked.receive_json()
        assert closed.value.code == 4401
        # The device kept its subscription under the new token.
        assert _frame(device, "a", "unchanged", "snapshot")["id"] == "a"
        writer = _token(admin_client, "Example Writer", ["read", "write"])
        created = live_client.post(
            "/accounts",
            headers=_bearer(writer),
            json={"name": "Sample Savings", "type": "savings", "path": "assets.savings"},
        )
        assert created.status_code == 201, created.text
        _frame(device, "a", "update")


def test_repeating_a_subscription_does_not_pile_up_reads(
    admin_client: TestClient, live_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    monkeypatch.setattr(live_hub, "MAX_ANSWERS_PER_CONNECTION", 1)
    started, release = threading.Event(), threading.Event()
    original = live_hub.run_get
    reads: list[str] = []

    async def held(app: Any, base: Any, path: str, *args: Any, **kwargs: Any) -> Any:
        if not kwargs["push"]:
            reads.append(path)
            started.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        return await original(app, base, path, *args, **kwargs)

    monkeypatch.setattr(live_hub, "run_get", held)
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        # Keep the first read in the only slot, however fast a GET finishes.
        socket.send_json({"type": "subscribe", "id": "a", "path": "/accounts"})
        try:
            assert started.wait(10)
            for _ in range(30):
                socket.send_json({"type": "subscribe", "id": "a", "path": "/accounts"})
            for index in range(30):
                socket.send_json({"type": "subscribe", "id": f"b{index}", "path": "/budgets"})
                socket.send_json({"type": "unsubscribe", "id": f"b{index}"})
            # A refusal needs no read slot and acknowledges all preceding frames.
            socket.send_json({"type": "subscribe", "id": "barrier", "path": "/nowhere"})
            assert _frame(socket, "barrier", "error")["code"] == "not_found"
            assert reads == ["/accounts"]
        finally:
            release.set()
        _frame(socket, "a", "snapshot")
        # A final answer drains the queue. Only the last replacement survived.
        _subscribe(socket, "last", "/categories")
        assert reads == ["/accounts", "/accounts", "/categories"]


def test_socket_and_auth_frame_limits(
    admin_client: TestClient, live_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live_hub, "MAX_SOCKETS_PER_PRINCIPAL", 1)
    monkeypatch.setattr(live_hub, "MAX_AWAITING_AUTH_PER_ADDRESS", 1)
    token = _token(admin_client, "Example Client")
    with live_client.websocket_connect("/live") as first:
        first.send_json({"type": "auth", "token": token["token"]})
        _ready(first)
        # The first in-session refresh is accepted at once; a second right
        # after it is answered with an error, not a closed socket.
        first.send_json({"type": "auth", "token": token["token"]})
        assert first.receive_json()["type"] == "ready"
        first.send_json({"type": "auth", "token": token["token"]})
        assert first.receive_json()["code"] == "auth_too_soon"
        # One unauthenticated socket per address at a time.
        with live_client.websocket_connect("/live") as waiting:
            with (
                pytest.raises(WebSocketDisconnect) as refused,
                live_client.websocket_connect("/live") as crowded,
            ):
                crowded.receive_json()
            assert refused.value.code == 1013
            waiting.send_json({"type": "auth", "token": token["token"]})
            _ready(waiting)
            # A token's newest socket closes its oldest (a tab left asleep).
            with pytest.raises(WebSocketDisconnect) as replaced:
                while True:
                    first.receive_json()
            assert replaced.value.code == 4429


def test_answers_waiting_for_the_process_stop_with_their_socket(
    admin_client: TestClient, live_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connect, subscribe, disconnect, again and again, while the process's
    first-answer slot is busy: nothing queued outlives its socket."""
    import threading

    import anyio

    hub: live_hub.Hub = live_client.app.state.live_hub  # type: ignore[attr-defined]
    # One first-answer slot for the whole process (the app is already running).
    hub._answers = anyio.CapacityLimiter(1)
    release = threading.Event()
    original = live_hub.run_get

    ran: list[str] = []

    async def held(app: Any, base: Any, path: str, *args: Any, **kwargs: Any) -> Any:
        ran.append(path)
        if path == "/accounts":
            while not release.is_set():
                await asyncio.sleep(0.02)
        return await original(app, base, path, *args, **kwargs)

    monkeypatch.setattr(live_hub, "run_get", held)
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as busy:
        _ready(busy)
        busy.send_json({"type": "subscribe", "id": "a", "path": "/accounts"})
        deadline = time.monotonic() + 10
        while ran != ["/accounts"] and time.monotonic() < deadline:
            time.sleep(0.02)
        before = hub.runs
        paths = ["/categories", "/budgets", "/schedules", "/rules", "/clock", "/merges"]
        for _ in range(5):
            with live_client.websocket_connect("/live", headers=_browser(admin_client)) as brief:
                _ready(brief)
                for index, path in enumerate(paths):
                    brief.send_json({"type": "subscribe", "id": f"s{index}", "path": path})
                time.sleep(0.05)
        time.sleep(0.3)
        release.set()
        _frame(busy, "a", "snapshot", "update")
        time.sleep(0.5)
        assert (hub.runs - before, ran) == (0, ["/accounts"])
        assert not [task for task in hub._tasks if not task.done()]


def test_a_re_run_reading_when_the_process_stops_closes_its_session(
    admin_client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process stops while a burst's re-run is inside its route, in a
    worker thread: the route finishes, then its session closes. Cancelling
    the re-run's task outright let its session close while the route was
    still reading; the route's next query opened a transaction nothing
    closed, which held its connection and locks (CI on #1437, #1419)."""
    import threading

    from sqlalchemy import text

    from purser.agent_ui import live_presence

    inside, release = threading.Event(), threading.Event()
    holding = [False]
    original = live_presence.active_agent

    def held(session: Session) -> Any:
        # The last read of /agent-requests/summary, as in the CI failure.
        if holding[0] and threading.current_thread() is not threading.main_thread():
            holding[0] = False
            inside.set()
            release.wait(10)
        return original(session)

    monkeypatch.setattr(live_presence, "active_agent", held)
    live_client = TestClient(create_app())
    with live_client:
        with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
            _ready(socket)
            _subscribe(socket, "a", "/agent-requests/summary")
            holding[0] = True
            publish(db_session, {"type": "changed", "topics": ["agent_requests"], "bulk": True})
            db_session.commit()
            assert inside.wait(10)
        # The process stops with the re-run still in its route.
        threading.Timer(0.5, release.set).start()
    release.wait(10)

    def open_transactions() -> list[str]:
        return list(
            db_session.scalars(
                text(
                    "SELECT query FROM pg_stat_activity WHERE datname = current_database()"
                    " AND pid <> pg_backend_pid() AND state = 'idle in transaction'"
                )
            )
        )

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        time.sleep(0.2)
        db_session.rollback()
    assert open_transactions() == []


def test_a_slow_first_answer_never_replaces_a_newer_update(
    admin_client: TestClient, live_client: TestClient, db_session: Session
) -> None:
    _seed(admin_client)
    writer = _token(admin_client, "Example Writer", ["read", "write"])
    hub: live_hub.Hub = live_client.app.state.live_hub  # type: ignore[attr-defined]
    release = threading.Event()
    original = hub.run

    async def slow_first_answer(
        key: live_hub.Key, connection: Any, *, push: bool, **kw: Any
    ) -> Any:
        result = await original(key, connection, push=push, **kw)
        if not push and not release.is_set():
            # Read before the write, answer after the burst's update.
            while not release.is_set():
                await asyncio.sleep(0.02)
        return result

    hub.run = slow_first_answer  # type: ignore[method-assign]
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        _settle(hub, db_session)
        socket.send_json({"type": "subscribe", "id": "a", "path": "/accounts"})
        time.sleep(0.3)
        created = live_client.post(
            "/accounts",
            headers=_bearer(writer),
            json={"name": "Sample Savings", "type": "savings", "path": "assets.savings"},
        )
        assert created.status_code == 201, created.text
        update = _frame(socket, "a", "update", "snapshot")
        assert update["type"] == "update"
        assert created.json()["id"] in {row["id"] for row in update["body"]}
        release.set()
        time.sleep(0.5)
        socket.send_json(
            {"type": "subscribe", "id": "a", "path": "/accounts", "etag": update["etag"]}
        )
        later = _frame(socket, "a", "unchanged", "snapshot", "update")
        assert later == {"type": "unchanged", "id": "a", "etag": update["etag"]}


def test_a_re_run_never_repeats_the_first_answer_it_raced(
    admin_client: TestClient, live_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-run that finds a subscription not answered yet, then waits on its
    own call row while the first answer goes out with the same body, sends
    nothing: the client already has that body (#1435). Seen as a second,
    unchanged frame when call rows took longer to write."""
    monkeypatch.setattr(live_hub, "CLOCK_SECONDS", 0.05)
    original = live_hub.Result.record
    calls: list[str] = []

    async def record(self: live_hub.Result) -> None:
        if not calls:
            # The first answer's call row waits until a clock re-run has
            # found the subscription unanswered and is writing its own.
            calls.append("first")
            while len(calls) < 2:
                await asyncio.sleep(0.01)
        elif len(calls) == 1:
            calls.append("re-run")
            await asyncio.sleep(0.3)  # the first answer goes out meanwhile
        await original(self)

    monkeypatch.setattr(live_hub.Result, "record", record)
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        socket.send_json({"type": "subscribe", "id": "c", "path": "/clock"})
        first = _frame(socket, "c", "snapshot", "update")
        time.sleep(0.6)
        socket.send_json({"type": "subscribe", "id": "probe", "path": "/clock"})
        after = []
        while True:
            frame = socket.receive_json()
            if frame.get("id") == "probe" and frame["type"] in ("snapshot", "update"):
                break
            after.append(frame)
    assert calls == ["first", "re-run"]
    assert [f for f in after if f.get("id") == "c"] == [], (first["type"], after)


def test_an_answer_too_large_for_the_socket_is_read_over_http(
    admin_client: TestClient, live_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(admin_client)
    monkeypatch.setattr(live_hub, "MAX_PENDING_BYTES", 64)
    with live_client.websocket_connect("/live", headers=_browser(admin_client)) as socket:
        _ready(socket)
        socket.send_json({"type": "subscribe", "id": "a", "path": "/accounts"})
        frame = socket.receive_json()
        while frame.get("id") != "a":
            frame = socket.receive_json()
        assert (frame["type"], frame["code"]) == ("error", "too_large")


def test_a_refused_first_answer_is_sent_and_asks_for_the_token(
    admin_client: TestClient, live_client: TestClient, db_session: Session
) -> None:
    from purser.admin import security

    token = _token(admin_client, "Example Device")
    with live_client.websocket_connect("/live") as socket:
        socket.send_json({"type": "auth", "token": token["token"]})
        _ready(socket)
        # The row's hash is replaced with no notice yet: the read is refused.
        db_session.execute(
            update(ApiToken)
            .where(ApiToken.id == UUID(token["id"]))
            .values(token_hash=security.hash_token("synthetic-replacement-token"))
        )
        db_session.commit()
        socket.send_json({"type": "subscribe", "id": "a", "path": "/accounts"})
        frames = [socket.receive_json(), socket.receive_json()]
        assert {"type": "auth_required"} in frames
        (refused,) = [frame for frame in frames if frame.get("id") == "a"]
        assert (refused["type"], refused["status"]) == ("snapshot", 401)


def test_a_server_re_run_is_not_agent_contact(
    admin_client: TestClient, live_client: TestClient, db_session: Session
) -> None:
    from purser.agent_ui import settings as agent_settings
    from purser.models import AppSetting

    agent = _token(admin_client, "Example Agent")
    with live_client.websocket_connect("/live") as socket:
        socket.send_json({"type": "auth", "token": agent["token"]})
        _ready(socket)
        _subscribe(socket, "q", "/agent-requests")
        aged = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        checkpoint = db_session.get(AppSetting, agent_settings.LAST_HEARD)
        assert checkpoint is not None
        checkpoint.value = {**checkpoint.value, "at": aged}
        db_session.commit()
        create_request(admin_client)
        _frame(socket, "q", "update")
        db_session.expire_all()
        checkpoint = db_session.get(AppSetting, agent_settings.LAST_HEARD)
        assert checkpoint is not None and checkpoint.value["at"] == aged


def test_unauthenticated_sockets_are_counted_by_address() -> None:
    assert live_hub.client_address("192.0.2.7") == "192.0.2.7"
    assert live_hub.client_address("2001:db8:1:2:3:4:5:6") == "2001:db8:1:2::/64"
    assert live_hub.client_address("2001:db8:1:2:ffff::1") == "2001:db8:1:2::/64"
    assert live_hub.client_address("testclient") == "testclient"
