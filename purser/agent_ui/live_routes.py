"""The agent socket (decision 284) and helpers ``/live`` shares with it."""

import asyncio
import json
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing, suppress
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketState

from purser import audit, network
from purser.admin import security, service
from purser.admin.auth import SESSION_COOKIE
from purser.agent_ui import live_presence, requests, settings
from purser.agent_ui.errors import RequestError
from purser.agent_ui.live_listener import Listener, ListenerUnavailable, Notice, Subscription
from purser.agent_ui.notify import notify
from purser.config import get_settings
from purser.db import consistent_read, get_sessionmaker
from purser.logging import get_logger
from purser.models import ApiToken

MAX_MESSAGE_BYTES = 4 * 1024
_AUTH_SECONDS = 10.0
_PING_SECONDS = 30.0
_PONG_SECONDS = 90.0
_SEND_SECONDS = 5.0
router = APIRouter()
log = get_logger(__name__)


class SocketEnd(Exception):
    def __init__(self, code: int, reason: str = "") -> None:
        self.code = code
        self.reason = reason


class SocketQueryGuard:
    """Scrub and reject socket queries even if a proxy drops the upgrade."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" or scope["type"] == "websocket":
            path = scope["path"]
            root = scope.get("root_path", "")
            if root and path.startswith(f"{root}/"):
                path = path.removeprefix(root)
            if path.rstrip("/") in ("/agent-ui/socket", "/live") and scope["query_string"]:
                # Uvicorn logs the scope's query string on both HTTP responses
                # and WebSocket handshakes. Clear it before sending either.
                scope["query_string"] = b""
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 4401})
                else:
                    response = JSONResponse(
                        {"detail": "The live socket does not accept query parameters."},
                        status_code=400,
                    )
                    await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _origin_allowed(socket: WebSocket) -> bool:
    origins = socket.headers.getlist("origin")
    if len(origins) != 1:
        return False
    origin = origins[0]
    try:
        parsed = urlsplit(origin)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.path
            or "?" in origin
            or "#" in origin
            or any(char.isspace() for char in origin)
        ):
            return False
        _ = parsed.port
    except ValueError:
        return False
    own = socket.base_url
    http_scheme = "https" if own.scheme == "wss" else "http"
    settings = get_settings()
    # The origins REST's cross-site rule accepts (#429, #633), names in
    # PURSER_ALLOWED_HOSTS included.
    return network.normalize_origin(origin) in {
        network.normalize_origin(str(own.replace(scheme=http_scheme))),
        network.normalize_origin(settings.public_url),
        *network.allowed_origins(settings.public_url, settings.allowed_hosts),
    }


async def _close(socket: WebSocket, code: int, reason: str = "") -> None:
    if socket.application_state is not WebSocketState.DISCONNECTED:
        with suppress(TimeoutError, WebSocketDisconnect):
            async with asyncio.timeout(_SEND_SECONDS):
                await socket.close(code=code, reason=reason)


async def _send(socket: WebSocket, message: Notice) -> None:
    try:
        async with asyncio.timeout(_SEND_SECONDS):
            await socket.send_json(message)
    except TimeoutError:
        raise SocketEnd(1012) from None


def _decode(message: Mapping[str, Any], limit: int | None = None) -> dict[str, Any]:
    limit = limit or MAX_MESSAGE_BYTES
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message["code"])
    body = message.get("text")
    if body is None:
        if len(message.get("bytes") or b"") > limit:
            raise SocketEnd(1009)
        raise SocketEnd(1008)
    if len(body.encode()) > limit:
        raise SocketEnd(1009)
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        raise SocketEnd(1008) from None
    if not isinstance(value, dict):
        raise SocketEnd(1008)
    return value


async def _agent_credential(socket: WebSocket) -> str:
    if SESSION_COOKIE in socket.cookies:
        raise SocketEnd(4401)
    headers = socket.headers.getlist("authorization")
    if headers:
        if len(headers) != 1 or not headers[0].startswith("Bearer "):
            raise SocketEnd(4401)
        raw = headers[0].removeprefix("Bearer ").strip()
    else:
        await socket.accept()
        try:
            async with asyncio.timeout(_AUTH_SECONDS):
                frame = _decode(await socket.receive())
        except TimeoutError:
            raise SocketEnd(4401) from None
        if frame.keys() != {"type", "token"} or frame["type"] != "auth":
            raise SocketEnd(4401)
        raw = frame["token"]
    if not isinstance(raw, str) or not raw:
        raise SocketEnd(4401)
    return raw


Source = Literal["client", "notice", "timer"]


async def _events(
    socket: WebSocket,
    subscription: Subscription,
    deadline: Callable[[], float],
) -> AsyncGenerator[tuple[Source, Notice], None]:
    """Multiplex one client receive and one notification without dropping either."""
    loop = asyncio.get_running_loop()
    inbound = asyncio.create_task(socket.receive())
    pending_notice = asyncio.create_task(subscription.get())
    try:
        while True:
            remaining = deadline() - loop.time()
            if remaining <= 0:
                yield "timer", {}
            done, _ = await asyncio.wait(
                (inbound, pending_notice),
                timeout=max(0, deadline() - loop.time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if inbound in done:
                message = inbound.result()
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(message["code"])
                inbound = asyncio.create_task(socket.receive())
                yield "client", dict(message)
            if pending_notice in done:
                notice = pending_notice.result()
                if notice is None:
                    raise ListenerUnavailable
                pending_notice = asyncio.create_task(subscription.get())
                yield "notice", notice
    finally:
        with CancelScope(shield=True):
            inbound.cancel()
            pending_notice.cancel()
            await asyncio.gather(inbound, pending_notice, return_exceptions=True)


def _require_live(token: ApiToken | None, *, browser: bool) -> ApiToken:
    if (
        token is None
        or (token.kind == "session") != browser
        or not security.can_read(token.scopes)
        or not service.token_is_live(token, datetime.now(UTC))
    ):
        raise SocketEnd(4401)
    return token


def _agent_token(session: Session, owner: live_presence.Owner) -> ApiToken:
    token = _require_live(session.get(ApiToken, owner.token_id), browser=False)
    if not live_presence.owns_socket(session, owner):
        raise SocketEnd(1000, "Agent reconnected")
    return token


def _check_agent(owner: live_presence.Owner) -> ApiToken:
    with get_sessionmaker()() as session:
        return _agent_token(session, owner)


def _initial_queue(owner: live_presence.Owner) -> tuple[Notice, list[Notice]]:
    with get_sessionmaker()() as session:
        consistent_read(session)
        _agent_token(session, owner)
        config = settings.presentation(session)
        queued = requests.list_items(session, status="queued", limit=None, agent=True)
        return (
            {
                "type": "hello",
                "protocol": 1,
                "agent_name": config.agent_ui_name or "Agent",
                "queued": len(queued),
            },
            [
                {"type": "request.queued", "request": item.model_dump(mode="json")}
                for item in queued
            ],
        )


def _agent_notice(owner: live_presence.Owner, notice: Notice) -> tuple[ApiToken, Notice | None]:
    with get_sessionmaker()() as session:
        token = _agent_token(session, owner)
        if notice.get("type") != "request":
            return token, None
        item = requests.compact_item(session, UUID(notice["id"]))
        if item is None:
            return token, None
        if item.status == "queued":
            return token, {"type": "request.queued", "request": item.model_dump(mode="json")}
        return token, {
            "type": "request.updated",
            "id": str(item.id),
            "status": item.status,
            "reason": notice["reason"],
        }


def _agent_audit(owner: live_presence.Owner, action: str, code: int | None = None) -> None:
    audit.record_call(
        actor_token_id=owner.token_id,
        kind=audit.KIND_READ,
        action=action,
        entity_type="agent_ui",
        entity_id=None,
        request_id=owner.generation,
        detail={"close_code": code} if code is not None else {},
        channel="websocket",
        strict=code is None,
    )


def _announce_open(owner: live_presence.Owner) -> None:
    # Strict socket-open capture has already committed. Summaries can use that
    # audit row even if this socket opens within the checkpoint throttle window.
    with get_sessionmaker().begin() as session:
        token = _agent_token(session, owner)
        if not settings.hear(session, token, from_socket=True):
            notify(session, "summary", {})


async def _agent_stream(
    socket: WebSocket,
    subscription: Subscription,
    owner: live_presence.Owner,
    token: ApiToken,
    pong_by: float,
) -> None:
    loop = asyncio.get_running_loop()
    ping_at = loop.time() + _PING_SECONDS
    checked_until = _loop_deadline(token.expires_at)
    awaiting_pong = False

    def deadline() -> float:
        return min(ping_at, pong_by, checked_until)

    async with aclosing(_events(socket, subscription, deadline)) as events:
        async for source, message in events:
            now = loop.time()
            if now >= pong_by:
                raise SocketEnd(1008, "Pong timeout")
            if source == "client":
                if _decode(message) != {"type": "pong"}:
                    raise SocketEnd(1008)
                if not awaiting_pong:
                    continue
                await run_in_threadpool(_check_agent, owner)
                if not await run_in_threadpool(live_presence.renew, owner, _PONG_SECONDS):
                    raise SocketEnd(1000, "Agent reconnected")
                pong_by = now + _PONG_SECONDS
                awaiting_pong = False
            else:
                token, frame = await run_in_threadpool(_agent_notice, owner, message)
                checked_until = _loop_deadline(token.expires_at)
                if frame is not None:
                    await _send(socket, frame)
                if now >= ping_at:
                    await _send(socket, {"type": "ping"})
                    ping_at = now + _PING_SECONDS
                    awaiting_pong = True


def _loop_deadline(expires: datetime | None) -> float:
    if expires is None:
        return float("inf")
    return asyncio.get_running_loop().time() + max(0, (expires - datetime.now(UTC)).total_seconds())


@router.websocket("/agent-ui/socket")
async def agent_socket(socket: WebSocket) -> None:
    listener: Listener = socket.app.state.agent_ui_listener
    owner = None
    admitted = False
    audited = False
    close_code = 1000
    try:
        raw = await _agent_credential(socket)
        token = await run_in_threadpool(live_presence.authenticate, raw, browser=False)
        if token is None:
            raise SocketEnd(4401)
        await listener.wait_ready()
        with listener.subscribe() as subscription:
            if socket.application_state is WebSocketState.CONNECTING:
                await socket.accept()
            owner = live_presence.Owner(token.id, uuid4())
            pong_by = asyncio.get_running_loop().time() + _PONG_SECONDS
            admitted = await run_in_threadpool(live_presence.admit, owner, _PONG_SECONDS)
            if not admitted:
                raise SocketEnd(4009, "Another agent is connected")
            token = await run_in_threadpool(_check_agent, owner)
            await run_in_threadpool(_agent_audit, owner, "agent_ui.socket_open")
            audited = True
            await run_in_threadpool(_announce_open, owner)
            hello, initial_items = await run_in_threadpool(_initial_queue, owner)
            await _send(socket, hello)
            for item in initial_items:
                await run_in_threadpool(_check_agent, owner)
                await _send(socket, item)
            await _agent_stream(socket, subscription, owner, token, pong_by)
    except WebSocketDisconnect as exc:
        close_code = exc.code
    except SocketEnd as exc:
        close_code = exc.code
        await _close(socket, close_code, exc.reason)
    except (ListenerUnavailable, SQLAlchemyError, audit.CaptureUnavailable, RequestError):
        close_code = 1012
        await _close(socket, close_code)
    finally:
        if admitted and owner is not None:
            with CancelScope(shield=True):
                try:
                    await run_in_threadpool(live_presence.release, owner)
                except SQLAlchemyError:
                    log.warning("agent socket owner cleanup deferred to expiry")
                if audited:
                    await run_in_threadpool(
                        _agent_audit, owner, "agent_ui.socket_close", close_code
                    )
