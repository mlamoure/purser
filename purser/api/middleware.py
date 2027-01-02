"""Read/write call auditing for REST — pure ASGI middleware (issue #122).

Integration responses are buffered up to a bounded capture limit and durably
recorded before release. Browser activity remains best-effort after release.
Requests that never resolve a principal (401s, public probes,
static/SPA, /mcp — which audits per tool call) produce nothing: the auth
dependency stamps ``request.state.audit_actor`` and its absence is the skip
signal. 403s DO land here — denied attempts are exactly what an audit trail
is for.
"""

import contextlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import parse_qsl

import anyio

from purser import audit, privacy

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]

# Never audited, short-circuited before any capture machinery. /mcp is
# audited per tool call by the server's audited_tool wrapper instead.
_SKIP_PREFIXES = (
    "/mcp",
    "/assets",
    "/healthz",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/llms.txt",
    "/favicon",
)

# POST endpoints that are semantically reads (no ledger effect).
_READ_POSTS = frozenset(
    {
        "/import/qif/preview",
        "/import/csv/preview",
        "/import/quicken/preview",
        "/import/quicken/investments/preview",
        "/transactions/present",
        "/transactions/selection/totals",
        "/transactions/selection/tags/state",
        "/schedules/match-preview",
        "/positions/{position_id}/sell-estimate",
    }
)

_BODY_CAP = 256 * 1024  # responses are token-budgeted; anything bigger, skip rows count


# What ``_parse`` returns for a body that is not JSON.
_NOT_JSON = object()


def _parse(body: bytes) -> Any:
    """The body parsed once for the whole call row (#1435): its sharing
    summary, its privacy record and its row count all read this, where each
    parsed the body again before."""
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _NOT_JSON


def _summary_source(body: bytes, parsed: Any) -> Any:
    """What ``sharing.summarize`` and ``sharing.payload`` take for this body:
    the parsed value, which they read exactly as they read the JSON bytes,
    or the bytes themselves when they did not parse or parsed to a string
    (a string passed to them is parsed again, as text)."""
    if parsed is _NOT_JSON or isinstance(parsed, str):
        return body
    return parsed


def _row_count(body: bytes, parsed: Any) -> int | None:
    """Best-effort result-size signal: a top-level array's length, or the
    length of a single array member of a top-level object (list envelopes)."""
    if not body or len(body) > _BODY_CAP or parsed is _NOT_JSON:
        return None
    if isinstance(parsed, list):
        return len(parsed)
    if isinstance(parsed, dict):
        arrays = [v for v in parsed.values() if isinstance(v, list)]
        if len(arrays) == 1:
            return len(arrays[0])
    return None


def _privacy_record(
    state: MutableMapping[str, Any], summary: dict[str, Any], body: Any, outcome: str
) -> dict[str, Any]:
    """The call row's privacy record (#613), the same shape MCP writes: what
    the request asked to withhold, what the response withheld, and which
    identifiable fields it returned."""
    from purser import privacy, sharing

    disclosure = state.get("disclosure")
    requested = set(disclosure.requested) if disclosure is not None else set()
    observed: set[str] = set()
    if outcome in ("shared", "empty"):
        observed = set(summary.get("sensitive_fields", []))
        if disclosure is not None and body:
            observed |= privacy.present_declared_fields(sharing.payload(body)[0], disclosure.emits)
    return privacy.audit_record(
        requested=requested,
        withheld=set(summary.get("withheld", [])) | set(state.get("disclosure_withheld", [])),
        observed=observed,
    )


class AuditMiddleware:
    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from purser import sharing

        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if any(path == p or path.startswith(p + "/") for p in _SKIP_PREFIXES):
            await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4()
        # A /live subscription's read (#1331): its call row waits until the
        # hub actually sends the body, so a re-run whose answer did not change
        # discloses nothing and records nothing.
        live = scope.get("purser.live") is not None
        reset = audit.current_request_id.set(request_id)
        # What the route's own rendered text returned or left out (#981);
        # the route runs in a worker thread with a copy of this context, so it
        # fills this same object.
        notes = privacy.CallNotes()
        notes_reset = privacy.current_notes.set(notes)
        started = time.monotonic()
        response_start: MutableMapping[str, Any] | None = None
        chunks: list[bytes] = []
        captured = 0
        complete = False

        async def capture(
            status_code: int, *, strict: bool, oversized: bool = False
        ) -> uuid.UUID | None:
            state = scope.get("state", {})
            actor = state.get("audit_actor")
            if actor is None:
                return None
            ms = int((time.monotonic() - started) * 1000)
            body = b"".join(chunks)
            # Parsing and walking the body is CPU work that grows with the
            # response: it runs in the worker thread that writes the row,
            # never on the event loop, where it held up every other request
            # of the process while it ran (#1435).
            return await anyio.to_thread.run_sync(
                lambda: record(state, actor, body, ms, status_code, strict, oversized)
            )

        def record(
            state: MutableMapping[str, Any],
            actor: Any,
            body: bytes,
            ms: int,
            status_code: int,
            strict: bool,
            oversized: bool,
        ) -> uuid.UUID | None:
            route = scope.get("route")
            template = getattr(route, "path_format", None) or path
            method = scope["method"]
            kind = (
                audit.KIND_READ
                if method in ("GET", "HEAD") or template in _READ_POSTS
                else audit.KIND_WRITE
            )
            path_params = scope.get("path_params") or {}
            ids = [v for v in path_params.values() if _as_uuid(v) is not None]
            raw_query = state.get("audit_query_string") or scope.get("query_string", b"")
            query = dict(parse_qsl(raw_query.decode("latin-1")))
            parsed = _parse(body)
            source = _summary_source(body, parsed)
            summary = sharing.summarize(source, requested={**query, **path_params})
            if status_code < 400:
                sharing.note_observed(summary, notes.observed)
            if oversized:
                summary = {
                    "version": 1,
                    "partial": True,
                    "data_types": [],
                    "fields": [],
                    "withheld": [],
                    "record_count": None,
                    "empty": False,
                }
            outcome = (
                "denied"
                if status_code in (401, 403)
                else "failed"
                if status_code >= 400 or (oversized and strict)
                else "empty"
                if summary.get("empty")
                else "shared"
            )
            detail: dict[str, Any] = {
                "method": method,
                "path": template,
                "status": status_code,
                "ms": ms,
                "identity": state.get("audit_identity"),
                "sharing": summary,
                "privacy": _privacy_record(state, summary, source, outcome),
            }
            if query:
                detail["query"] = audit.clip_values(query)
            # What a route adds about the call itself (the host an AI check
            # reached, #667); it never replaces the keys above.
            extra = state.get("audit_detail")
            if isinstance(extra, dict):
                detail.update({k: v for k, v in extra.items() if k not in detail})
            if oversized:
                detail["error"] = (
                    "Response exceeded capture limit; integration response withheld."
                    if strict
                    else "Response exceeded capture limit; field inventory unavailable."
                )
            rows = _row_count(body, parsed) if kind == audit.KIND_READ else None
            if rows is not None:
                detail["rows"] = rows
            return audit.record_call(
                actor_token_id=actor,
                kind=kind,
                action=f"{method} {template}",
                entity_type=audit.entity_for_path(template),
                entity_id=_as_uuid(ids[0]) if len(ids) == 1 else None,
                request_id=request_id,
                detail=detail,
                channel="websocket" if live else "rest",
                outcome=outcome,
                strict=strict,
            )

        async def send_wrapper(message: MutableMapping[str, Any]) -> None:
            nonlocal response_start, captured, complete
            who = scope.get("state", {}).get("audit_identity") or {}
            api_call = who.get("kind") == "api"
            strict = api_call and not live
            if message["type"] == "http.response.start":
                response_start = message
                if not strict:
                    await send(message)
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            body = message.get("body", b"")
            captured += len(body)
            if captured <= sharing.MAX_BODY:
                chunks.append(body)
            else:
                chunks.clear()
            if not strict:
                await send(message)
            if message.get("more_body", False):
                return
            complete = True
            code = response_start["status"] if response_start else 500
            if live:
                oversized = captured > sharing.MAX_BODY

                async def deferred() -> None:
                    # An agent token's row is durable before the body leaves
                    # (strict), as on REST; the hub sends only after this.
                    event = await capture(code, strict=api_call, oversized=oversized)
                    if api_call and oversized:
                        # REST answers 413 here; the socket withholds it too.
                        await anyio.to_thread.run_sync(audit.record_receipt, event, "interrupted")
                        raise audit.CaptureUnavailable(
                            "Response exceeds audit capture limit; narrow the request."
                        )
                    await anyio.to_thread.run_sync(audit.record_receipt, event)

                scope["purser.live_audit"] = deferred
                return
            if strict and code == 503 and scope.get("state", {}).get("audit_pool_busy"):
                # Every database connection was taken (#941): the answer is the
                # prompt 503 "busy", and a strict call row would wait on the same
                # full pool, then replace it with "capture unavailable". Answer
                # first; record the row as a browser call's is, if the pool frees.
                strict = False
                if response_start is not None:
                    await send(response_start)
                await send({"type": "http.response.body", "body": b"".join(chunks)})
            if not strict:
                with contextlib.suppress(Exception):
                    event = await capture(code, strict=False, oversized=captured > sharing.MAX_BODY)
                    await anyio.to_thread.run_sync(audit.record_receipt, event)
                return
            try:
                event = await capture(code, strict=True, oversized=captured > sharing.MAX_BODY)
            except audit.CaptureUnavailable as exc:
                error_body = json.dumps({"detail": str(exc)}).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 503,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send({"type": "http.response.body", "body": error_body})
                return
            if captured > sharing.MAX_BODY:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 413,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": (
                            b'{"detail":"Response exceeds audit capture limit; narrow the request. '
                            b'A requested write may already have completed."}'
                        ),
                    }
                )
                await anyio.to_thread.run_sync(audit.record_receipt, event, "interrupted")
                return
            try:
                if response_start is not None:
                    await send(response_start)
                await send({"type": "http.response.body", "body": b"".join(chunks)})
            except BaseException:
                await anyio.to_thread.run_sync(audit.record_receipt, event, "interrupted")
                raise
            else:
                await anyio.to_thread.run_sync(audit.record_receipt, event)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if not complete and scope.get("state", {}).get("audit_actor"):
                with contextlib.suppress(Exception):
                    event = await capture(500, strict=False)
                    await anyio.to_thread.run_sync(audit.record_receipt, event, "interrupted")
            privacy.current_notes.reset(notes_reset)
            audit.current_request_id.reset(reset)


def _as_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


class BodyLimitMiddleware:
    """Refuse a request body larger than ``limit`` bytes with 413 (#429).

    FastAPI reads a route's whole body before it resolves the route's
    dependencies, authentication included, so without a limit an
    unauthenticated client could make the process buffer any amount of
    memory before its 401. A declared Content-Length over the limit is
    refused before anything is read; a chunked body is counted as it
    arrives and refused once it passes the limit. ``limit`` 0 turns it off.

    ``upload_limits`` (path -> bytes) gives a file-upload route its own, larger
    limit, for ``multipart/form-data`` bodies only (issue #810): such a route
    declares no body, so FastAPI reads nothing before it has authenticated the
    caller, and the route then spools the upload to disk instead of holding it
    in memory. Any other content type on the same path keeps ``limit``, since
    a JSON body is buffered before routing."""

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        limit: int,
        upload_limits: dict[str, int] | None = None,
    ) -> None:
        self.app = app
        self.limit = limit
        self.upload_limits = upload_limits or {}

    def _limit_for(self, scope: Scope) -> int:
        upload = self.upload_limits.get(scope.get("path", ""))
        if upload is None or scope.get("method") != "POST":
            return self.limit
        for name, value in scope.get("headers", []):
            if name == b"content-type":
                if value.split(b";")[0].strip().lower() == b"multipart/form-data":
                    return upload
                break
        return self.limit

    async def _refuse(self, send: Send, limit: int) -> None:
        body = json.dumps(
            {"detail": f"request body too large: the limit is {limit} bytes"}
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit_for(scope)
        if limit <= 0:
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = 0
                if declared > limit:
                    await self._refuse(send, limit)
                    return
        received = 0
        started = False
        refused = False

        async def counted() -> MutableMapping[str, Any]:
            nonlocal received, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit and not started:
                    # Answer now and tell the app the client went away: the
                    # body parser would turn an exception into a 400.
                    refused = True
                    await self._refuse(send, limit)
                    return {"type": "http.disconnect"}
            return message

        async def tracked(message: MutableMapping[str, Any]) -> None:
            nonlocal started
            if refused:
                return  # the 413 is the answer
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted, tracked)
        except Exception:
            if not refused:
                raise


# The scope key ForwardedHeaders records the connecting peer's trust under.
PEER_TRUSTED = "purser.peer_trusted"


class ForwardedHeaders:
    """Apply a proxy's ``X-Forwarded-For`` / ``X-Forwarded-Proto`` only from
    the proxies ``FORWARDED_ALLOW_IPS`` lists (#784, decision 163).

    The work is uvicorn's own ``ProxyHeadersMiddleware`` with the operator's
    list, run here instead of by uvicorn (``purser serve`` passes
    ``proxy_headers=False``), for two reasons: with the list unset nothing
    is applied from any address, where uvicorn's default trusts 127.0.0.1
    and ::1; and the connecting peer is known before it is replaced, so
    whether it was on the list is recorded in the scope (``PEER_TRUSTED``)
    for Settings -> General, which cannot tell it from the client address
    alone. The first request whose forwarded headers were not applied is
    logged once per instance, naming the variable and never an address or a
    header value: without a proxy, the header is a client's own."""

    def __init__(
        self, app: Callable[[Scope, Receive, Send], Awaitable[None]], trusted: str | None
    ) -> None:
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        self.app = app
        # uvicorn types its middleware with its own ASGI event types; it is
        # called with the same three arguments as every middleware here.
        self.proxy: Any = (
            ProxyHeadersMiddleware(app, trusted_hosts=trusted)  # type: ignore[arg-type]
            if trusted is not None
            else None
        )
        self.configured = trusted is not None
        self.noticed = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        peer = client[0] if client else None
        trusted = self.proxy is not None and peer in self.proxy.trusted_hosts
        scope[PEER_TRUSTED] = trusted
        if not trusted and not self.noticed:
            self._notice(scope)
        if trusted and self.proxy is not None:
            await self.proxy(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    def _notice(self, scope: Scope) -> None:
        from purser import network
        from purser.logging import get_logger

        names = {name for name, _ in scope.get("headers", [])}
        if not names & {b"x-forwarded-for", b"x-forwarded-proto"}:
            return
        self.noticed = True
        get_logger(__name__).warning(
            "forwarded headers ignored",
            reason=(
                f"the request did not come from an address in {network.TRUST_SETTING}"
                if self.configured
                else f"{network.TRUST_SETTING} is not set, so no proxy is trusted"
            ),
            consequence=(
                "behind a reverse proxy every visitor appears as the proxy: sign-in "
                "throttling counts them together and the audit log records the proxy's address"
            ),
            fix=(
                f"set {network.TRUST_SETTING} to the address the proxy connects from "
                "(Settings -> General shows it) and restart Purser"
            ),
        )
