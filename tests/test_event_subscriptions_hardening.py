"""MCP Events hardening (#740): verification handshakes are limited per token
and run on their own capacity limiter, never the shared worker threads;
delivery and fan-out take a fair share per token and then per subscription,
with a pending cap per token that only delays; a session token past its
idle timeout stops receiving events."""

import json
import threading
import uuid
from collections import Counter
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.shared.exceptions import MCPError
from sqlalchemy import Engine, select, text

import purser.db
from purser import event_subscriptions as service
from purser.admin import security
from purser.admin import service as admin_service
from purser.mcp import events as mcp_events
from purser.mcp._registry import Principal, current_principal
from purser.models import ApiToken
from tests.conftest import ADMIN_CREDENTIALS
from tests.event_receiver import Receiver, new_secret
from tests.test_event_subscriptions import (
    ORIGIN,
    URL,
    _allow,
    _deliver,
    _error,
    _poll,
    _spend,
    _subscribe,
    _token,
    world,  # noqa: F401 - fixture
)


@pytest.fixture
def receiver(world: TestClient, monkeypatch: pytest.MonkeyPatch) -> Receiver:  # noqa: F811
    receiver = Receiver(new_secret())
    receiver.install(monkeypatch)
    _allow(world, ORIGIN)
    return receiver


def _at(url: str, secret: str) -> dict[str, Any]:
    return {"mode": "webhook", "url": url, "secret": secret}


def _challenges(receiver: Receiver) -> int:
    return len(receiver.bodies("verification"))


# -- 1. handshakes ------------------------------------------------------------


class TestHandshakeLimit:
    def test_a_token_gets_a_few_handshakes_per_window_then_none(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caller = _token(world)
        clock = [1000.0]
        monkeypatch.setattr(service.HANDSHAKES, "clock", lambda: clock[0])
        monkeypatch.setattr(service, "HANDSHAKES_PER_WINDOW", 2)
        receiver.echo = False  # every handshake fails, and still counts
        secret = receiver.secrets[0]
        for n in (1, 2):
            err = _error(
                lambda n=n: _subscribe(caller, secret, delivery=_at(f"{URL}?n={n}", secret))
            )
            assert err.code == service.CALLBACK_ENDPOINT_ERROR
        err = _error(lambda: _subscribe(caller, secret, delivery=_at(f"{URL}?n=3", secret)))
        assert err.code == service.RESOURCE_EXHAUSTED
        assert err.data is not None and err.data["limit"] == "handshakes"
        assert err.data["max"] == 2 and err.data["windowMs"] == 60_000
        assert 0 < err.data["retryAfterMs"] <= 60_000
        assert _challenges(receiver) == 2  # the refused one sent nothing
        # Another token is not affected.
        other = _token(world)
        err = _error(lambda: _subscribe(other, secret, delivery=_at(f"{URL}?n=4", secret)))
        assert err.code == service.CALLBACK_ENDPOINT_ERROR
        # Once the window has passed, the first token may try again.
        clock[0] += service.HANDSHAKE_WINDOW_SECONDS + 1
        receiver.echo = True
        assert _subscribe(caller, secret, delivery=_at(f"{URL}?n=5", secret))["id"]

    def test_a_verified_url_needs_no_handshake_and_costs_none(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caller = _token(world)
        monkeypatch.setattr(service, "HANDSHAKES_PER_WINDOW", 1)
        secret = receiver.secrets[0]
        _subscribe(caller, secret)
        for floor in ("1", "2", "3"):  # same URL: no handshake, so no limit
            _subscribe(caller, secret, arguments={"min_amount": floor})
        assert _challenges(receiver) == 1
        err = _error(lambda: _subscribe(caller, secret, delivery=_at(f"{URL}?new", secret)))
        assert err.code == service.RESOURCE_EXHAUSTED

    def test_one_handshake_in_flight_per_token(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
    ) -> None:
        caller = _token(world)
        other = _token(world)
        secret = receiver.secrets[0]
        with service.HANDSHAKES.admit(caller.token_id):
            err = _error(lambda: _subscribe(caller, secret))
            assert err.code == service.RESOURCE_EXHAUSTED
            assert err.data == {"limit": "handshake_in_flight", "max": 1, "retryAfterMs": 10_000}
            assert _challenges(receiver) == 0
            _subscribe(other, secret)  # another token's handshake proceeds
        assert _challenges(receiver) == 1
        _subscribe(caller, secret)  # the slot is free again
        assert _challenges(receiver) == 2


class _Blocking:
    """A receiver whose verification answers wait until released, counting
    how many wait at once."""

    def __init__(self, secret: str) -> None:
        self.inner = Receiver(secret)
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.waiting = 0
        self.most = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.waiting += 1
            self.most = max(self.most, self.waiting)
        try:
            assert self.release.wait(20), "never released"
            return self.inner.handler(request)
        finally:
            with self.lock:
                self.waiting -= 1

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = httpx.MockTransport(self.handler)
        monkeypatch.setattr(
            service,
            "http_client",
            lambda: httpx.AsyncClient(transport=transport, follow_redirects=False),
        )


def _principal(caller: service.Caller) -> Principal:
    return Principal(
        token_id=caller.token_id, user_id=uuid.uuid4(), name="agent", scopes=caller.scopes
    )


async def _mcp_subscribe(
    caller: service.Caller,
    secret: str,
    url: str = URL,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    current_principal.set(_principal(caller))
    params = mcp_events.EventsParams(
        name="transaction.posted", arguments=arguments or {}, delivery=_at(url, secret)
    )
    ctx: Any = SimpleNamespace(protocol_version="2026-07-28")
    return await mcp_events._subscribe(ctx, params)


class TestHandshakeCapacity:
    def test_slow_handshakes_never_use_up_the_shared_threads(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = new_secret()
        slow = _Blocking(secret)
        slow.install(monkeypatch)
        _allow(world, ORIGIN)
        monkeypatch.setattr(service, "HANDSHAKE_CONCURRENCY", 2)
        callers = [_token(world) for _ in range(4)]
        results: list[dict[str, Any]] = []
        refused: list[MCPError] = []

        async def one(caller: service.Caller, url: str = URL) -> None:
            try:
                results.append(await _mcp_subscribe(caller, secret, url))
            except MCPError as exc:
                refused.append(exc)

        async def main() -> None:
            async with anyio.create_task_group() as tg:
                for caller in callers:
                    tg.start_soon(one, caller)
                with anyio.fail_after(10):
                    while slow.waiting < 2:
                        await anyio.sleep(0.02)
                await anyio.sleep(0.3)  # a third would have arrived by now
                assert slow.waiting == 2  # the handshake limiter's capacity
                # The shared worker threads are all free: a tool or REST
                # route still runs at once.
                shared = anyio.to_thread.current_default_thread_limiter()
                assert shared.borrowed_tokens == 0
                with anyio.fail_after(2):
                    assert await anyio.to_thread.run_sync(lambda: 42) == 42
                # The same token again while its handshake waits: refused, no POST.
                await one(callers[0], f"{URL}?again")
                slow.release.set()

        anyio.run(main)
        assert slow.most == 2
        assert len(results) == 4 and all(r["id"].startswith("sub_") for r in results)
        (busy,) = refused
        assert busy.error.code == service.RESOURCE_EXHAUSTED
        assert busy.error.data == {"limit": "handshake_in_flight", "max": 1, "retryAfterMs": 10_000}
        assert len(slow.inner.bodies("verification")) == 4

    def test_parallel_subscribes_to_one_url_share_one_handshake(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A client subscribing to several things at once on one callback
        URL: one handshake, every subscribe succeeds (review of #741)."""
        secret = new_secret()
        slow = _Blocking(secret)
        slow.install(monkeypatch)
        _allow(world, ORIGIN)
        caller = _token(world)
        results: list[dict[str, Any]] = []

        async def one(floor: str) -> None:
            results.append(await _mcp_subscribe(caller, secret, arguments={"min_amount": floor}))

        async def main() -> None:
            async with anyio.create_task_group() as tg:
                for floor in ("1", "2", "3"):
                    tg.start_soon(one, floor)
                with anyio.fail_after(10):
                    while slow.waiting < 1:
                        await anyio.sleep(0.02)
                await anyio.sleep(0.3)
                assert slow.waiting == 1  # the others wait for it, sending nothing
                slow.release.set()

        anyio.run(main)
        assert len({r["id"] for r in results}) == 3
        assert len(slow.inner.bodies("verification")) == 1

    def test_parallel_subscribes_share_one_handshake_in_the_service_too(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = new_secret()
        slow = _Blocking(secret)
        slow.install(monkeypatch)
        _allow(world, ORIGIN)
        caller = _token(world)
        results: list[dict[str, Any]] = []
        threads = [
            threading.Thread(
                target=lambda f=floor: results.append(
                    _subscribe(caller, secret, arguments={"min_amount": f})
                )
            )
            for floor in ("1", "2", "3")
        ]
        for thread in threads:
            thread.start()
        deadline = threading.Event()
        for _ in range(200):
            if slow.waiting:
                break
            deadline.wait(0.02)
        deadline.wait(0.3)
        assert slow.waiting == 1
        slow.release.set()
        for thread in threads:
            thread.join(20)
        assert len({r["id"] for r in results}) == 3
        assert len(slow.inner.bodies("verification")) == 1


# -- 2. fair delivery ---------------------------------------------------------


def _backlog() -> None:
    """Fan out what is waiting now, without delivering it."""
    with purser.db.get_sessionmaker()() as session:
        service.fan_out(session)
        session.commit()


def _sub_of(body_request: httpx.Request) -> str:
    return body_request.headers["x-mcp-subscription-id"]


def _event_requests(receiver: Receiver) -> list[httpx.Request]:
    return [r for r in receiver.requests if "type" not in json.loads(r.content)]


def _pending(engine: Engine) -> dict[str, int]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT s.handle, count(*) FROM webhook_deliveries d"
                " JOIN event_subscriptions s ON s.id = d.event_subscription_id"
                " WHERE d.status = 'pending' GROUP BY s.handle"
            )
        ).all()
    return {handle: count for handle, count in rows}


class TestFairDelivery:
    def test_a_flooded_token_does_not_hold_up_another(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        monkeypatch.setattr(service, "MCP_BATCH", 4)
        flood, quiet = _token(world), _token(world)
        secret = receiver.secrets[0]
        loud = _subscribe(flood, secret)["id"]
        for i in range(12):
            _spend(world, f"-{i + 1}.00")
        _backlog()  # twelve older deliveries for the flooding token
        calm = _subscribe(quiet, secret, arguments={"min_amount": "500"})["id"]
        _spend(world, "-600.00")
        _deliver(world)  # one pass
        got = Counter(_sub_of(r) for r in _event_requests(receiver))
        assert got[calm] == 1  # delivered in the first pass, not after the backlog
        assert got[loud] == 3

    def test_one_subscription_does_not_hold_up_its_siblings(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        monkeypatch.setattr(service, "MCP_BATCH", 3)
        caller = _token(world)
        secret = receiver.secrets[0]
        busy = _subscribe(caller, secret)["id"]
        for i in range(10):
            _spend(world, f"-{i + 1}.00")
        _backlog()
        later = _subscribe(caller, secret, arguments={"min_amount": "500"})["id"]
        _spend(world, "-700.00")
        _deliver(world)
        got = Counter(_sub_of(r) for r in _event_requests(receiver))
        assert got[later] == 1 and got[busy] == 2

    def test_fan_out_shares_a_token_across_its_subscriptions(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        monkeypatch.setattr(service, "FANOUT_PER_TOKEN", 4)
        caller = _token(world)
        secret = receiver.secrets[0]
        first = _subscribe(caller, secret)["id"]
        second = _subscribe(caller, secret, arguments={"account": "assets"})["id"]
        for i in range(6):
            _spend(world, f"-{i + 1}.00")
        _backlog()
        assert _pending(migrated_engine) == {first: 2, second: 2}

    def test_pending_is_capped_per_token_and_only_delays(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        monkeypatch.setattr(service, "MAX_PENDING_PER_TOKEN", 3)
        monkeypatch.setattr(service, "MCP_BATCH", 1)
        caller = _token(world)
        secret = receiver.secrets[0]
        handles = [
            _subscribe(caller, secret)["id"],
            _subscribe(caller, secret, arguments={"account": "assets"})["id"],
        ]
        ids = [_spend(world, f"-{i + 1}.00") for i in range(5)]
        assert _deliver(world)["deliveries_created"] == 3  # of the 10 due
        for _ in range(20):
            assert sum(_pending(migrated_engine).values()) <= 3
            if len(_event_requests(receiver)) == 10:
                break
            _deliver(world)
        # Every event reached both subscriptions exactly once: delayed, never lost.
        seen = Counter(
            (_sub_of(r), json.loads(r.content)["data"]["transaction_id"])
            for r in _event_requests(receiver)
        )
        assert seen == Counter((h, tx) for h in handles for tx in ids)

    def test_a_replay_arrives_in_event_order(
        self,
        world: TestClient,  # noqa: F811
        receiver: Receiver,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Deliveries made in one fan-out share their timestamps; the event's
        own position decides their order."""
        monkeypatch.setattr(service, "MCP_BATCH", 1)
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        ids = [_spend(world, f"-{i + 1}.00") for i in range(6)]
        _subscribe(caller, receiver.secrets[0], cursor=start)
        for _ in ids:
            _deliver(world)
        got = [json.loads(r.content)["data"]["transaction_id"] for r in _event_requests(receiver)]
        assert got == ids

    def test_an_origin_nothing_answers_costs_one_attempt_per_pass(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        _allow(world, ORIGIN)
        receiver = Receiver(new_secret())
        secret = receiver.secrets[0]
        asleep: set[str] = set()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("x-mcp-subscription-id") in asleep:
                raise httpx.ConnectError("refused")
            return receiver.handler(request)

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            service,
            "http_client",
            lambda: httpx.AsyncClient(transport=transport, follow_redirects=False),
        )
        sleeper, awake = _token(world), _token(world)
        dark = _subscribe(sleeper, secret)["id"]
        dark_too = _subscribe(sleeper, secret, arguments={"account": "assets"})["id"]
        lit = _subscribe(awake, secret)["id"]
        asleep.update({dark, dark_too})
        for i in range(3):
            _spend(world, f"-{i + 1}.00")
        stats = _deliver(world)
        assert stats["retried"] == 1  # one attempt for the asleep origin, not six
        got = Counter(_sub_of(r) for r in _event_requests(receiver))
        assert got == {lit: 3}
        with migrated_engine.connect() as conn:
            attempts = sorted(
                conn.execute(
                    text(
                        "SELECT d.attempts FROM webhook_deliveries d"
                        " JOIN event_subscriptions s ON s.id = d.event_subscription_id"
                        " WHERE s.token_id = :t"
                    ),
                    {"t": sleeper.token_id},
                ).scalars()
            )
        assert attempts == [0, 0, 0, 0, 0, 1]  # the rest wait, untouched


# -- 5. session idle timeout --------------------------------------------------


def _session_caller() -> service.Caller:
    with purser.db.get_sessionmaker()() as session:
        found = admin_service.login_with_password(session, **ADMIN_CREDENTIALS)
        assert found is not None
        token = session.execute(
            select(ApiToken).where(ApiToken.token_hash == security.hash_token(found[1]))
        ).scalar_one()
        session.commit()
        return service.Caller(token_id=token.id, scopes=tuple(token.scopes))


def test_a_session_past_its_idle_timeout_receives_nothing_more(
    world: TestClient,  # noqa: F811
    receiver: Receiver,
    migrated_engine: Engine,
) -> None:
    caller = _session_caller()
    _subscribe(caller, receiver.secrets[0])
    first = _spend(world, "-5.00")
    _deliver(world)
    assert [b["data"]["transaction_id"] for b in receiver.bodies()] == [first]
    idle = admin_service.session_idle()
    with migrated_engine.begin() as conn:
        conn.execute(
            text("UPDATE api_tokens SET last_used_at = now() - :idle WHERE id = :id"),
            {"idle": idle + (idle / 10), "id": caller.token_id},
        )
    _spend(world, "-6.00")
    _deliver(world)
    assert [b["data"]["transaction_id"] for b in receiver.bodies()] == [first]
    (notice,) = receiver.bodies("terminated")
    assert notice["error"]["code"] == service.FORBIDDEN
    with migrated_engine.connect() as conn:
        status, reason = conn.execute(
            text("SELECT status, end_reason FROM event_subscriptions")
        ).one()
    assert (status, reason) == ("ended", "revoked")


def test_the_handshake_window_slides() -> None:
    """The guard's window is a sliding one: the oldest start leaving the
    window frees exactly one handshake."""
    clock = [0.0]
    guard = service.HandshakeGuard(clock=lambda: clock[0])
    token = uuid.uuid4()
    for _ in range(service.HANDSHAKES_PER_WINDOW):
        with guard.admit(token):
            clock[0] += 1
    with pytest.raises(service.EventsError), guard.admit(token):
        pass
    clock[0] = service.HANDSHAKE_WINDOW_SECONDS + 0.5  # the first start has left
    with guard.admit(token):
        pass
    with pytest.raises(service.EventsError), guard.admit(token):
        pass


def test_nothing_changes_without_an_allowed_origin(
    world: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no callback origin allowed (the default), subscribe is refused
    before any handshake is admitted or sent, and the delivery pass has
    nothing to do."""
    receiver = Receiver(new_secret())
    receiver.install(monkeypatch)
    monkeypatch.setattr(service, "HANDSHAKES_PER_WINDOW", 1)
    caller = _token(world)
    for _ in range(3):
        assert _error(lambda: _subscribe(caller, receiver.secrets[0])).code == service.FORBIDDEN
    _spend(world, "-1.00")
    stats = _deliver(world)
    assert receiver.requests == []
    assert (stats["deliveries_created"], stats["delivered"], stats["retried"]) == (0, 0, 0)
