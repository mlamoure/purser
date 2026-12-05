"""Many signed-in requests at once never exhaust the database pool (#941).

A request used to need two connections at once: its own session stayed open
until the response had been sent, and the audit middleware writes the call's
row while sending it, in a session of its own. With the engine's default pool
(5 + 10 overflow) fifteen requests each held one connection and waited for a
second, and every request, sign-ins included, failed after 30 seconds.

These tests serve the app with uvicorn on a real socket, the way ``purser
serve`` does, so the requests run on the server's real worker threads against
the real engine and pool.
"""

import socket
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated

import httpx
import pytest
import uvicorn
from fastapi import APIRouter, FastAPI, params
from fastapi.dependencies.models import Dependant
from fastapi.dependencies.utils import get_dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from starlette.routing import BaseRoute

from tests.conftest import ADMIN_CREDENTIALS, ADMIN_SETUP, reset_db

# More than the server's worker threads (anyio's 40), so some requests wait
# for a thread and every thread is busy at once.
PARALLEL = 60


@pytest.fixture
def served(migrated_engine: Engine) -> Iterator[str]:
    """The app on a free loopback port, served in a thread; its base URL."""
    reset_db(migrated_engine)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    config = uvicorn.Config(
        "purser.api.app:create_app",
        factory=True,
        host="127.0.0.1",
        port=port,
        log_level="error",
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("server failed to start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=30)


def _burst(base: str, cookies: httpx.Cookies, path: str) -> tuple[list[int], float, int]:
    """``PARALLEL`` signed-in GETs of ``path`` and one sign-in, all at once:
    the GETs' statuses, the slowest GET's seconds and the sign-in's status."""
    barrier = threading.Barrier(PARALLEL + 1)

    def one(_: int) -> tuple[int, float]:
        with httpx.Client(base_url=base, cookies=cookies, timeout=60) as c:
            barrier.wait()
            started = time.monotonic()
            status = c.get(path).status_code
            return status, time.monotonic() - started

    def sign_in() -> int:
        with httpx.Client(base_url=base, timeout=60) as c:
            barrier.wait()
            return c.post("/auth/login", json=ADMIN_CREDENTIALS).status_code

    with ThreadPoolExecutor(PARALLEL + 1) as pool:
        login = pool.submit(sign_in)
        results = list(pool.map(one, range(PARALLEL)))
        login_status = login.result()
    return [s for s, _ in results], max(t for _, t in results), login_status


def test_many_signed_in_requests_at_once_all_answer(served: str) -> None:
    with httpx.Client(base_url=served, timeout=60) as c:
        assert c.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
        cookies = c.cookies
    statuses, slowest, login_status = _burst(served, cookies, "/accounts")
    assert statuses == [200] * PARALLEL, sorted(statuses)
    # A pool wait is what made them slow: each request is milliseconds.
    assert slowest < 15, slowest
    # A sign-in sent with the burst is answered too.
    assert login_status == 200


def _get_session_scopes(app: FastAPI) -> list[tuple[str, str | None]]:
    """Every ``get_session`` dependency the app resolves, however it is
    written (``DbSession``, ``Depends(db.get_session)``, nested in another
    dependency or on an included router): its route and its scope."""
    from purser.db import get_session

    found: list[tuple[str, str | None]] = []

    def walk(dependant: Dependant, where: str) -> None:
        if dependant.call is get_session:
            found.append((where, dependant.scope))
        for sub in dependant.dependencies:
            walk(sub, where)

    def walk_depends(depends: list[params.Depends], where: str) -> None:
        for d in depends:
            if d.dependency is get_session:
                found.append((where, d.scope))
            if d.dependency is not None:
                walk(get_dependant(path="", call=d.dependency), where)

    def routes(items: list[BaseRoute], where: str) -> None:
        for route in items:
            if isinstance(route, APIRoute):
                walk(route.dependant, f"{where}{route.path}")
            # FastAPI includes a router lazily: its routes stay on the router.
            original = getattr(route, "original_router", None)
            if original is not None:
                walk_depends(route.include_context.dependencies, where)  # type: ignore[attr-defined]
                walk_depends(original.dependencies, where)
                routes(original.routes, where + route.include_context.prefix)  # type: ignore[attr-defined]

    walk_depends(app.router.dependencies, "app")
    routes(app.router.routes, "")
    return found


def test_every_route_closes_its_session_before_the_response(client: TestClient) -> None:
    """Every route's session is scope "function". One of the default scope
    would hold its connection while the audit row is written, and FastAPI
    caches a dependency per scope, so it would also be a second session in a
    request that has the other."""
    found = _get_session_scopes(client.app)  # type: ignore[arg-type]
    assert len({route for route, _ in found}) > 100, found  # the walk reached the routes
    assert [(route, scope) for route, scope in found if scope != "function"] == []


def test_the_scope_guard_sees_any_spelling() -> None:
    """The guard above catches a route that writes the dependency itself."""
    from fastapi import Depends
    from sqlalchemy.orm import Session

    from purser import db

    router = APIRouter(prefix="/probe")

    @router.get("/plain")
    def plain(session: Annotated[Session, Depends(db.get_session)]) -> None: ...

    app = FastAPI()
    app.include_router(router)
    assert _get_session_scopes(app) == [("/probe/plain", None)]


def test_a_full_pool_answers_503_promptly(admin_client: TestClient) -> None:
    from purser.db import MAX_OVERFLOW, POOL_SIZE, POOL_TIMEOUT, get_engine

    # The app's engine now: a test that restarts the engine replaces it.
    engine = get_engine()
    pool = engine.pool
    held = []
    try:
        while pool.checkedout() < POOL_SIZE + MAX_OVERFLOW:  # type: ignore[attr-defined]
            held.append(engine.connect())
        started = time.monotonic()
        resp = admin_client.get("/accounts")
        took = time.monotonic() - started
    finally:
        for conn in held:
            conn.close()
    assert resp.status_code == 503, resp.text
    assert "busy" in resp.json()["detail"]
    assert resp.headers["Retry-After"] == str(POOL_TIMEOUT)
    assert took < POOL_TIMEOUT + 5, took
    # The pool is free again: the same request answers.
    assert admin_client.get("/accounts").status_code == 200


def test_audit_write_does_not_wait_twice_on_a_full_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pool timeout has already waited POOL_TIMEOUT: the call row is not
    retried (three waits would hold an integration's answer three times as
    long), and a strict caller gets its 503 at once."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from purser import audit, db

    calls = 0

    def full() -> object:
        nonlocal calls
        calls += 1
        raise PoolTimeout("pool full")

    monkeypatch.setattr(db, "get_sessionmaker", lambda: full)
    with pytest.raises(audit.CaptureUnavailable):
        audit.record_call(
            actor_token_id=uuid.uuid4(),
            kind=audit.KIND_READ,
            action="GET /accounts",
            entity_type="account",
            entity_id=None,
            request_id=uuid.uuid4(),
            detail={},
            strict=True,
        )
    assert calls == 1
    audit.record_receipt(uuid.uuid4())
    assert calls == 2


def _add_busy_route(app: FastAPI) -> None:
    """``/pool-probe``: a route that signs its caller in, then finds every
    database connection taken."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from purser.admin.auth import ReadToken

    def probe(token: ReadToken) -> None:
        raise PoolTimeout("pool full")

    app.add_api_route("/pool-probe", probe, methods=["GET", "POST"])
    # Ahead of the web app's catch-all GET, which serves a built frontend.
    app.router.routes.insert(0, app.router.routes.pop())


def test_an_api_token_gets_the_busy_answer_not_capture_unavailable(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An integration's call row is written before its answer is released.
    For the busy 503 that row would wait on the same full pool and then
    replace the answer with "capture unavailable"; the busy answer goes out
    first and the row is recorded as a browser call's is."""
    from purser import audit

    _add_busy_route(admin_client.app)  # type: ignore[arg-type]
    minted = admin_client.post("/tokens", json={"name": "reader", "scopes": ["read"]})
    assert minted.status_code == 201, minted.text
    strict_flags: list[bool] = []

    def full_pool(**kwargs: object) -> None:
        strict_flags.append(bool(kwargs["strict"]))
        if kwargs["strict"]:
            raise audit.CaptureUnavailable("Audit capture unavailable")

    monkeypatch.setattr(audit, "record_call", full_pool)
    resp = admin_client.get(
        "/pool-probe", headers={"Authorization": f"Bearer {minted.json()['token']}"}
    )
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"].endswith("Try again.")
    assert "Retry-After" in resp.headers
    assert strict_flags == [False]


def test_a_busy_write_is_told_to_check_before_retrying(admin_client: TestClient) -> None:
    """A write may have committed before its route needed a connection again."""
    _add_busy_route(admin_client.app)  # type: ignore[arg-type]
    read = admin_client.get("/pool-probe")
    assert read.status_code == 503
    assert read.json()["detail"].endswith("Try again.")
    assert read.headers["Retry-After"]
    write = admin_client.post("/pool-probe")
    assert write.status_code == 503
    assert "may already have completed: check before trying again" in write.json()["detail"]
    assert "Retry-After" not in write.headers
