"""The PostgreSQL notification stream owned by one serve process."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager, suppress
from typing import Any

import psycopg
from cryptography.fernet import InvalidToken
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from purser import crypto
from purser.db import get_engine
from purser.logging import get_logger

CHANNEL = "purser_agent_ui"
_NOTICE_CONTEXT = f"{CHANNEL}:"
_NOTIFY_LIMIT_BYTES = 8000
_QUEUE_SIZE = 128
log = get_logger(__name__)

Notice = dict[str, Any]
Subscription = asyncio.Queue[Notice | None]


class ListenerUnavailable(Exception):
    """A client must reconnect and take a new snapshot."""


def _seal(notice: Notice) -> bytes:
    return crypto.encrypt(_NOTICE_CONTEXT + json.dumps(notice, separators=(",", ":")))


def publish(session: Session | Connection, notice: Notice) -> None:
    # Database reporting clients can listen even without access to the tables
    # these notices describe. Only Purser can read or authenticate a notice.
    payload = _seal(notice)
    if len(payload) >= _NOTIFY_LIMIT_BYTES:
        fallback: Notice = {"type": "changed", "bulk": True}
        if isinstance(notice.get("topics"), list):
            fallback["topics"] = notice["topics"]
        payload = _seal(fallback)
    session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": CHANNEL, "payload": payload.decode("ascii")},
    )


def open_notice(payload: str) -> Notice | None:
    try:
        opened = crypto.decrypt(payload.encode())
        if not opened.startswith(_NOTICE_CONTEXT):
            return None
        notice = json.loads(opened.removeprefix(_NOTICE_CONTEXT))
    except (InvalidToken, ValueError, RecursionError):
        return None
    return notice if isinstance(notice, dict) and isinstance(notice.get("type"), str) else None


class Listener:
    def __init__(self) -> None:
        self._ready = asyncio.Event()
        self._subscribers: set[Subscription] = set()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        # One app can run under more than one event loop in turn (a test
        # client entered twice); an Event binds to the first loop it waits in.
        self._ready = asyncio.Event()
        task = asyncio.create_task(self._listen())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    @contextmanager
    def subscribe(self) -> Iterator[Subscription]:
        if not self._ready.is_set():
            raise ListenerUnavailable
        queue: Subscription = asyncio.Queue(maxsize=_QUEUE_SIZE)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    async def wait_ready(self) -> None:
        try:
            async with asyncio.timeout(5):
                await self._ready.wait()
        except TimeoutError:
            raise ListenerUnavailable from None

    def _drop(self, queue: Subscription) -> None:
        self._subscribers.discard(queue)
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(None)

    def _dispatch(self, payload: str) -> None:
        notice = open_notice(payload)
        if notice is not None:
            for queue in tuple(self._subscribers):
                if queue.full():
                    self._drop(queue)
                else:
                    queue.put_nowait(notice)

    async def _listen(self) -> None:
        delay = 0.25
        while True:
            try:
                engine = get_engine()
                args, kwargs = engine.dialect.create_connect_args(engine.url)
                async with asyncio.timeout(5):
                    connection = await psycopg.AsyncConnection.connect(
                        *args, **kwargs, autocommit=True
                    )
                async with connection:
                    await connection.execute("LISTEN purser_agent_ui")
                    self._ready.set()
                    delay = 0.25
                    async with aclosing(connection.notifies()) as notices:
                        async for notice in notices:
                            self._dispatch(notice.payload)
            except (psycopg.Error, OSError, TimeoutError):
                log.warning("live notification listener disconnected; retrying")
            finally:
                self._ready.clear()
                for queue in tuple(self._subscribers):
                    self._drop(queue)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)
