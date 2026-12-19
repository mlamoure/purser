"""The ``/live`` WebSocket (issue #1331, decision 284 as amended by 317).

Browsers authenticate with the session cookie and must come from Purser's own
origin (#429). Native clients send ``{"type": "auth", "token": ...}`` as the
first frame (or the bearer in the upgrade header, as the agent socket allows;
never in the URL), and may send a fresh one at any time before the token
expires; the socket closes with 4401 at expiry or revocation.

Client frames: ``auth``, ``subscribe {id, path, query, etag?}``,
``unsubscribe {id}``. Server frames: ``ready``, ``snapshot``, ``update`` and
``unchanged`` (each ``{id, etag, ...}``), ``changed`` (the ID-only row
notices that drive the UI's glow), ``refetch {ids}`` and ``error``.
"""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketState

from purser.admin import security, service
from purser.admin.auth import SESSION_COOKIE
from purser.agent_ui import live_routes
from purser.agent_ui.live_listener import ListenerUnavailable
from purser.agent_ui.live_routes import SocketEnd, _close, _decode, _origin_allowed
from purser.db import get_sessionmaker
from purser.live import hub as live_hub
from purser.live.hub import Connection, Credential, Hub
from purser.logging import get_logger
from purser.models import ApiToken

router = APIRouter()
log = get_logger(__name__)

PROTOCOL = 1
# A subscribe frame holds one GET's path and query: the size of a long URL.
MAX_MESSAGE_BYTES = 16 * 1024
# The server's own frame limit (`purser serve`): the larger of the two
# sockets'; each route checks its own limit on every frame.
MAX_SOCKET_FRAME_BYTES = max(MAX_MESSAGE_BYTES, live_routes.MAX_MESSAGE_BYTES)
_AUTH_SECONDS = 5.0
# A send that cannot complete in this long means the client stopped reading.
_SEND_SECONDS = 30.0
# A fresh token comes every few minutes at most; faster `auth` frames are refused.
_AUTH_INTERVAL_SECONDS = 2.0


def _authenticate(raw: str, *, cookie: bool) -> tuple[ApiToken, live_hub.PrincipalState] | None:
    with get_sessionmaker()() as session:
        token = service.authenticate_token(session, raw)
        if token is None or not security.can_read(token.scopes):
            return None
        if cookie and token.kind != "session":
            return None
        state = live_hub.principal_state(session, token)
        if state is None:
            return None
        session.commit()
        return token, state


def _expires_text(expires: datetime | None) -> str | None:
    return expires.isoformat() if expires else None


async def _auth_frame(socket: WebSocket) -> str:
    try:
        async with asyncio.timeout(_AUTH_SECONDS):
            frame = _decode_live(await socket.receive())
    except TimeoutError:
        raise SocketEnd(4401) from None
    return _token_of(frame)


def _token_of(frame: dict[str, Any]) -> str:
    if frame.keys() != {"type", "token"} or frame["type"] != "auth":
        raise SocketEnd(4401)
    raw = frame["token"]
    if not isinstance(raw, str) or not raw:
        raise SocketEnd(4401)
    return raw


def _decode_live(message: Any) -> dict[str, Any]:
    return _decode(message, MAX_MESSAGE_BYTES)


def _seconds_until(expires: datetime | None) -> float | None:
    if expires is None:
        return None
    return max(0.0, (expires - datetime.now(UTC)).total_seconds())


async def _writer(socket: WebSocket, connection: Connection) -> None:
    while (frame := await connection.next_frame()) is not None:
        try:
            async with asyncio.timeout(_SEND_SECONDS):
                await socket.send_text(frame)
        except TimeoutError:
            connection.end(1013, "Client is not reading")
            return
        except (WebSocketDisconnect, RuntimeError):
            connection.end(1000)
            return


async def _handle(hub: Hub, connection: Connection, frame: dict[str, Any]) -> None:
    kind = frame.get("type")
    if kind == "auth":
        if connection.credential.cookie:
            raise SocketEnd(1008)
        now = asyncio.get_running_loop().time()
        if now - connection.last_auth < _AUTH_INTERVAL_SECONDS:
            # A fresh token comes every few minutes; a stream of them is refused.
            connection.push_control(
                live_hub.control(
                    {"type": "error", "code": "auth_too_soon", "detail": "wait before re-sending"}
                )
            )
            return
        connection.last_auth = now
        raw = _token_of(frame)
        found = await run_in_threadpool(_authenticate, raw, cookie=False)
        if found is None:
            raise SocketEnd(4401)
        token, state = found
        hub.reauthenticated(connection, token.id, raw)
        connection.apply(state)
        connection.push_control(
            live_hub.control({"type": "ready", "expires_at": _expires_text(state.expires)})
        )
        return
    sub_id = frame.get("id")
    if not isinstance(sub_id, str) or not 0 < len(sub_id) <= 64:
        raise SocketEnd(1008)
    if kind == "subscribe" and frame.keys() <= {"type", "id", "path", "query", "etag"}:
        known = frame.get("etag")
        hub.subscribe(
            connection,
            sub_id,
            frame.get("path"),
            frame.get("query"),
            known if isinstance(known, str) else None,
        )
    elif kind == "unsubscribe" and frame.keys() == {"type", "id"}:
        hub.unsubscribe(connection, sub_id)
    else:
        raise SocketEnd(1008)


@router.websocket("/live")
async def live_socket(socket: WebSocket) -> None:
    hub: Hub = socket.app.state.live_hub
    connection: Connection | None = None
    writer: asyncio.Task[None] | None = None
    inbound: asyncio.Task[Any] | None = None
    try:
        raw_cookie = socket.cookies.get(SESSION_COOKIE)
        if raw_cookie is not None:
            if not _origin_allowed(socket):
                raise SocketEnd(4403)
            credential = Credential(raw_cookie, cookie=True)
        else:
            # Like the agent socket: the bearer in the upgrade header or in a
            # first auth frame, never in the URL.
            headers = socket.headers.getlist("authorization")
            if headers:
                if len(headers) != 1 or not headers[0].startswith("Bearer "):
                    raise SocketEnd(4401)
                credential = Credential(headers[0].removeprefix("Bearer ").strip(), cookie=False)
            else:
                # Unauthenticated sockets are held per client address, so one
                # client cannot use up the room every other client needs.
                # IPv6 by its /64. Behind a proxy Purser does not trust
                # (FORWARDED_ALLOW_IPS), every client shares the proxy's address.
                address = live_hub.client_address(socket.client.host if socket.client else "")
                if (
                    hub.awaiting_auth.get(address, 0) >= live_hub.MAX_AWAITING_AUTH_PER_ADDRESS
                    or sum(hub.awaiting_auth.values()) >= live_hub.MAX_AWAITING_AUTH
                ):
                    raise SocketEnd(1013, "Try again later")
                hub.awaiting_auth[address] = hub.awaiting_auth.get(address, 0) + 1
                try:
                    await socket.accept()
                    credential = Credential(await _auth_frame(socket), cookie=False)
                finally:
                    hub.awaiting_auth[address] -= 1
                    if not hub.awaiting_auth[address]:
                        del hub.awaiting_auth[address]
        found = await run_in_threadpool(_authenticate, credential.raw, cookie=credential.cookie)
        if found is None:
            raise SocketEnd(4401)
        token, state = found
        await hub.listener.wait_ready()
        if socket.application_state is WebSocketState.CONNECTING:
            await socket.accept()
        connection = Connection(socket.scope, token.id, credential)
        connection.apply(state)
        hub.add(connection)
        connection.push_control(
            live_hub.control(
                {
                    "type": "ready",
                    "protocol": PROTOCOL,
                    "max_subscriptions": live_hub.MAX_SUBSCRIPTIONS,
                    "expires_at": _expires_text(state.expires),
                }
            )
        )
        writer = asyncio.create_task(_writer(socket, connection))
        inbound = asyncio.create_task(socket.receive())
        while True:
            wait = _seconds_until(connection.expires)
            done, _ = await asyncio.wait(
                (inbound, writer), timeout=wait, return_when=asyncio.FIRST_COMPLETED
            )
            if writer in done:
                code, reason = connection.closing or (1000, "")
                raise SocketEnd(code, reason)
            if inbound in done:
                frame = _decode_live(inbound.result())
                inbound = asyncio.create_task(socket.receive())
                await _handle(hub, connection, frame)
            elif _seconds_until(connection.expires) == 0:
                # Expiry passed without a fresh token: recheck (a session's
                # idle window may have moved), then close if it really ended.
                checked = await run_in_threadpool(live_hub.check_principal, connection.principal)
                if checked is None:
                    raise SocketEnd(4401)
                connection.apply(checked)
                if connection.closing is not None:
                    raise SocketEnd(*connection.closing)
    except WebSocketDisconnect:
        pass
    except SocketEnd as exc:
        await _close(socket, exc.code, exc.reason)
    except (ListenerUnavailable, SQLAlchemyError):
        await _close(socket, 1012)
    finally:
        if inbound is not None:
            inbound.cancel()
        if connection is not None:
            hub.remove(connection)
            connection.end(1000)
        if writer is not None:
            writer.cancel()
            with suppress(asyncio.CancelledError):
                await writer
