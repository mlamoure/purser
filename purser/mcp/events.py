"""The MCP Events extension (``io.modelcontextprotocol/events``, SEP-3415;
issue #721, decision 150) as a FastMCP ``ServerExtension``.

Methods: ``events/list``, ``events/poll``, ``events/subscribe`` and
``events/unsubscribe`` (the push stream, ``events/stream``, is not offered).
They are protocol methods, not tools: an agent runtime calls them, the model
sees only the events that arrive. The service behind them is
``purser.event_subscriptions``; the event types are ``purser.event_catalog``.

Advertising. FastMCP puts the extension's settings under
``capabilities.extensions`` in ``server/discover`` (2026-07-28). A client on
the older handshake never sees that key (the SDK's version sieve strips it
from ``initialize``), and the webhook profile that deployed clients
implement reads a top-level ``capabilities.events`` instead. A low-level
middleware therefore adds ``capabilities.events`` (and the identifier under
``experimental``, which survives every sieve) to both answers.

Authorization: every method needs the read scope; a subscription belongs to
the token that created it (see the service).

Handshakes (#740). ``events/subscribe`` runs the service's three steps
itself: the read and write steps on the shared worker threads like any
request, the verification POST between them on a small capacity limiter of
its own (``HANDSHAKE_CONCURRENCY`` threads, all tokens together) and only once
``HANDSHAKES`` gives the token its slot, held until the row is written; a
parallel subscribe by the same token to the same URL waits for it and finds
the URL verified. A slow or hostile receiver therefore holds
at most that many handshake threads, never the pool REST routes and MCP
tools share, and a refused handshake makes no outbound request.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any

import anyio
from anyio.lowlevel import RunVar
from fastmcp.server.extensions import MethodBinding, ServerExtension
from mcp.server.context import CallNext, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp_types import RequestParams
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel
from sqlalchemy.orm import Session

from purser import audit, event_catalog, inert, privacy
from purser import event_subscriptions as service
from purser.mcp._registry import current_principal

IDENTIFIER = service.IDENTIFIER


class EventsParams(RequestParams):
    """The params of every ``events/*`` request. Permissive on purpose: the
    service validates each field and answers InvalidParams with a reason,
    and the two shapes in use (the Final specification and the webhook
    profile) differ in optional fields only."""

    model_config = ConfigDict(extra="allow", alias_generator=to_camel, populate_by_name=True)

    name: Any = None
    arguments: Any = None
    cursor: Any = None
    max_age_ms: Any = None
    max_events: Any = None
    delivery: Any = None
    ttl_ms: Any = None


def _caller() -> service.Caller | None:
    principal = current_principal.get()
    if principal is None:
        return None
    return service.Caller(
        token_id=principal.token_id, scopes=principal.scopes, token_hash=principal.token_hash
    )


def _sessions() -> Session:
    from purser.db import get_sessionmaker

    return get_sessionmaker()()


def _error(ctx: ServerRequestContext[Any, Any], exc: service.EventsError) -> MCPError:
    code = exc.code
    if code == service.CALLBACK_ENDPOINT_ERROR and ctx.protocol_version not in (
        MODERN_PROTOCOL_VERSIONS
    ):
        code = service.CALLBACK_ENDPOINT_ERROR_DRAFT
    return MCPError(code=code, message=exc.message, data=exc.data)


# One per event loop (a limiter belongs to the loop that made it).
_HANDSHAKE_LIMITER: RunVar[anyio.CapacityLimiter] = RunVar("purser_event_handshakes")


def handshake_limiter() -> anyio.CapacityLimiter:
    """The capacity limiter verification handshakes run on, apart from the
    default thread limiter."""
    try:
        return _HANDSHAKE_LIMITER.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(service.HANDSHAKE_CONCURRENCY)
        _HANDSHAKE_LIMITER.set(limiter)
        return limiter


async def _run[T](
    ctx: ServerRequestContext[Any, Any],
    fn: Callable[[], T],
    limiter: anyio.CapacityLimiter | None = None,
) -> T:
    try:
        return await anyio.to_thread.run_sync(fn, limiter=limiter)
    except service.EventsError as exc:
        raise _error(ctx, exc) from None
    except privacy.DisclosureError as exc:
        raise MCPError(code=service.INVALID_PARAMS, message=f"Invalid params: {exc}") from None
    except inert.InertError as exc:
        # An inert copy (decision 200) sends no callback handshake.
        raise MCPError(
            code=service.UNSUPPORTED, message=str(exc), data={"reason": "inert"}
        ) from None


async def _list(ctx: ServerRequestContext[Any, Any], params: EventsParams) -> dict[str, Any]:
    def run() -> dict[str, Any]:
        service.require_read(_caller())
        return {"events": [t.descriptor() for t in event_catalog.CATALOG]}

    return await _run(ctx, run)


def _record_poll(caller: service.Caller, name: Any, result: dict[str, Any]) -> None:
    """A poll that returned events is a disclosure: one call row, like a
    tool's. A webhook delivery of the same events writes its equivalent
    (``service._record_delivered``, action ``mcp.events/deliver``). A poll
    that passed an event it could not read records which (#757)."""
    principal = current_principal.get()
    event_type = event_catalog.get(name) if isinstance(name, str) else None
    detail: dict[str, Any] = {
        "method": "events/poll",
        "event": name,
        "ok": True,
        "rows": len(result["events"]),
        "identity": principal.identity if principal else None,
        "privacy": service.privacy_record(event_type, result["events"]),
        "completion_point": "events_poll",
    }
    if result.get("skipped"):
        # Events passed because they could not be read (#757): which, by id.
        detail["skipped"] = [entry["eventId"] for entry in result["skipped"]]
    audit.record_call(
        actor_token_id=caller.token_id,
        kind="read",
        action="mcp.events/poll",
        entity_type="event",
        entity_id=None,
        request_id=uuid.uuid4(),
        detail=detail,
        channel="mcp",
        outcome="shared",
    )


async def _poll(ctx: ServerRequestContext[Any, Any], params: EventsParams) -> dict[str, Any]:
    caller = _caller()

    def run() -> dict[str, Any]:
        with _sessions() as session:
            result = service.poll(
                session,
                caller,
                name=params.name,
                arguments=params.arguments,
                cursor=params.cursor,
                max_age_ms=params.max_age_ms,
                max_events=params.max_events,
            )
        if (result["events"] or result.get("skipped")) and caller is not None:
            _record_poll(caller, params.name, result)
        return result

    return await _run(ctx, run)


async def _subscribe(ctx: ServerRequestContext[Any, Any], params: EventsParams) -> dict[str, Any]:
    caller = _caller()
    request = service.SubscribeRequest(
        name=params.name,
        arguments=params.arguments,
        delivery=params.delivery,
        cursor=params.cursor,
        max_age_ms=params.max_age_ms,
        ttl_ms=params.ttl_ms,
        ttl_given="ttl_ms" in params.model_fields_set,
    )
    deadline = anyio.current_time() + service.HANDSHAKE_WAIT_SECONDS
    while True:
        plan = await _run(ctx, lambda: service.prepare_subscribe(_sessions, caller, request))
        if not plan.needs_handshake:
            return await _run(ctx, partial(service.finish_subscribe, _sessions, plan))
        token_id = plan.caller.token_id
        try:
            pending = service.HANDSHAKES.claim(token_id, plan.callback_key)
        except service.EventsError as exc:
            raise _error(ctx, exc) from None
        if pending is not None:
            # The same token is verifying the same URL: wait without a
            # thread, then look again (verified now, or this call verifies).
            while not pending.is_set():
                if anyio.current_time() >= deadline:
                    raise _error(ctx, service.handshake_busy())
                await anyio.sleep(0.05)
            continue
        try:
            await _run(
                ctx, partial(service.handshake, _sessions, plan), limiter=handshake_limiter()
            )
            return await _run(ctx, partial(service.finish_subscribe, _sessions, plan))
        finally:
            service.HANDSHAKES.release(token_id)


async def _unsubscribe(ctx: ServerRequestContext[Any, Any], params: EventsParams) -> dict[str, Any]:
    caller = _caller()

    def run() -> dict[str, Any]:
        with _sessions() as session:
            result = service.unsubscribe(
                session,
                caller,
                name=params.name,
                arguments=params.arguments,
                delivery=params.delivery,
            )
            session.commit()
        return result

    return await _run(ctx, run)


class EventsExtension(ServerExtension):
    """``io.modelcontextprotocol/events``: poll and webhook delivery."""

    identifier = IDENTIFIER

    def settings(self) -> dict[str, Any]:
        # The catalog is fixed per build: no notifications/events/list_changed.
        return {}

    def methods(self) -> Sequence[MethodBinding]:
        return (
            MethodBinding("events/list", EventsParams, _list),
            MethodBinding("events/poll", EventsParams, _poll),
            MethodBinding("events/subscribe", EventsParams, _subscribe),
            MethodBinding("events/unsubscribe", EventsParams, _unsubscribe),
        )


async def advertise_events(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> Any:
    """Add the capability keys the handshake era and the webhook profile read
    (see the module docstring) to ``initialize`` and ``server/discover``."""
    result = await call_next(ctx)
    if ctx.method in ("initialize", "server/discover") and isinstance(result, BaseModel):
        # FastMCP's root middleware hands back the typed result, whose
        # capabilities model would drop an unknown key: send the wire dict.
        result = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    if ctx.method in ("initialize", "server/discover") and isinstance(result, dict):
        capabilities = result.setdefault("capabilities", {})
        if isinstance(capabilities, dict):
            capabilities["events"] = {}
            experimental = capabilities.setdefault("experimental", {})
            if isinstance(experimental, dict):
                experimental[IDENTIFIER] = {}
    return result


def install(server: Any) -> None:
    """Register the extension and the advertising middleware on the FastMCP
    server (once, at import of ``purser.mcp.server``). The middleware goes
    outermost, after FastMCP's own has re-typed the result."""
    server.add_extension(EventsExtension())
    server._mcp_server.middleware.insert(0, advertise_events)
