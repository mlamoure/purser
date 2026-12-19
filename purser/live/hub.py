"""One serve process's ``/live`` subscriptions and their re-runs (issue #1331).

A subscription is a GET: its snapshot and every update are produced by
dispatching that GET through the whole application (middleware, route
handler, serializer, scope checks, audit) with the subscriber's own
credential, so a body on the socket is byte-identical to the REST answer for
the same principal by construction.

Writes reach every serve process as decision 284's encrypted NOTIFY, which
now carries the commit's topics. The hub collects a burst for
``COALESCE_SECONDS``, re-runs each distinct (path, query, principal) whose
route declared one of those topics once, compares ETags, and queues an
``update`` only for subscribers whose copy differs. Re-runs the server starts
(pushes) do not extend a browser session's idle window, and their call rows
are written only when a changed body is actually sent.
"""

import asyncio
import hashlib
import ipaddress
import json
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode
from uuid import UUID

import anyio
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.types import Message, Scope

from purser import appsettings, audit
from purser.admin import security, service
from purser.admin.auth import SESSION_COOKIE
from purser.agent_ui import live_changes
from purser.agent_ui.live_listener import Listener, ListenerUnavailable, Notice, publish
from purser.db import get_sessionmaker, id_in
from purser.live.topics import ALL_TOPICS, CLOCK, OPENAPI_KEY, SETTINGS, notice_topics
from purser.logging import get_logger
from purser.models import ApiToken

log = get_logger(__name__)

COALESCE_SECONDS = 0.3
CLOCK_SECONDS = 30.0
# Re-runs in flight at once per process: well under the database pool, as the
# SPA's own request limit is (#941).
MAX_RUNS = 4
# First answers have their own limit, so a page load never queues behind the
# re-runs a sync's burst starts; each connection has at most this many in flight.
MAX_ANSWERS = 4
MAX_ANSWERS_PER_CONNECTION = 8
# One token's sockets together: fairness between tokens for the process's
# first-answer slots.
MAX_ANSWERS_PER_PRINCIPAL = 8
MAX_SUBSCRIPTIONS = 200
# Sockets one token may hold open at once (a newer one closes the oldest),
# and sockets one client address may hold while waiting for their first
# `auth` frame.
MAX_SOCKETS_PER_PRINCIPAL = 20
MAX_AWAITING_AUTH_PER_ADDRESS = 10
MAX_AWAITING_AUTH = 500
# Queued frames a connection may hold before its oldest bodies are dropped
# and it is told to refetch them.
MAX_PENDING_BYTES = 8 * 1024 * 1024
MAX_PATH = 2048
# A token row whose hash was replaced (a native client's refresh, #1330)
# leaves its sockets this long to send an `auth` frame with the new token.
REAUTH_SECONDS = 30.0
MAX_QUERY_PAIRS = 100

# Scope keys only the hub sets (a client cannot send them).
LIVE_SCOPE = "purser.live"  # "subscribe" or "push"
LIVE_AUDIT = "purser.live_audit"  # the call row, deferred until a body is sent


class NotSubscribable(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Credential:
    """How the subscriber authenticated: its session cookie or its bearer."""

    raw: str
    cookie: bool


@dataclass(frozen=True)
class Key:
    path: str
    query: str
    principal: UUID


@dataclass
class Result:
    status: int
    content_type: str
    body: bytes
    etag: str
    audit: Callable[[], Awaitable[Any]] | None = None
    audited: bool = False

    def body_json(self) -> str:
        if not self.body:
            return "null"
        if self.content_type.split(";", 1)[0].strip().lower() == "application/json":
            # The response's own bytes, unchanged: a frame embeds them as is.
            return self.body.decode("utf-8")
        return json.dumps(self.body.decode("utf-8", "replace"))

    async def record(self) -> None:
        """Write the call row once, before the body first leaves Purser."""
        if self.audit is not None and not self.audited:
            self.audited = True
            await self.audit()


def etag(status: int, content_type: str, body: bytes) -> str:
    digest = hashlib.sha256(f"{status}\0{content_type}\0".encode() + body)
    return digest.hexdigest()[:32]


def body_frame(kind: str, sub_id: str, result: Result) -> str:
    return (
        f'{{"type":"{kind}","id":{json.dumps(sub_id)},"etag":"{result.etag}",'
        f'"status":{result.status},"body":{result.body_json()}}}'
    )


def control(message: Mapping[str, Any]) -> str:
    return json.dumps(message, separators=(",", ":"))


def error_frame(sub_id: str, code: str, detail: str) -> str:
    return control({"type": "error", "id": sub_id, "code": code, "detail": detail})


def canonical_query(query: object) -> str:
    """``query`` as one canonical query string: keys sorted, list values in
    the order given, so equal subscriptions share one re-run."""
    if query is None:
        return ""
    if not isinstance(query, dict):
        raise NotSubscribable("bad_request", "query must be an object of parameters")
    pairs: list[tuple[str, str]] = []
    for name in sorted(query):
        value = query[name]
        values = value if isinstance(value, list) else [value]
        for item in values:
            if item is None:
                continue
            if isinstance(item, bool):
                pairs.append((name, "true" if item else "false"))
            elif isinstance(item, str | int | float):
                pairs.append((name, str(item)))
            else:
                raise NotSubscribable("bad_request", f"query parameter {name!r} is not a value")
    if len(pairs) > MAX_QUERY_PAIRS:
        raise NotSubscribable("bad_request", "too many query parameters")
    return urlencode(pairs)


_SAFE_PATH = re.compile(r"/[!$&'()*+,;=:@%A-Za-z0-9._~/-]*")
_ENCODED_SEPARATOR = re.compile(r"%(2f|5c|00)", re.IGNORECASE)


class Matcher:
    """GET templates from the app's OpenAPI document and their topics."""

    def __init__(self, schema: Mapping[str, Any]) -> None:
        # (pattern, literal characters, topics or None when not live)
        self.routes: list[tuple[re.Pattern[str], int, frozenset[str] | None]] = []
        for template, operations in schema.get("paths", {}).items():
            operation = operations.get("get")
            if operation is None:
                continue
            declared = operation.get(OPENAPI_KEY) or {}
            topics = (
                frozenset(declared["topics"]) if isinstance(declared.get("topics"), list) else None
            )
            parts = [part for part in re.split(r"(\{[^}]+\})", template) if part]
            pattern = "".join(
                "[^/]+" if part.startswith("{") else re.escape(part) for part in parts
            )
            literal = sum(len(part) for part in parts if not part.startswith("{"))
            self.routes.append((re.compile(pattern), literal, topics))

    def topics(self, path: str) -> frozenset[str]:
        if (
            not isinstance(path, str)
            or len(path) > MAX_PATH
            or not _SAFE_PATH.fullmatch(path)
            or "//" in path
            or _ENCODED_SEPARATOR.search(path)
            or any(segment in (".", "..") for segment in unquote(path).split("/"))
        ):
            # The router sees the decoded path: an encoded separator or a dot
            # segment would match one template here and route to another.
            raise NotSubscribable("bad_request", "path must be an API path such as /accounts")
        found = [
            (literal, topics) for pattern, literal, topics in self.routes if pattern.fullmatch(path)
        ]
        if not found:
            raise NotSubscribable("not_found", "no GET operation in openapi.json has this path")
        # /budgets/suggest is that route, not /budgets/{budget_id}: the most
        # specific template wins, as the router registers static paths first.
        best = max(literal for literal, _ in found)
        chosen = [topics for literal, topics in found if literal == best]
        if any(topics is None for topics in chosen):
            raise NotSubscribable(
                "not_live", "this GET is a download, a secret, a redirect or depends on the request"
            )
        return frozenset().union(*(topics for topics in chosen if topics is not None))


_LOG_EVERY_SECONDS = 300.0
_LOGGED_FAILURES: dict[str, float] = {}


def client_address(host: str) -> str:
    """The address unauthenticated sockets are counted by: an IPv6 client
    by its /64 (one network hands out many), an IPv4 client by itself."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def _log_now(what: str) -> bool:
    """Whether to log a repeating failure now: once every few minutes."""
    now = time.monotonic()
    if now - _LOGGED_FAILURES.get(what, -_LOG_EVERY_SECONDS) < _LOG_EVERY_SECONDS:
        return False
    _LOGGED_FAILURES[what] = now
    return True


async def run_get(
    app: FastAPI,
    base: Scope,
    path: str,
    query: str,
    credential: Credential,
    *,
    push: bool,
) -> Result:
    """Answer one GET through the whole application, as REST would."""
    root = base.get("root_path", "")
    full = f"{root}{path}"
    headers = [
        (name, value) for name, value in base.get("headers", []) if name in (b"host", b"user-agent")
    ]
    if credential.cookie:
        headers.append((b"cookie", f"{SESSION_COOKIE}={credential.raw}".encode()))
    else:
        headers.append((b"authorization", f"Bearer {credential.raw}".encode()))
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": base.get("asgi", {"version": "3.0"}),
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https" if base.get("scheme") == "wss" else "http",
        "path": unquote(full),
        "raw_path": full.encode(),
        "root_path": root,
        "query_string": query.encode(),
        "headers": headers,
        "client": base.get("client"),
        "server": base.get("server"),
        "state": dict(base.get("state") or {}),
        LIVE_SCOPE: "push" if push else "subscribe",
    }
    finished = asyncio.Event()
    asked = False
    status = 500
    content_type = ""
    chunks: list[bytes] = []

    async def receive() -> Message:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        nonlocal status, content_type
        if message["type"] == "http.response.start":
            status = message["status"]
            for name, value in message.get("headers", []):
                if name.lower() == b"content-type":
                    content_type = value.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    try:
        await app(scope, receive, send)
    except Exception:
        # ServerErrorMiddleware has answered 500 and re-raised for the server
        # log; the subscriber gets that 500 as REST would. A failing route
        # re-run every burst is logged once every few minutes, not each time.
        if _log_now(f"read {path}"):
            log.exception("live read failed", path=path)
    finally:
        finished.set()
    body = b"".join(chunks)
    return Result(
        status=status,
        content_type=content_type,
        body=body,
        etag=etag(status, content_type, body),
        audit=scope.get(LIVE_AUDIT),
    )


@dataclass
class Subscription:
    id: str
    key: Key
    topics: frozenset[str]
    etag: str | None = None
    # The stamp of the run whose answer was last queued: an answer from a run
    # that started earlier never replaces it (a slow first answer racing a
    # burst's update).
    applied: int = 0
    task: "asyncio.Task[None] | None" = None
    running: bool = False


@dataclass
class PrincipalState:
    expires: datetime | None
    token_hash: str = ""
    # (notice sequence, frame): a socket gets the notices that arrived after it opened.
    frames: list[tuple[int, str]] = field(default_factory=list)


class Connection:
    """One socket's subscriptions and the frames waiting to go out."""

    def __init__(self, base: Scope, principal: UUID, credential: Credential) -> None:
        self.base = base
        self.principal = principal
        self.credential = credential
        # Bound to the token it authenticated with, not just the row: a row
        # whose hash is replaced in place (#1330's refresh) must be re-sent.
        self.token_hash = security.hash_token(credential.raw)
        self.reauth_by: datetime | None = None
        self.expires: datetime | None = None
        self.subscriptions: dict[str, Subscription] = {}
        self.closing: tuple[int, str] | None = None
        self.since = 0  # the last notice sequence before this socket opened
        # Pushes this socket missed while its token was being replaced.
        self.missed = False
        self.last_auth = float("-inf")  # loop time of the last in-session `auth` frame
        self.opened = time.monotonic()
        self.answers = anyio.CapacityLimiter(MAX_ANSWERS_PER_CONNECTION)
        self._control: deque[str] = deque()
        self._frames: dict[str, str] = {}
        self._stale: set[str] = set()
        self._bytes = 0
        self._wake = asyncio.Event()

    def apply(self, state: PrincipalState) -> None:
        """Take the token row's current state. A replaced hash gives the
        socket ``REAUTH_SECONDS`` to send the new token, then it closes."""
        if state.token_hash == self.token_hash:
            self.reauth_by = None
            self.expires = state.expires
            return
        if self.credential.cookie:
            # A cookie socket cannot send a new token: it closes now and the
            # browser opens it again with its current cookie.
            self.end(4401)
            return
        now = datetime.now(UTC)
        self.missed = True
        if self.reauth_by is None:
            self.reauth_by = now + timedelta(seconds=REAUTH_SECONDS)
            self.push_control(control({"type": "auth_required"}))
        if self.reauth_by <= now:
            self.end(4401)
            return
        self.expires = min(self.reauth_by, state.expires) if state.expires else self.reauth_by

    def stale_credential(self) -> None:
        """A read refused this socket's token (401): its row may have a new
        hash. Recheck through ``apply`` at the next burst or deadline."""
        self.missed = True
        if self.reauth_by is None:
            self.reauth_by = datetime.now(UTC) + timedelta(seconds=REAUTH_SECONDS)
            self.push_control(control({"type": "auth_required"}))
        self.expires = min(self.expires, self.reauth_by) if self.expires else self.reauth_by

    def end(self, code: int, reason: str = "") -> None:
        if self.closing is None:
            self.closing = (code, reason)
        self._wake.set()

    def push_control(self, frame: str) -> None:
        self._control.append(frame)
        self._wake.set()

    def push(self, sub_id: str, frame: str) -> None:
        """Queue one subscription's latest frame; a newer one replaces it."""
        self._bytes -= len(self._frames.pop(sub_id, ""))
        self._stale.discard(sub_id)
        if len(frame) > MAX_PENDING_BYTES:
            # Refetching would only meet the same body again: read it over HTTP.
            frame = error_frame(sub_id, "too_large", "the answer is too large for the socket")
            self._frames[sub_id] = frame
            self._bytes += len(frame)
        elif self._bytes + len(frame) > MAX_PENDING_BYTES:
            # A client this far behind is told to refetch rather than holding
            # every body it has not read.
            self._stale |= set(self._frames) | {sub_id}
            self._frames.clear()
            self._bytes = 0
        else:
            self._frames[sub_id] = frame
            self._bytes += len(frame)
        self._wake.set()

    def refetch(self, sub_id: str) -> None:
        self._bytes -= len(self._frames.pop(sub_id, ""))
        self._stale.add(sub_id)
        self._wake.set()

    def drop(self, sub_id: str) -> None:
        self._bytes -= len(self._frames.pop(sub_id, ""))
        self._stale.discard(sub_id)

    async def next_frame(self) -> str | None:
        """The next frame to send, or None when the socket must close."""
        while True:
            if self.closing is not None:
                return None
            if self._control:
                return self._control.popleft()
            if self._stale:
                ids = sorted(self._stale)
                self._stale.clear()
                return control({"type": "refetch", "ids": ids})
            if self._frames:
                sub_id = next(iter(self._frames))
                frame = self._frames.pop(sub_id)
                self._bytes -= len(frame)
                return frame
            self._wake.clear()
            await self._wake.wait()


def principal_state(session: Session, token: ApiToken | None) -> PrincipalState | None:
    now = datetime.now(UTC)
    if token is None or not security.can_read(token.scopes):
        return None
    if not service.token_is_live(token, now):
        return None
    expires = token.expires_at
    if token.kind == "session":
        idle = (token.last_used_at or token.created_at) + service.session_idle()
        expires = min(idle, expires) if expires else idle
    return PrincipalState(expires, token.token_hash)


def _principal_states(
    principals: set[UUID], notices: list[tuple[int, Notice]]
) -> dict[UUID, PrincipalState]:
    states: dict[UUID, PrincipalState] = {}
    with get_sessionmaker()() as session:
        tokens = session.scalars(select(ApiToken).where(id_in(ApiToken.id, list(principals)))).all()
        for token in tokens:
            state = principal_state(session, token)
            if state is None:
                continue
            for sequence, notice in notices:
                state.frames.extend(
                    (sequence, control(message))
                    for message in live_changes.browser_messages(session, token, notice)
                )
            states[token.id] = state
    return states


def check_principal(principal: UUID) -> PrincipalState | None:
    with get_sessionmaker()() as session:
        return principal_state(session, session.get(ApiToken, principal))


@dataclass
class _KeyEntry:
    topics: frozenset[str]
    members: set[tuple[Connection, str]] = field(default_factory=set)


class Hub:
    def __init__(self, app: FastAPI, listener: Listener) -> None:
        self.app = app
        self.listener = listener
        self.connections: set[Connection] = set()
        self._keys: dict[Key, _KeyEntry] = {}
        self._matcher: Matcher | None = None
        self._runs = anyio.CapacityLimiter(MAX_RUNS)
        self._answers = anyio.CapacityLimiter(MAX_ANSWERS)
        self._stamp = 0
        self.awaiting_auth: dict[str, int] = {}
        self._principal_answers: dict[UUID, anyio.CapacityLimiter] = {}
        self._topics: set[str] = set()
        self._notices: list[tuple[int, Notice]] = []
        self._sequence = 0
        self._flusher: asyncio.Task[None] | None = None
        # Every first answer and burst flusher in flight, with the cancel
        # scope that stops it (``_start``).
        self._tasks: dict[asyncio.Task[None], anyio.CancelScope] = {}
        self.runs = 0  # re-runs this process has made (tests count them)

    # --- lifecycle -------------------------------------------------------

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        # Bound to the running loop: an app can be started again in another.
        self._runs = anyio.CapacityLimiter(MAX_RUNS)
        self._answers = anyio.CapacityLimiter(MAX_ANSWERS)
        loop = asyncio.get_running_loop()
        tasks = [asyncio.create_task(self._listen()), asyncio.create_task(self._clock())]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
            # Stop the reads, and wait while each route in flight returns and
            # its session closes: left pending, they would be cancelled
            # outright when the loop closes (see ``_start``).
            while pending := [
                task for task in self._tasks if not task.done() and task.get_loop() is loop
            ]:
                for task in pending:
                    self._stop(task)
                await asyncio.gather(*pending, return_exceptions=True)

    def _start(self, work: Coroutine[Any, Any, None]) -> "asyncio.Task[None]":
        """Run a read the hub may stop. It stops through its cancel scope,
        never ``task.cancel()``: a route reads the database in a worker
        thread no cancellation can stop, and only AnyIO's cancellation waits
        for that thread before FastAPI closes the route's session. An
        outright ``task.cancel()`` closed the session while the route still
        read from it, and the route's next query began a transaction nothing
        closed, holding its connection and locks (#1435, #1419)."""
        scope = anyio.CancelScope()

        async def run() -> None:
            with scope:
                await work

        task = asyncio.create_task(run())
        self._tasks[task] = scope
        task.add_done_callback(lambda done: self._tasks.pop(done, None))
        return task

    def _stop(self, task: "asyncio.Task[None]") -> None:
        scope = self._tasks.get(task)
        if scope is not None:
            scope.cancel()

    async def _listen(self) -> None:
        first = True
        while True:
            try:
                await self.listener.wait_ready()
                with self.listener.subscribe() as queue:
                    if not first:
                        # Notices sent while the listener was away are lost.
                        appsettings.invalidate()
                        self.note(ALL_TOPICS - {CLOCK})
                    first = False
                    while (notice := await queue.get()) is not None:
                        topics = notice_topics(notice)
                        if SETTINGS in topics:
                            # A settings write, here or in another process:
                            # this process's copy of the runtime settings
                            # predates it, and the re-runs below must not
                            # answer from it (#1435, decision 376). Every
                            # setting read through the copy is written by
                            # appsettings.set_values or reset_value, which
                            # audit as `config` (all write topics), and an
                            # unmapped or bulk notice names every topic, so
                            # none is missed; a ledger write keeps the copy.
                            appsettings.invalidate()
                        self.note(topics, notice)
            except ListenerUnavailable:
                pass
            except Exception:
                if _log_now("listener"):
                    log.exception("live listener loop failed; restarting")
                first = False
            await asyncio.sleep(0.25)

    async def _clock(self) -> None:
        from purser import clock

        day: date | None = None
        while True:
            await asyncio.sleep(CLOCK_SECONDS)
            try:
                today = await run_in_threadpool(clock.ledger_today)
            except SQLAlchemyError:
                continue
            if day is not None and today != day:
                # A new ledger day moves every "as of today" answer.
                self.note(ALL_TOPICS)
            else:
                self.note(frozenset({CLOCK}))
            day = today

    # --- notices ---------------------------------------------------------

    def note(self, topics: frozenset[str], notice: Notice | None = None) -> None:
        self._topics |= topics
        if notice is not None and notice.get("type") == "changed":
            self._sequence += 1
            self._notices.append((self._sequence, notice))
        if self._flusher is None or self._flusher.done():
            self._flusher = self._start(self._flush_soon())

    async def _flush_soon(self) -> None:
        while self._topics or self._notices:
            await asyncio.sleep(COALESCE_SECONDS)
            topics, self._topics = frozenset(self._topics), set()
            notices, self._notices = self._notices, []
            try:
                await self._flush(topics, notices)
            except SQLAlchemyError:
                if _log_now("refresh database"):
                    log.warning("live refresh deferred: database unavailable")
                self._topics |= topics
                await asyncio.sleep(5)
            except Exception:
                if _log_now("refresh"):
                    log.exception("live refresh failed; every subscription will be re-run")
                self._topics |= ALL_TOPICS - {CLOCK}
                await asyncio.sleep(5)

    async def _flush(self, topics: frozenset[str], notices: list[tuple[int, Notice]]) -> None:
        connections = [c for c in self.connections if c.closing is None]
        if not connections:
            return
        # Every burst rechecks each principal: a revoked or expired token's
        # sockets close here, within one burst of the write.
        states = await run_in_threadpool(
            _principal_states, {c.principal for c in connections}, notices
        )
        for connection in connections:
            state = states.get(connection.principal)
            if state is None:
                connection.end(4401)
                continue
            connection.apply(state)
            for sequence, frame in state.frames:
                if sequence > connection.since:
                    connection.push_control(frame)
        due = [key for key, entry in self._keys.items() if entry.topics & topics]

        async def refresh(key: Key) -> None:
            try:
                await self._refresh(key)
            except Exception as failed:
                if _log_now(f"re-run {type(failed).__name__}"):
                    log.warning("live re-run failed", error=type(failed).__name__)

        # A task group, not asyncio.gather: stopping the burst reaches each
        # re-run as AnyIO's cancellation, which waits for its route (``_start``).
        async with anyio.create_task_group() as group:
            for key in due:
                group.start_soon(refresh, key)

    async def _refresh(self, key: Key) -> None:
        entry = self._keys.get(key)
        if entry is None:
            return
        members = [(c, sid) for c, sid in entry.members if c.closing is None]
        # Read with a socket whose token is current; a refused one (its row's
        # hash replaced) passes the read to the next.
        result: Result | None = None
        stamp = 0
        for reader in [c for c, _ in members if c.reauth_by is None]:
            stamp = self.stamp()
            result = await self.run(key, reader, push=True)
            if result is None or result.status != 401:
                break
            reader.stale_credential()
            result = None
        if result is None:
            return
        stale = []
        for connection, sub_id in members:
            subscription = connection.subscriptions.get(sub_id)
            if (
                subscription is not None
                and subscription.key == key
                and subscription.etag != result.etag
                and subscription.applied < stamp
                and connection.reauth_by is None
            ):
                stale.append((connection, subscription))
        if not stale:
            return
        try:
            await result.record()
        except audit.CaptureUnavailable:
            # The body may not leave without its call row: those subscribers
            # ask again when they can.
            log.warning("live update held: its call row could not be written")
            for connection, subscription in stale:
                connection.refetch(subscription.id)
            return
        for connection, subscription in stale:
            if (
                connection.subscriptions.get(subscription.id) is subscription
                and subscription.applied < stamp
            ):
                # The first answer may have gone out with this very body
                # while the call row above was written (#1435): the client
                # has it, so this run is applied without a frame.
                send = subscription.etag != result.etag
                subscription.etag = result.etag
                subscription.applied = stamp
                if send:
                    connection.push(subscription.id, body_frame("update", subscription.id, result))

    def stamp(self) -> int:
        self._stamp += 1
        return self._stamp

    # --- runs ------------------------------------------------------------

    def matcher(self) -> Matcher:
        if self._matcher is None:
            self._matcher = Matcher(self.app.openapi())
        return self._matcher

    async def run(
        self,
        key: Key,
        connection: Connection,
        *,
        push: bool,
        admit: Callable[[], bool] | None = None,
    ) -> Result | None:
        """One GET in the process's limit. ``admit`` runs once the slot is
        held, just before the read: False drops the read (it was replaced
        or its socket closed while it waited). Waiting is cancellable."""
        async with self._runs if push else self._answers:
            if admit is not None and not admit():
                return None
            self.runs += 1
            return await run_get(
                self.app, connection.base, key.path, key.query, connection.credential, push=push
            )

    # --- connections -----------------------------------------------------

    def add(self, connection: Connection) -> None:
        connection.since = self._sequence
        self.connections.add(connection)
        self._cap_sockets(connection)

    def _cap_sockets(self, newest: Connection) -> None:
        """A token holds at most ``MAX_SOCKETS_PER_PRINCIPAL`` sockets: a new
        one closes its oldest (tabs left open across a sleep)."""
        held = sorted(
            (c for c in self.connections if c.principal == newest.principal and c.closing is None),
            key=lambda c: c.opened,
        )
        for oldest in held[: max(0, len(held) - MAX_SOCKETS_PER_PRINCIPAL)]:
            if oldest is not newest:
                oldest.end(4429, "Replaced by a newer live socket for this token")

    def answer_limit(self, principal: UUID) -> anyio.CapacityLimiter:
        limiter = self._principal_answers.get(principal)
        if limiter is None:
            limiter = anyio.CapacityLimiter(MAX_ANSWERS_PER_PRINCIPAL)
            self._principal_answers[principal] = limiter
        return limiter

    def remove(self, connection: Connection) -> None:
        self.connections.discard(connection)
        for sub_id in list(connection.subscriptions):
            self._forget(connection, sub_id)
        if not any(c.principal == connection.principal for c in self.connections):
            self._principal_answers.pop(connection.principal, None)

    def _forget(self, connection: Connection, sub_id: str) -> None:
        subscription = connection.subscriptions.pop(sub_id, None)
        connection.drop(sub_id)
        if subscription is None:
            return
        if subscription.task is not None and not subscription.running:
            # A replaced, dropped or closed subscription's answer that is still
            # waiting for its turn stops here. One already reading finishes in
            # its slot (a database read in a worker thread cannot be stopped)
            # and is discarded, so a client cannot pile up reads by repeating.
            self._stop(subscription.task)
        entry = self._keys.get(subscription.key)
        if entry is not None:
            entry.members.discard((connection, sub_id))
            if not entry.members:
                del self._keys[subscription.key]

    def unsubscribe(self, connection: Connection, sub_id: str) -> None:
        self._forget(connection, sub_id)

    def subscribe(
        self,
        connection: Connection,
        sub_id: str,
        path: object,
        query: object,
        known: str | None,
    ) -> None:
        """Register first, then answer: a write committed while the first
        answer is computed is caught by the next burst's re-run."""
        try:
            topics = self.matcher().topics(path)  # type: ignore[arg-type]
            query_string = canonical_query(query)
            if (
                sub_id not in connection.subscriptions
                and len(connection.subscriptions) >= MAX_SUBSCRIPTIONS
            ):
                raise NotSubscribable(
                    "too_many", f"a connection holds at most {MAX_SUBSCRIPTIONS} subscriptions"
                )
        except NotSubscribable as refused:
            self._forget(connection, sub_id)
            connection.push(sub_id, error_frame(sub_id, refused.code, refused.message))
            return
        assert isinstance(path, str)
        self._forget(connection, sub_id)
        key = Key(path, query_string, connection.principal)
        subscription = Subscription(sub_id, key, topics)
        connection.subscriptions[sub_id] = subscription
        self._keys.setdefault(key, _KeyEntry(topics)).members.add((connection, sub_id))
        subscription.task = self._start(self._answer(connection, subscription, known))

    async def _answer(
        self, connection: Connection, subscription: Subscription, known: str | None
    ) -> None:
        sub_id = subscription.id

        def current() -> bool:
            return connection.subscriptions.get(sub_id) is subscription

        stamp = 0

        def admit() -> bool:
            # Only now, holding every slot, does the read become uncancellable.
            nonlocal stamp
            if not current() or connection.closing is not None:
                return False
            subscription.running = True
            stamp = self.stamp()
            return True

        try:
            # Waiting in any of these is cancellable: the connection's own
            # limit, its token's share, then the process's first-answer slots.
            async with connection.answers, self.answer_limit(connection.principal):
                result = await self.run(subscription.key, connection, push=False, admit=admit)
            if result is None or not current() or subscription.applied > stamp:
                # Dropped while waiting, replaced, or a burst's update from a
                # later run already went out.
                return
            if result.status == 401:
                # The read is refused as REST refuses it; the token's row may
                # have a new hash (a refresh), so the socket is asked for it.
                connection.push(sub_id, body_frame("snapshot", sub_id, result))
                connection.stale_credential()
                return
            if known is not None and known == result.etag:
                subscription.applied = stamp
                subscription.etag = result.etag
                connection.push(
                    sub_id, control({"type": "unchanged", "id": sub_id, "etag": result.etag})
                )
                return
            # The call row is written only for a snapshot that will be sent:
            # not for one a later run's update has already superseded.
            if subscription.applied >= stamp:
                return
            await result.record()
            if current() and subscription.applied < stamp:
                subscription.applied = stamp
                subscription.etag = result.etag
                connection.push(sub_id, body_frame("snapshot", sub_id, result))
        except asyncio.CancelledError:
            raise
        except audit.CaptureUnavailable:
            if current():
                connection.push(
                    sub_id,
                    error_frame(sub_id, "unavailable", "the read could not be recorded"),
                )
        except Exception:
            log.exception("live answer failed", path=subscription.key.path)
            if current():
                connection.push(sub_id, error_frame(sub_id, "unavailable", "the read failed"))

    def reauthenticated(self, connection: Connection, principal: UUID, raw: str) -> None:
        """A native client's fresh token: keep its subscriptions. They are
        re-answered only for a new principal or after missed updates."""
        connection.credential = Credential(raw, cookie=False)
        connection.token_hash = security.hash_token(raw)
        connection.reauth_by = None
        if principal == connection.principal and not connection.missed:
            return
        changed = principal != connection.principal
        connection.principal = principal
        connection.missed = False
        if changed:
            self._cap_sockets(connection)
        # A new principal, or updates missed while the old token was refused:
        # re-answer with the ETags held (`unchanged` where nothing moved).
        for subscription in list(connection.subscriptions.values()):
            self.subscribe(
                connection,
                subscription.id,
                subscription.key.path,
                _query_object(subscription.key.query),
                subscription.etag,
            )


def _query_object(query: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for name, value in parse_qsl(query, keep_blank_values=True):
        found.setdefault(name, []).append(value)
    return found


def notify_revoked(session: Session) -> None:
    """Close the live sockets of tokens or grants this transaction revoked.

    Revoking through ``service.revoke_token`` already does this through its
    audit row, and so does any notice, ``access_revoked`` (#1330) included: a
    burst rechecks every socket's token from the database. A writer that ends
    a credential without any notice calls this in the same transaction. Every serve process
    rechecks its sockets' principals when the commit's notice arrives."""
    publish(session, {"type": "tokens"})
