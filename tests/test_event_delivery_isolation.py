"""MCP Events delivery (#721) never holds up or undoes the admin webhooks:
its own pass with its own batch, time budget and fan-out bounds; a lapsed
subscription resumed from its cursor gets its events; every failure in the
MCP code is caught where it happens and recorded on its row; and the real
callback client follows no redirect, stops at its deadline and caps what it
reads (review of PR #730, findings 1 to 4)."""

import json
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from purser import event_subscriptions as service
from tests.event_receiver import Receiver, new_secret
from tests.test_event_subscriptions import (
    ORIGIN,
    URL,
    _allow,
    _deliver,
    _poll,
    _spend,
    _subscribe,
    _token,
    world,  # noqa: F401 - fixture
)
from tests.test_webhooks import Receiver as AdminReceiver
from tests.test_webhooks import _patch_http

ADMIN_URL = "https://admin-hook.example.com/purser"


@pytest.fixture
def admin_hook(world: TestClient, monkeypatch: pytest.MonkeyPatch) -> AdminReceiver:  # noqa: F811
    """An admin webhook on every event, answering 200."""
    receiver = AdminReceiver()
    resp = world.post("/webhooks", json={"url": ADMIN_URL, "event_types": ["*"]})
    assert resp.status_code == 201, resp.text
    _patch_http(monkeypatch, receiver.transport())
    return receiver


@pytest.fixture
def agent(world: TestClient, monkeypatch: pytest.MonkeyPatch) -> tuple[service.Caller, Receiver]:  # noqa: F811
    caller = _token(world)
    receiver = Receiver(new_secret())
    receiver.install(monkeypatch)
    _allow(world, ORIGIN)
    return caller, receiver


def _admin_status(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT status FROM webhook_deliveries WHERE subscription_id IS NOT NULL"
                    " ORDER BY created_at"
                )
            ).scalars()
        )


def _mcp_rows(engine: Engine) -> list[tuple[str, int]]:
    with engine.connect() as conn:
        return [
            (row.status, row.attempts)
            for row in conn.execute(
                text(
                    "SELECT status, attempts FROM webhook_deliveries"
                    " WHERE event_subscription_id IS NOT NULL ORDER BY created_at"
                )
            )
        ]


def _admin_posts(receiver: AdminReceiver) -> int:
    return sum(1 for r in receiver.received if r.url.host == "admin-hook.example.com")


# -- finding 1: its own budget ------------------------------------------------


class TestOwnBudget:
    def test_admin_deliveries_go_out_the_same_cycle_whatever_the_mcp_backlog(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        monkeypatch.setattr(service, "MCP_BATCH", 2)
        _subscribe(caller, receiver.secrets[0])
        for i in range(5):
            _spend(world, f"-{i + 1}.00")
        stats = _deliver(world)
        # Every admin delivery went out; the MCP pass took only its batch.
        assert _admin_status(migrated_engine) == ["delivered"] * 5
        assert len(receiver.bodies()) == 2
        assert stats["delivered"] == 5 + 2
        _deliver(world)
        _deliver(world)
        assert len(receiver.bodies()) == 5
        assert _admin_posts(admin_hook) == 5  # never re-sent

    def test_time_budget_stops_new_attempts(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-1.00")
        monkeypatch.setattr(service, "MCP_BUDGET_SECONDS", -1.0)
        _deliver(world)
        assert receiver.bodies() == []
        assert _admin_status(migrated_engine) == ["delivered"]
        assert _mcp_rows(migrated_engine) == [("pending", 0)]  # waits for the next cycle

    def test_fan_out_is_bounded_per_subscription_and_drains(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        monkeypatch.setattr(service, "FANOUT_PER_SUBSCRIPTION", 2)
        start = _poll(caller, None)["cursor"]
        ids = [_spend(world, f"-{i + 1}.00") for i in range(5)]
        _subscribe(caller, receiver.secrets[0], cursor=start)  # replay all five
        first = _deliver(world)
        assert first["deliveries_created"] == 2
        _deliver(world)
        _deliver(world)
        got = [b["data"]["transaction_id"] for b in receiver.bodies()]
        assert sorted(got) == sorted(ids)  # drained over three cycles, none lost

    def test_fan_out_is_bounded_per_token(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caller, receiver = agent
        monkeypatch.setattr(service, "FANOUT_PER_TOKEN", 3)
        for floor in ("1", "2", "3"):
            _subscribe(caller, receiver.secrets[0], arguments={"min_amount": floor})
        for amount in ("-10.00", "-20.00"):
            _spend(world, amount)
        assert _deliver(world)["deliveries_created"] == 3  # of the 6 due
        assert _deliver(world)["deliveries_created"] == 3

    def test_no_more_queued_while_many_wait(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caller, receiver = agent
        receiver.status = 503
        monkeypatch.setattr(service, "MAX_PENDING_PER_SUBSCRIPTION", 1)
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-1.00")
        assert _deliver(world)["deliveries_created"] == 1  # then retried, still pending
        _spend(world, "-2.00")
        assert _deliver(world)["deliveries_created"] == 0


# -- finding 2: a lapsed lease resumed from its cursor ---------------------------


def test_resubscribe_after_a_lapsed_lease_delivers_the_pending_event(
    world: TestClient,  # noqa: F811
    agent: tuple[service.Caller, Receiver],
    migrated_engine: Engine,
) -> None:
    caller, receiver = agent
    created = _subscribe(caller, receiver.secrets[0])
    cursor = created["cursor"]  # what the client persisted
    receiver.status = 503  # the gateway sleeps
    tx = _spend(world, "-60.00")
    _deliver(world)
    assert receiver.bodies() and _mcp_rows(migrated_engine) == [("pending", 1)]
    with migrated_engine.begin() as conn:
        conn.execute(
            text("UPDATE event_subscriptions SET expires_at = now() - interval '1 second'")
        )
    _deliver(world)  # the sweep ends the lapsed lease; its pending delivery fails
    assert _mcp_rows(migrated_engine) == [("failed", 1)]
    receiver.status = 200  # the gateway wakes and resubscribes with its last cursor
    again = _subscribe(caller, receiver.secrets[0], cursor=cursor)
    assert again["id"] == created["id"] and again["truncated"] is False
    receiver.requests.clear()
    _deliver(world)
    (body,) = receiver.bodies()
    assert body["data"]["transaction_id"] == tx


# -- finding 3: failures stay where they happen -----------------------------------


class TestFailureIsolation:
    def _cycle_twice(self, world: TestClient) -> None:  # noqa: F811
        _deliver(world)
        _deliver(world)

    def _admin_once(self, admin: AdminReceiver, engine: Engine) -> None:
        assert _admin_status(engine) == ["delivered"]
        assert _admin_posts(admin) == 1

    @pytest.mark.parametrize("step", ["sweep", "fan_out", "process_due", "deliver"])
    def test_a_failing_step_never_touches_the_admin_webhooks(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
        step: str,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("injected")

        monkeypatch.setattr(service, step, boom)
        _spend(world, "-5.00")
        self._cycle_twice(world)
        self._admin_once(admin_hook, migrated_engine)

    def test_a_payload_that_cannot_be_built_fails_its_own_delivery(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-5.00")
        _deliver(world)  # queued and sent fine; now break the projection for the next one
        monkeypatch.setattr(service, "occurrence", lambda *a, **k: 1 / 0)
        _spend(world, "-6.00")
        self._cycle_twice(world)
        assert _admin_status(migrated_engine) == ["delivered", "delivered"]
        assert _admin_posts(admin_hook) == 2
        rows = _mcp_rows(migrated_engine)
        assert rows[0] == ("delivered", 1)
        assert rows[1][0] in ("pending", "failed") and rows[1][1] >= 1  # recorded on its row

    def test_an_event_the_filter_cannot_read_is_recorded_and_passed(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        broken = _spend(world, "-5.00")
        real = service.Subscription.matches

        def matches(self: service.Subscription, session: Any, event: Any) -> Any:
            if str(event.entity_id) == broken:
                raise ValueError("unreadable")
            return real(self, session, event)

        monkeypatch.setattr(service.Subscription, "matches", matches)
        fine = _spend(world, "-6.00")
        self._cycle_twice(world)
        self._admin_once_each(admin_hook, migrated_engine, 2)
        assert [b["data"]["transaction_id"] for b in receiver.bodies()] == [fine]
        assert ("failed", 0) in _mcp_rows(migrated_engine)

    def _admin_once_each(self, admin: AdminReceiver, engine: Engine, n: int) -> None:
        assert _admin_status(engine) == ["delivered"] * n
        assert _admin_posts(admin) == n

    def test_a_retired_subscription_ends_with_a_notice(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        with migrated_engine.begin() as conn:
            conn.execute(text("UPDATE event_subscriptions SET event_name = 'gone.type'"))
        _spend(world, "-5.00")
        self._cycle_twice(world)
        self._admin_once(admin_hook, migrated_engine)
        (row,) = world.get("/events/subscriptions", params={"include_ended": True}).json()
        assert row["end_reason"] == "retired"
        (notice,) = receiver.bodies("terminated")
        assert notice["error"]["code"] == service.NOT_FOUND

    def test_changed_arguments_end_it_as_retired(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A later release that drops a filter the stored arguments use."""
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "5"})
        from purser import event_catalog

        posted = event_catalog.BY_NAME["transaction.posted"]
        narrower = event_catalog.EventType(
            **{
                **posted.__dict__,
                "filters": tuple(f for f in posted.filters if f.name != "min_amount"),
            }
        )
        monkeypatch.setitem(event_catalog.BY_NAME, "transaction.posted", narrower)
        _deliver(world)
        (row,) = world.get("/events/subscriptions", params={"include_ended": True}).json()
        assert row["end_reason"] == "retired"
        (notice,) = receiver.bodies("terminated")
        assert notice["error"]["code"] == service.UNSUPPORTED

    def test_an_unreadable_row_is_held_then_faulted_and_the_rest_proceed(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        """A row that cannot be read is held and retried (#735), and ends as
        ``faulted`` only once that has lasted UNREADABLE_GRACE; the healthy
        subscription and the admin webhooks go on throughout."""
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "5"})
        healthy = _subscribe(caller, receiver.secrets[0])
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE event_subscriptions SET arguments_enc = 'garbage'::bytea"
                    " WHERE handle <> :h"
                ),
                {"h": healthy["id"]},
            )
        tx = _spend(world, "-9.00")
        self._cycle_twice(world)
        self._admin_once(admin_hook, migrated_engine)
        rows = {
            r["handle"]: r
            for r in world.get("/events/subscriptions", params={"include_ended": True}).json()
        }
        assert rows[healthy["id"]]["status"] == "active"
        assert [r["status"] for h, r in rows.items() if h != healthy["id"]] == ["active"]
        assert [b["data"]["transaction_id"] for b in receiver.bodies()] == [tx]
        with migrated_engine.begin() as conn:  # still unreadable a day later
            conn.execute(
                text(
                    "UPDATE event_subscriptions SET unreadable_since = unreadable_since"
                    " - :grace - interval '1 minute' WHERE unreadable_since IS NOT NULL"
                ),
                {"grace": service.UNREADABLE_GRACE},
            )
        _deliver(world)
        rows = {
            r["handle"]: r
            for r in world.get("/events/subscriptions", params={"include_ended": True}).json()
        }
        assert rows[healthy["id"]]["status"] == "active"
        assert [r["end_reason"] for h, r in rows.items() if h != healthy["id"]] == ["faulted"]
        self._admin_once(admin_hook, migrated_engine)


# -- finding 4: the real callback client ------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list[str]] = []
    mode = "ok"

    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        _Handler.seen.append(f"GET {self.path}")
        self.send_response(200)
        self.end_headers()

    def do_POST(self) -> None:
        _Handler.seen.append(f"POST {self.path}")
        self.rfile.read(int(self.headers.get("content-length", 0)))
        if _Handler.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif _Handler.mode == "trickle":
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            for _ in range(1000):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.5)
        elif _Handler.mode == "huge":
            body = b"x" * (1024 * 1024)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                return
        else:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")


@pytest.fixture
def local_server() -> Iterator[str]:
    """A plain-HTTP server on loopback: the real client's behaviour, with no
    network beyond this machine."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Handler.seen = []
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


def _post(url: str) -> service.Reply:
    return service.post(
        f"{url}/hook",
        handle="sub_test",
        keys=[b"k" * 32],
        message_id="msg_test",
        payload={"type": "verification", "challenge": "c"},
    )


class TestRealClient:
    def test_settings(self) -> None:
        client = service.http_client()
        assert client.follow_redirects is False
        assert client.timeout == httpx.Timeout(service.HTTP_TIMEOUT_SECONDS)
        assert service.REQUEST_DEADLINE_SECONDS > service.HTTP_TIMEOUT_SECONDS

    def test_a_redirect_is_never_followed(self, local_server: str) -> None:
        _Handler.mode = "redirect"
        with pytest.raises(service.CallbackFailure) as caught:
            _post(local_server)
        assert caught.value.reason == "http_4xx" and caught.value.status == 302
        assert _Handler.seen == ["POST /hook"]

    def test_the_deadline_stops_a_trickling_endpoint(
        self, local_server: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _Handler.mode = "trickle"
        monkeypatch.setattr(service, "REQUEST_DEADLINE_SECONDS", 1.0)
        started = time.monotonic()
        with pytest.raises(service.CallbackFailure) as caught:
            _post(local_server)
        assert caught.value.reason == "timeout"
        assert time.monotonic() - started < 4

    def test_the_answer_read_is_capped(self, local_server: str) -> None:
        _Handler.mode = "huge"
        reply = _post(local_server)
        assert reply.status_code == 200 and len(reply.content) == service.MAX_RESPONSE_BYTES

    def test_an_ordinary_answer(self, local_server: str) -> None:
        _Handler.mode = "ok"
        reply = _post(local_server)
        assert (reply.status_code, json.loads(reply.content)) == (200, {})


def test_remove_rechecks_the_allowlist_before_the_notice(
    world: TestClient,  # noqa: F811
    agent: tuple[service.Caller, Receiver],
) -> None:
    caller, receiver = agent
    _subscribe(caller, receiver.secrets[0])
    receiver.requests.clear()
    (row,) = world.get("/events/subscriptions").json()
    _allow(world)  # the origin left the list; the row is still active
    assert world.delete(f"/events/subscriptions/{row['id']}").status_code == 200
    assert receiver.requests == []
    assert URL.startswith(ORIGIN)
