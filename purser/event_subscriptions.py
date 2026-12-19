"""MCP Events: poll and webhook delivery over the events stream (issue #721,
decision 150).

The protocol layer is ``purser/mcp/events.py``; the catalog of event types is
``purser/event_catalog.py``. This module is the service: cursors, poll,
webhook subscriptions (subscribe, refresh, unsubscribe, the admin's list and
removal), callback verification, fan-out and signed delivery.

Positions. A cursor is an opaque encoding of a position ``(at, id)`` on the
events stream's keyset (the same order ``GET /events`` and ``whats_new``
page in). ``events.at`` is its transaction's start time, so a transaction
that started earlier can commit later with an older ``at`` than an event
already served. Every read therefore stops at a **barrier**: the start of
the oldest transaction still open on the database (or now). Everything older
than the barrier is final, so a cursor never passes an event that has yet to
commit. A long transaction (a large sync) delays delivery until it commits;
it never loses an event.

Webhooks. Subscriptions are rows (``event_subscriptions``) owned by the
token that created them. The delivery job (every two minutes) expires
lapsed leases, ends subscriptions whose token was revoked or expired (and
tells the receiver with a signed ``terminated`` envelope) or whose callback
origin left the allowlist, fans new events out into ``webhook_deliveries``
(shared with the admin webhooks) and sends them signed per Standard Webhooks.
A delivery is retried 4 times over about 15 minutes; 410 and 413 are final.
Redirects are never followed. The allowlist of callback origins
(``PURSER_EVENT_CALLBACK_ORIGINS``) is the destination check.

A row this process cannot read (#735). A subscription whose stored URL,
arguments or secret do not decrypt, or that the job cannot judge, is held,
not ended: nothing is fanned out or sent for it, its waiting deliveries stay
waiting, and every cycle tries again. It ends as ``faulted`` only after
UNREADABLE_GRACE of that, and never while this process's own encryption key
fails the database's canary (a key rotation the worker has not been
restarted for): then the fault is the process, and a restart with the right
key resumes everything. A database error stays with the subscription it
happened in; the others proceed.

An event this process cannot read (#757). Every path opens each event on its
own, so one that does not decrypt holds up nothing behind it. While this
process's key fails the canary, every path holds at it and counts nothing.
With a key that matches, fan-out queues it with its filters still to apply,
and its delivery is retried and passed only after the same day
(``count_unreadable_attempt``), with an audit row and the event named in the
admin list and a renewal's ``deliveryStatus``; ``events/poll`` passes it at
once and names it in ``skipped``, with a cursor that reads it again. An
agent finds, renews (which rewrites what does not decrypt) and ends its
subscription without reading its stored URL or arguments.

Retention (#735). ``prune_expired`` (nightly, ``webhooks.prune_daily``)
deletes finished deliveries (both kinds) and ended subscriptions older than
``PURSER_DELIVERY_RETENTION_DAYS``; never a delivery still waiting.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import math
import secrets
import ssl
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import jsonschema
from cryptography.fernet import InvalidToken
from sqlalchemy import LargeBinary, func, select, text, tuple_, type_coerce, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session, defer
from sqlalchemy.orm.attributes import set_committed_value

from purser import appsettings, audit, crypto, event_catalog, network, privacy, webhook_data
from purser.admin import security
from purser.admin import service as admin_service
from purser.logging import get_logger
from purser.models import ApiToken, Event, EventSubscription, WebhookDelivery

log = get_logger(__name__)

IDENTIFIER = "io.modelcontextprotocol/events"

# -- error codes (SEP-3415, Final) -------------------------------------------
INVALID_PARAMS = -32602
NOT_FOUND = -32023
FORBIDDEN = -32024
RESOURCE_EXHAUSTED = -32025
UNSUPPORTED = -32026
CALLBACK_ENDPOINT_ERROR = -32027
# The draft the webhook profile (handshake-era clients) follows numbered it so.
CALLBACK_ENDPOINT_ERROR_DRAFT = -32015

# -- limits ------------------------------------------------------------------
NEXT_POLL_MS = 60_000
DEFAULT_MAX_EVENTS = 50
MAX_EVENTS = 100
SCAN_LIMIT = 500  # events examined per poll or fan-out pass per subscription
REPLAY_CEILING = timedelta(days=30)  # the oldest position a cursor resumes from
DEFAULT_TTL = timedelta(hours=24)
MIN_TTL = timedelta(minutes=5)
MAX_TTL = timedelta(days=7)
SECRET_GRACE = timedelta(minutes=15)  # old secret still signs after a rotation
VERIFIED_FOR = timedelta(days=7)  # a (token, url) handshake covers later subscribes
MAX_SUBSCRIPTIONS_PER_TOKEN = 100
# Verification handshakes (#740): each is an outbound POST that can take up to
# REQUEST_DEADLINE_SECONDS, so one token may start at most this many per
# window, one at a time, and every handshake runs on its own small capacity
# limiter (``purser.mcp.events``), never on the thread pool REST routes and
# MCP tools share.
HANDSHAKES_PER_WINDOW = 5
HANDSHAKE_WINDOW_SECONDS = 60.0
HANDSHAKE_CONCURRENCY = 4  # handshakes running at once, all tokens together
# How long a subscribe waits for the same token's handshake to the same URL.
HANDSHAKE_WAIT_SECONDS = 15.0
HTTP_TIMEOUT_SECONDS = 5.0  # connect, read, write and pool, each
REQUEST_DEADLINE_SECONDS = 10.0  # one callback request, all of it
MAX_RESPONSE_BYTES = 64 * 1024  # read back from a callback at most
MAX_BODY_BYTES = 256 * 1024
MAX_ATTEMPTS = 5
# The delivery pass's own limits (separate from the admin webhooks').
MCP_BATCH = 50  # deliveries attempted per cycle
MCP_BUDGET_SECONDS = 30.0  # no new attempt starts after this much of a pass
FANOUT_PER_SUBSCRIPTION = 100  # new deliveries one subscription gets per pass
FANOUT_PER_TOKEN = 200  # across one token's subscriptions, per pass
MAX_PENDING_PER_SUBSCRIPTION = 500  # no more are queued while this many wait
MAX_PENDING_PER_TOKEN = 1000  # the same, across one token's subscriptions (#740)
# A transport failure (nothing answered) to an origin skips the same token's
# other deliveries to that origin for the rest of the pass: an asleep receiver
# costs one attempt per pass, not one per waiting delivery.
UNREACHABLE = ("connection_refused", "timeout", "tls_error")
BACKOFF_SECONDS = (60, 120, 240, 480)  # about 15 minutes in all
# How long a subscription the delivery job cannot read or judge is held and
# retried before it ends as ``faulted`` (#735). Long enough for an operator
# to notice a worker running on the wrong key, or a rollout that restarted
# one process before the other; short enough that a row that is truly
# corrupt does not linger.
UNREADABLE_GRACE = timedelta(hours=24)
# A delivery whose event (or anything its payload reads) does not decrypt
# under a key that matches the database (#757) is retried on the usual
# backoff, then hourly, and passed only once it has been unreadable for
# UNREADABLE_GRACE and tried MAX_ATTEMPTS times: the same day a subscription
# row gets, so a process restarted late in a key rotation loses nothing.
UNREADABLE_RETRY = timedelta(hours=1)
# Retention pruning (#735): rows per DELETE, and DELETEs per table per run.
# Subscriptions go in smaller batches because each one takes its handle's
# advisory lock for the batch's transaction.
PRUNE_BATCH = 5000
PRUNE_SUBSCRIPTION_BATCH = 500
PRUNE_MAX_BATCHES = 200
ZERO_ID = uuid.UUID(int=0)
MAX_ID = uuid.UUID(int=(1 << 128) - 1)
CURSOR_PREFIX = "c1."
SECRET_PREFIX = "whsec_"
LAST_ERRORS = (
    "connection_refused",
    "timeout",
    "tls_error",
    "http_4xx",
    "http_5xx",
    "challenge_failed",
)
# ``last_error`` when the fault is Purser's own, not the endpoint's (#735): a
# database error kept the delivery job from judging the subscription or
# fanning events out to it. It is retried every cycle and nothing is skipped;
# the value (with ``failed_since``) is what tells an admin and the agent
# (``deliveryStatus``) that the subscription is not being served meanwhile.
INTERNAL_ERROR = "internal_error"
# session.info key: the subscriptions a database error was noted for in the
# pass this session is running, so the step that succeeds does not clear what
# the other step just set.
_NOTED = "purser.event_subscriptions.database_errors"


class EventsError(Exception):
    """A protocol error: the JSON-RPC ``code``, its name as the message, and
    a typed ``data``."""

    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def invalid(reason: str, **data: Any) -> EventsError:
    return EventsError(INVALID_PARAMS, f"Invalid params: {reason}", {"reason": reason, **data})


def forbidden(reason: str, **data: Any) -> EventsError:
    return EventsError(FORBIDDEN, "Forbidden", {"reason": reason, **data})


def not_found(kind: str, **data: Any) -> EventsError:
    return EventsError(NOT_FOUND, "NotFound", {"kind": kind, **data})


@dataclass(frozen=True)
class Caller:
    """Who is asking: the token (the principal) and its scopes."""

    token_id: uuid.UUID
    scopes: tuple[str, ...]
    # The digest of the credential the caller presented (#1330). None only
    # for in-process callers that hold no credential; the token's current
    # digest is then used.
    token_hash: str | None = None


# -- positions and cursors ---------------------------------------------------

Position = tuple[datetime, uuid.UUID]


def encode_cursor(position: Position) -> str:
    at, event_id = position
    raw = json.dumps([at.astimezone(UTC).isoformat(), str(event_id)], separators=(",", ":"))
    return CURSOR_PREFIX + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> Position:
    if not isinstance(cursor, str) or not cursor.startswith(CURSOR_PREFIX):
        raise invalid("cursor is not one this server issued")
    body = cursor[len(CURSOR_PREFIX) :]
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        at_text, id_text = json.loads(raw)
        at = datetime.fromisoformat(at_text)
        if at.tzinfo is None:
            raise ValueError("naive")
        return at, uuid.UUID(id_text)
    except (ValueError, TypeError, binascii.Error, json.JSONDecodeError):
        raise invalid("cursor is not one this server issued") from None


def db_now(session: Session) -> datetime:
    now: datetime = session.execute(select(func.now())).scalar_one()
    return now


# Client sessions only, as the search text cache's guard reads them
# (``search.textcache``): an autovacuum worker has a transaction open while
# it works on a table and never writes an event, so counting it held every
# event recorded after it started until it finished.
_BARRIER_SQL = text(
    """
    SELECT LEAST(now(), COALESCE((
      SELECT min(xact_start) FROM pg_stat_activity
      WHERE datname = current_database()
        AND backend_type = 'client backend'
        AND pid <> pg_backend_pid()
        AND xact_start IS NOT NULL
    ), now()))
    """
)


def barrier(session: Session) -> datetime:
    """The start of the oldest other client transaction still open, or now:
    events older than this are committed or gone for good."""
    value: datetime = session.execute(_BARRIER_SQL).scalar_one()
    return value


def head(session: Session) -> Position:
    """ "Now" as a position: everything already final lies before it."""
    return barrier(session), ZERO_ID


def _before(position: Position) -> Position:
    """A position just before ``position``: resuming from it serves the event
    at ``position`` again, never anything earlier than its instant."""
    return position[0] - timedelta(microseconds=1), MAX_ID


def _floor(session: Session, max_age_ms: int | None) -> datetime:
    now = db_now(session)
    floor = now - REPLAY_CEILING
    if max_age_ms is not None:
        floor = max(floor, now - timedelta(milliseconds=max_age_ms))
    return floor


def resume_from(
    session: Session, name: str, cursor: Position, max_age_ms: int | None
) -> tuple[Position, bool]:
    """Where a replay from ``cursor`` starts, and whether that skips events
    (``truncated``): the later of the cursor and the replay floor (now minus
    ``maxAgeMs``, never older than the 30-day ceiling)."""
    floor = _floor(session, max_age_ms)
    if cursor[0] >= floor:
        return cursor, False
    skipped = session.execute(
        select(Event.id)
        .where(
            Event.type == name,
            tuple_(Event.at, Event.id) > tuple_(cursor[0], cursor[1]),
            Event.at < floor,
        )
        .limit(1)
    ).first()
    return (floor, ZERO_ID), skipped is not None


# The stored payload as the bytes it is, not decrypted by the column's type:
# ``_scan`` reads it this way so that one event that does not decrypt fails
# only when that event is opened (``_open``), never the whole scan (#757).
_RAW_PAYLOAD = type_coerce(Event.__table__.c.payload_enc, LargeBinary).label("payload_raw")

Scanned = tuple[Event, bytes | None]


def _scan(session: Session, name: str, after: Position, until: datetime) -> list[Scanned]:
    """The next events of type ``name`` after ``after`` and before ``until``,
    each with its payload still encrypted: open each with ``_open`` before
    reading it."""
    rows = session.execute(
        select(Event, _RAW_PAYLOAD)
        .options(defer(Event.payload))
        .where(
            Event.type == name,
            tuple_(Event.at, Event.id) > tuple_(after[0], after[1]),
            Event.at < until,
        )
        .order_by(Event.at, Event.id)
        .limit(SCAN_LIMIT)
    ).all()
    return [(row[0], row[1]) for row in rows]


def _open(event: Event, raw: bytes | None) -> None:
    """Decrypt a scanned event's payload onto it. Raises InvalidToken when
    the stored payload does not decrypt with this process's key."""
    if "payload" in event.__dict__:
        return  # already loaded in this session
    payload = crypto.decrypt_json(bytes(raw)) if raw is not None else None
    set_committed_value(event, "payload", payload)


def unreadable_entry(event: Event) -> dict[str, Any]:
    """What an agent is told about an event Purser passed because it could
    not be read (#757): which event, never its payload."""
    return {
        "eventId": str(event.id),
        "name": event.type,
        "timestamp": _iso(event.at),
        "reason": "unreadable",
    }


def _public_data(session: Session, event: Event, data: dict[str, Any]) -> dict[str, Any]:
    from purser import events, webhook_data

    if event.type == "transaction.posted":
        correction = webhook_data.event_correction(session, event)
        if correction is not None:
            data = {**data, "correction": correction}
    return cast(dict[str, Any], events.public_event(session, event, data)["data"])


def occurrence(
    session: Session, event_type: event_catalog.EventType, event: Event, withheld: set[str]
) -> dict[str, Any]:
    data = event_type.project(session, event)
    return {
        "eventId": str(event.id),
        "name": event.type,
        "timestamp": event.at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "data": event_catalog.disclose(event_type, _public_data(session, event, data), withheld),
    }


# -- arguments ---------------------------------------------------------------


@dataclass(frozen=True)
class Subscription:
    """A validated ``(name, arguments)`` pair."""

    event_type: event_catalog.EventType
    arguments: dict[str, Any]
    withheld: set[str]

    @property
    def canonical(self) -> str:
        return canonical_json(self.arguments)

    def matches(self, session: Session, event: Event) -> dict[str, Any] | None:
        """The projected payload when the event passes the filters, else None."""
        data = self.event_type.project(session, event)
        return data if self.event_type.matches(data, self.arguments) else None


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def resolve(name: Any, arguments: Any) -> Subscription:
    if not isinstance(name, str) or not name:
        raise invalid("name is required")
    event_type = event_catalog.get(name)
    if event_type is None:
        raise not_found("event", name=name)
    args = {} if arguments is None else arguments
    if not isinstance(args, dict):
        raise invalid("arguments must be an object")
    try:
        jsonschema.validate(args, event_type.input_schema())
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path) or "arguments"
        raise invalid(f"arguments do not match the inputSchema at {where}: {exc.message}") from None
    withheld = privacy.parse_withhold(args.get("withhold"))
    return Subscription(event_type=event_type, arguments=args, withheld=withheld)


def require_read(caller: Caller | None) -> Caller:
    if caller is None:
        raise forbidden("an authenticated token is required")
    if not security.can_read(list(caller.scopes)):
        raise forbidden("the token needs the read scope")
    return caller


def _max_age(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise invalid("maxAgeMs must be a non-negative integer")
    return value


# -- poll ----------------------------------------------------------------------


def poll(
    session: Session,
    caller: Caller | None,
    *,
    name: Any,
    arguments: Any,
    cursor: Any,
    max_age_ms: Any = None,
    max_events: Any = None,
) -> dict[str, Any]:
    """One ``events/poll``: the next matching events after ``cursor``."""
    require_read(caller)
    sub = resolve(name, arguments)
    age = _max_age(max_age_ms)
    if max_events is None:
        limit = DEFAULT_MAX_EVENTS
    elif isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 1:
        raise invalid("maxEvents must be a positive integer")
    else:
        limit = min(max_events, MAX_EVENTS)
    base: dict[str, Any] = {"truncated": False, "hasMore": False, "nextPollMs": NEXT_POLL_MS}
    if cursor is None:
        return {"events": [], "cursor": encode_cursor(head(session)), **base}
    start, truncated = resume_from(session, sub.event_type.name, decode_cursor(cursor), age)
    until = barrier(session)
    rows = _scan(session, sub.event_type.name, start, until)
    events: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    key = _KeyCheck(session)
    position = start
    has_more = len(rows) == SCAN_LIMIT
    for index, (event, raw) in enumerate(rows):
        try:
            _open(event, raw)
            data = sub.matches(session, event)
        except Exception as exc:
            if not _undecryptable(exc):
                raise
            if not key.ok():
                # This process's key is wrong, not the event: hold. The
                # cursor stays before the event and nothing is skipped; a
                # process with the right key serves it (#757).
                has_more = False
                break
            # Passed, and named: the agent sees which event it missed and
            # gets a cursor that reads it again, never its payload (#757).
            log.warning("event.unreadable", event_id=str(event.id), step="poll")
            again = encode_cursor(_before((event.at, event.id)))
            skipped.append({**unreadable_entry(event), "cursor": again})
            position = (event.at, event.id)
        else:
            position = (event.at, event.id)
            if data is None:
                continue
            events.append(
                {
                    "eventId": str(event.id),
                    "name": event.type,
                    "timestamp": _iso(event.at),
                    "data": event_catalog.disclose(
                        sub.event_type, _public_data(session, event, data), sub.withheld
                    ),
                }
            )
        # A skipped entry takes a place in the answer like an event.
        if len(events) + len(skipped) == limit:
            has_more = has_more or index < len(rows) - 1
            break
    else:
        if not has_more:
            # Every final event after the start was examined: move to the
            # barrier so a quiet stream's cursor keeps up with time.
            position = max(position, (until, ZERO_ID))
    result: dict[str, Any] = {
        "events": events,
        "cursor": encode_cursor(position),
        "truncated": truncated or bool(skipped),
        "hasMore": has_more,
        "nextPollMs": NEXT_POLL_MS,
    }
    if skipped:
        result["skipped"] = skipped
    return result


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


# -- the callback allowlist ------------------------------------------------------


def allowed_origins() -> tuple[str, ...]:
    raw = appsettings.effective().event_callback_origins
    try:
        return network.parse_callback_origins(raw)
    except ValueError:
        log.warning("event_callback_origins.invalid")  # never the values
        return ()


# -- secrets and signatures ----------------------------------------------------


def parse_secret(secret: Any) -> bytes:
    """A Standard Webhooks symmetric secret: ``whsec_`` + base64 of 24 to 64
    bytes. Returns the key bytes; anything else is InvalidParams."""
    if not isinstance(secret, str) or not secret.startswith(SECRET_PREFIX):
        raise invalid("delivery.secret must be whsec_ followed by base64")
    try:
        key = base64.b64decode(secret[len(SECRET_PREFIX) :], validate=True)
    except (binascii.Error, ValueError):
        raise invalid("delivery.secret must be whsec_ followed by base64") from None
    if not 24 <= len(key) <= 64:
        raise invalid("delivery.secret must encode 24 to 64 bytes")
    return key


def sign(keys: list[bytes], message_id: str, timestamp: int, body: bytes) -> str:
    """The ``webhook-signature`` header: one ``v1,`` signature per key
    (two during a secret rotation), space-separated."""
    signed = f"{message_id}.{timestamp}.".encode() + body
    return " ".join(
        "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        for key in keys
    )


def _keys(sub: EventSubscription, now: datetime) -> list[bytes]:
    keys = [parse_secret(crypto.decrypt(sub.secret_enc))]
    if (
        sub.previous_secret_enc is not None
        and sub.previous_secret_until is not None
        and sub.previous_secret_until > now
    ):
        keys.append(parse_secret(crypto.decrypt(sub.previous_secret_enc)))
    return keys


def body_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()


def http_client() -> httpx.AsyncClient:
    """The client every callback request goes through: no redirects, 5-second
    connect, read, write and pool timeouts. ``post`` adds an overall limit and
    caps what it reads back. Tests replace this function to reach a local
    receiver."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(HTTP_TIMEOUT_SECONDS), follow_redirects=False, trust_env=True
    )


class CallbackFailure(Exception):
    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class Reply:
    """What a callback answered: its status and at most MAX_RESPONSE_BYTES
    of its body (never logged, never returned to a client)."""

    status_code: int
    content: bytes

    def json(self) -> Any:
        return json.loads(self.content)


def _category(exc: BaseException) -> str:
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return "tls_error"
        cause = cause.__cause__ or cause.__context__
    if "ssl" in str(exc).lower() or "certificate" in str(exc).lower():
        return "tls_error"
    return "connection_refused"


async def _send(url: str, body: bytes, headers: dict[str, str]) -> Reply:
    """One POST under an overall deadline (REQUEST_DEADLINE_SECONDS, however
    slowly the endpoint trickles headers or body, or its name resolves),
    reading at most MAX_RESPONSE_BYTES of the answer."""
    async with (
        asyncio.timeout(REQUEST_DEADLINE_SECONDS),
        http_client() as client,
        client.stream("POST", url, content=body, headers=headers) as response,
    ):
        content = b""
        async for chunk in response.aiter_bytes():
            content += chunk
            if len(content) >= MAX_RESPONSE_BYTES:
                content = content[:MAX_RESPONSE_BYTES]
                break
        return Reply(response.status_code, content)


class _DetachedExecutor(ThreadPoolExecutor):
    """The executor a callback request's event loop resolves names on.
    ``asyncio.run`` ends by waiting for its loop's executor threads, and a
    name lookup (``getaddrinfo``, in a thread) cannot be cancelled: with the
    default executor a resolver that hangs would hold the caller past
    REQUEST_DEADLINE_SECONDS, for as long as it hangs (#735). This one is
    never waited for: the lookup's thread ends on its own when the resolver
    gives up, and the request has already failed as a timeout."""

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        super().shutdown(wait=False, cancel_futures=cancel_futures)


def _request_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    loop.set_default_executor(_DetachedExecutor(thread_name_prefix="purser-callback-dns"))
    return loop


def post(
    url: str,
    *,
    handle: str,
    keys: list[bytes],
    message_id: str,
    payload: dict[str, Any],
) -> Reply:
    """POST one signed body. Raises CallbackFailure with a category for a
    transport failure, an overrun of the deadline, and a redirect (never
    followed)."""
    from purser import inert

    inert.refuse()  # a copy started inert calls out to no one (decision 200)
    body = body_bytes(payload)
    stamp = int(time.time())
    headers = {
        "Content-Type": "application/json",
        "webhook-id": message_id,
        "webhook-timestamp": str(stamp),
        "webhook-signature": sign(keys, message_id, stamp, body),
        "X-MCP-Subscription-Id": handle,
    }
    try:
        reply = asyncio.run(_send(url, body, headers), loop_factory=_request_loop)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise CallbackFailure(_category(exc)) from None
    if 300 <= reply.status_code < 400:
        raise CallbackFailure("http_4xx", reply.status_code)
    return reply


def _status_category(status: int) -> str:
    return "http_5xx" if status >= 500 else "http_4xx"


def verify_callback(url: str, handle: str, key: bytes) -> None:
    """The verification handshake: a signed challenge the endpoint must echo
    in a 2xx JSON body. Raises EventsError(CallbackEndpointError)."""
    challenge = secrets.token_urlsafe(32)
    message_id = f"msg_verification_{secrets.token_hex(12)}"
    try:
        response = post(
            url,
            handle=handle,
            keys=[key],
            message_id=message_id,
            payload={"type": "verification", "challenge": challenge},
        )
    except CallbackFailure as failure:
        raise callback_error(failure.reason) from None
    if not 200 <= response.status_code < 300:
        raise callback_error(_status_category(response.status_code))
    try:
        echoed = response.json().get("challenge")
    except (ValueError, AttributeError, UnicodeDecodeError):
        echoed = None
    if not isinstance(echoed, str) or not hmac.compare_digest(echoed.encode(), challenge.encode()):
        raise callback_error("challenge_failed")


def callback_error(reason: str) -> EventsError:
    return EventsError(CALLBACK_ENDPOINT_ERROR, "CallbackEndpointError", {"reason": reason})


# -- subscribe / unsubscribe -----------------------------------------------------


def derive_handle(token_id: uuid.UUID, url: str, name: str, canonical: str) -> str:
    """The protocol's subscription ``id``: deterministic over (principal,
    callback URL, event name, canonical arguments). A routing handle, not a
    capability: no method accepts it as input."""
    key = "\x1f".join((str(token_id), url, name, canonical))
    return "sub_" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _callback_key(token_id: uuid.UUID, url: str) -> str:
    return hashlib.sha256(f"{token_id}\x1f{url}".encode()).hexdigest()


def _delivery_url(delivery: Any, *, need_secret: bool) -> tuple[str, str, str | None]:
    if not isinstance(delivery, dict):
        raise invalid("delivery is required")
    mode = delivery.get("mode", "webhook")
    if mode != "webhook":
        raise EventsError(
            UNSUPPORTED, "Unsupported", {"feature": "deliveryMode", "value": str(mode)}
        )
    url = delivery.get("url")
    if not isinstance(url, str) or not url.strip():
        raise invalid("delivery.url is required")
    url = url.strip()
    origin = network.callback_origin(url)
    if origin is None:
        raise invalid("delivery.url must be an absolute https URL without credentials")
    secret = delivery.get("secret")
    if need_secret:
        parse_secret(secret)
    return url, origin, secret if isinstance(secret, str) else None


def _grant(ttl_ms: Any, ttl_given: bool) -> timedelta:
    """The lease granted: the suggestion clamped to [5 minutes, 7 days];
    the server default (24 hours) when none; never no expiry (a ``null``
    suggestion gets the longest finite lease)."""
    if not ttl_given:
        return DEFAULT_TTL
    if ttl_ms is None:
        return MAX_TTL
    if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int):
        raise invalid("ttlMs must be an integer or null")
    return min(max(timedelta(milliseconds=max(ttl_ms, 0)), MIN_TTL), MAX_TTL)


# Subscribe, renew and unsubscribe find a subscription by its handle, which
# is derived from the URL and the arguments the agent sends: the stored,
# encrypted copies of those are not read to find or end it (#757), so an
# agent can always end or replace a subscription whose row does not decrypt.
_IDENTITY_ONLY = (defer(EventSubscription.url), defer(EventSubscription.arguments))


@contextmanager
def _locked(session: Session, handle: str) -> Iterator[None]:
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": handle})
    yield


def _live(sub: EventSubscription | None, now: datetime) -> bool:
    return sub is not None and sub.status == "active" and sub.expires_at > now


def watermark(session: Session, sub: EventSubscription) -> Position:
    """The safe-to-persist cursor: no later than just before the oldest event
    still awaiting delivery, else the fan-out position."""
    pending = session.execute(
        select(Event.at, Event.id)
        .join(WebhookDelivery, WebhookDelivery.event_id == Event.id)
        .where(
            WebhookDelivery.event_subscription_id == sub.id,
            WebhookDelivery.status == "pending",
        )
        .order_by(Event.at, Event.id)
        .limit(1)
    ).first()
    position: Position = (sub.cursor_at, sub.cursor_id)
    if pending is not None:
        position = min(position, _before((pending.at, pending.id)))
    return position


SKIPPED_SHOWN = 10  # passed events a renewal names, newest first


def delivery_status(session: Session, sub: EventSubscription) -> dict[str, Any]:
    """Purser suspends a subscription only while the delivery job cannot read
    its row (``unreadable_since``, #735): then ``active`` is false and
    ``heldSince`` says since when (#757). Otherwise each event is retried on
    its own, then abandoned, and a failing endpoint shows in ``lastError``
    and ``failedSince``. ``skippedEvents`` names the events, newest first,
    that were passed because they could not be read (#757), while the
    delivery log still holds them."""
    status: dict[str, Any] = {
        "active": sub.unreadable_since is None,
        "lastDeliveryAt": _iso(sub.last_delivery_at) if sub.last_delivery_at else None,
        "lastError": sub.last_error,
    }
    if sub.failed_since is not None:
        status["failedSince"] = _iso(sub.failed_since)
    if sub.unreadable_since is not None:
        status["heldSince"] = _iso(sub.unreadable_since)
    skipped = session.execute(
        select(Event.id, Event.type, Event.at)
        .join(WebhookDelivery, WebhookDelivery.event_id == Event.id)
        .where(
            WebhookDelivery.event_subscription_id == sub.id,
            WebhookDelivery.status == "failed",
            WebhookDelivery.unreadable_since.is_not(None),  # the partial index
            WebhookDelivery.skipped_at.is_not(None),
        )
        .order_by(Event.at.desc(), Event.id.desc())
        .limit(SKIPPED_SHOWN)
    ).all()
    if skipped:
        status["skippedEvents"] = [
            {
                "eventId": str(row.id),
                "name": row.type,
                "timestamp": _iso(row.at),
                "reason": "unreadable",
            }
            for row in skipped
        ]
    return status


@dataclass(frozen=True)
class SubscribeRequest:
    name: Any
    arguments: Any
    delivery: Any
    cursor: Any = None
    max_age_ms: Any = None
    ttl_ms: Any = None
    ttl_given: bool = False


# -- handshake admission (#740) ----------------------------------------------


def handshake_limited(reason: str, **data: Any) -> EventsError:
    return EventsError(RESOURCE_EXHAUSTED, "ResourceExhausted", {"limit": reason, **data})


class HandshakeGuard:
    """Admits verification handshakes per token: at most
    HANDSHAKES_PER_WINDOW started in any HANDSHAKE_WINDOW_SECONDS, and one in
    flight at a time. Every admitted handshake counts, failed or not, so a
    token cannot have Purser POST to an allowed origin without limit by
    varying the URL. A refused one sends nothing.

    The holder keeps the slot until its subscription is written, so a
    parallel subscribe to the same URL (a client subscribing to several
    event types at once) waits for it and then finds the URL verified,
    instead of being refused or sending a second challenge.

    State is in memory, per process, like the sign-in throttle (decision
    59): handshakes run only in the process that serves MCP, a restart
    clears it, and each API replica (the Helm chart with a separate worker)
    keeps its own count, so N replicas admit up to N times the rate."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._started: dict[uuid.UUID, deque[float]] = {}
        # token -> (the callback key in flight, set when its holder is done)
        self._busy: dict[uuid.UUID, tuple[str, threading.Event]] = {}

    def claim(self, token_id: uuid.UUID, callback_key: str) -> threading.Event | None:
        """None when the caller now holds the token's slot (it must call
        ``release``). An Event when the same token is already verifying the
        same URL: wait for it, then look again. Raises ResourceExhausted when
        the token is verifying another URL (``handshake_in_flight``) or has
        used up its window (``handshakes``), both with ``retryAfterMs``."""
        with self._lock:
            now = self.clock()
            busy = self._busy.get(token_id)
            if busy is not None:
                if busy[0] == callback_key:
                    return busy[1]
                raise handshake_limited(
                    "handshake_in_flight",
                    max=1,
                    retryAfterMs=int(REQUEST_DEADLINE_SECONDS * 1000),
                )
            started = self._started.setdefault(token_id, deque())
            while started and started[0] <= now - HANDSHAKE_WINDOW_SECONDS:
                started.popleft()
            if len(started) >= HANDSHAKES_PER_WINDOW:
                wait = started[0] + HANDSHAKE_WINDOW_SECONDS - now
                raise handshake_limited(
                    "handshakes",
                    max=HANDSHAKES_PER_WINDOW,
                    windowMs=int(HANDSHAKE_WINDOW_SECONDS * 1000),
                    retryAfterMs=max(math.ceil(wait * 1000), 1),
                )
            started.append(now)
            self._busy[token_id] = (callback_key, threading.Event())
            return None

    def release(self, token_id: uuid.UUID) -> None:
        with self._lock:
            busy = self._busy.pop(token_id, None)
        if busy is not None:
            busy[1].set()

    @contextmanager
    def admit(self, token_id: uuid.UUID, callback_key: str = "") -> Iterator[None]:
        """Hold the token's slot for the block; raises ResourceExhausted
        when it is taken (whatever the URL) or the window is used up."""
        if self.claim(token_id, callback_key) is not None:
            raise handshake_limited(
                "handshake_in_flight", max=1, retryAfterMs=int(REQUEST_DEADLINE_SECONDS * 1000)
            )
        try:
            yield
        finally:
            self.release(token_id)


def handshake_busy() -> EventsError:
    """A wait for the same token's handshake to the same URL ran out."""
    return handshake_limited(
        "handshake_in_flight", max=1, retryAfterMs=int(REQUEST_DEADLINE_SECONDS * 1000)
    )


HANDSHAKES = HandshakeGuard()


# -- subscribe ---------------------------------------------------------------


@dataclass(frozen=True)
class SubscribePlan:
    """A validated subscribe request and what the read step found; between
    the steps no database transaction is open. ``needs_handshake`` is
    True when the callback has to be verified before the write."""

    caller: Caller
    subscription: Subscription
    url: str
    origin: str
    secret: str
    key: bytes
    max_age_ms: int | None
    lease: timedelta
    cursor: Position | None
    handle: str
    callback_key: str
    needs_handshake: bool


def prepare_subscribe(
    sessions: Callable[[], Session], caller: Caller | None, request: SubscribeRequest
) -> SubscribePlan:
    """Step one of ``events/subscribe``: validate, check the allowlist and
    the subscription cap, and find whether a handshake is needed."""
    caller = require_read(caller)
    sub_args = resolve(request.name, request.arguments)
    url, origin, secret = _delivery_url(request.delivery, need_secret=True)
    assert secret is not None
    key = parse_secret(secret)
    age = _max_age(request.max_age_ms)
    lease = _grant(request.ttl_ms, request.ttl_given)
    cursor = decode_cursor(request.cursor) if request.cursor is not None else None
    if "webhook" not in sub_args.event_type.delivery:
        raise EventsError(
            UNSUPPORTED, "Unsupported", {"feature": "deliveryMode", "value": "webhook"}
        )
    if origin not in allowed_origins():
        # Kept for a person to allow with one click (#781, decision 159).
        # Nothing is sent to the origin, and it is not allowed by asking.
        from purser import event_callback_requests

        noted = event_callback_requests.note(sessions, caller.token_id, origin)
        raise forbidden(
            "callback origin not allowed",
            origin=origin,
            setting=network.CALLBACK_SETTING,
            **event_callback_requests.refusal(noted),
        )
    handle = derive_handle(caller.token_id, url, sub_args.event_type.name, sub_args.canonical)
    callback_key = _callback_key(caller.token_id, url)

    with sessions() as session:
        now = db_now(session)
        existing = session.execute(
            select(EventSubscription)
            .options(*_IDENTITY_ONLY)
            .where(EventSubscription.handle == handle)
        ).scalar_one_or_none()
        refresh = _live(existing, now)
        verified = refresh or _verified(session, callback_key, now)
        if not refresh:
            count = session.execute(
                select(func.count())
                .select_from(EventSubscription)
                .where(
                    EventSubscription.token_id == caller.token_id,
                    EventSubscription.status == "active",
                    EventSubscription.expires_at > now,
                )
            ).scalar_one()
            if count >= MAX_SUBSCRIPTIONS_PER_TOKEN:
                raise EventsError(
                    RESOURCE_EXHAUSTED,
                    "ResourceExhausted",
                    {"limit": "subscriptions", "max": MAX_SUBSCRIPTIONS_PER_TOKEN},
                )
    return SubscribePlan(
        caller=caller,
        subscription=sub_args,
        url=url,
        origin=origin,
        secret=secret,
        key=key,
        max_age_ms=age,
        lease=lease,
        cursor=cursor,
        handle=handle,
        callback_key=callback_key,
        needs_handshake=not verified,
    )


def _verified(session: Session, callback_key: str, now: datetime) -> bool:
    """Whether this token verified this URL within VERIFIED_FOR."""
    return (
        session.execute(
            select(EventSubscription.id)
            .where(
                EventSubscription.callback_key == callback_key,
                EventSubscription.verified_at > now - VERIFIED_FOR,
            )
            .limit(1)
        ).first()
        is not None
    )


def handshake(sessions: Callable[[], Session], plan: SubscribePlan) -> None:
    """Step two, when ``plan.needs_handshake``, with the token's slot held
    (``HANDSHAKES.claim``): look again whether the URL is verified now (a
    subscribe that held the slot before may just have done it), and send the
    verification POST only if it is not."""
    with sessions() as session:
        if _verified(session, plan.callback_key, db_now(session)):
            return
    verify_callback(plan.url, plan.handle, plan.key)


def finish_subscribe(sessions: Callable[[], Session], plan: SubscribePlan) -> dict[str, Any]:
    """Step three: create, revive or refresh the row under a per-handle lock."""
    caller, sub_args, secret, cursor = plan.caller, plan.subscription, plan.secret, plan.cursor
    with sessions() as session, _locked(session, plan.handle):
        now = db_now(session)
        sub = session.execute(
            select(EventSubscription)
            .options(*_IDENTITY_ONLY)
            .where(EventSubscription.handle == plan.handle)
        ).scalar_one_or_none()
        truncated = False
        # Bound to the credential the caller presented (#1330): a native
        # grant's row keeps its id across refreshes, and a subscription made
        # with a replaced token stops (``_token_reason``). Renewing it binds
        # it to the token renewing it.
        bound = caller.token_hash or session.get_one(ApiToken, caller.token_id).token_hash
        if _live(sub, now):
            assert sub is not None
            sub.token_hash = bound
            status = delivery_status(session, sub)
            repaired = _repair(session, sub, plan)
            rotated = "secret" in repaired or crypto.decrypt(sub.secret_enc) != secret
            if rotated and "secret" not in repaired:
                sub.previous_secret_enc = sub.secret_enc
                sub.previous_secret_until = now + SECRET_GRACE
                sub.secret_enc = crypto.encrypt(secret)
            sub.expires_at = now + plan.lease
            sub.refreshed_at = now
            action = "event_subscription.refresh"
            result_extra: dict[str, Any] = {"deliveryStatus": status}
            after: dict[str, Any] = {"expires_at": sub.expires_at.isoformat(), "rotated": rotated}
            if repaired:
                after["repaired"] = repaired
        else:
            if cursor is None:
                start = head(session)
            else:
                start, truncated = resume_from(
                    session, sub_args.event_type.name, cursor, plan.max_age_ms
                )
            fields = {
                "token_id": caller.token_id,
                "token_hash": bound,
                "event_name": sub_args.event_type.name,
                "arguments": sub_args.arguments,
                "url": plan.url,
                "origin": plan.origin,
                "callback_key": plan.callback_key,
                "secret_enc": crypto.encrypt(secret),
                "previous_secret_enc": None,
                "previous_secret_until": None,
                "cursor_at": start[0],
                "cursor_id": start[1],
                "verified_at": now,
                "expires_at": now + plan.lease,
                "status": "active",
                "ended_at": None,
                "end_reason": None,
                "last_error": None,
                "failed_since": None,
                "unreadable_since": None,
                "refreshed_at": now,
            }
            if sub is None:
                sub = EventSubscription(handle=plan.handle, **fields)
                session.add(sub)
            else:
                for name, value in fields.items():
                    setattr(sub, name, value)
            session.flush()
            action = "event_subscription.create"
            result_extra = {}
            after = {
                "event": sub_args.event_type.name,
                "arguments": sub_args.arguments,
                "origin": plan.origin,
                "expires_at": sub.expires_at.isoformat(),
                "replay": cursor is not None,
                "truncated": truncated,
            }
        audit.record(
            session,
            actor_token_id=caller.token_id,
            action=action,
            entity_type="event_subscription",
            entity_id=sub.id,
            after=after,
        )
        result = {
            "id": plan.handle,
            "refreshBefore": _iso(sub.expires_at),
            "cursor": encode_cursor(watermark(session, sub)),
            "truncated": truncated,
            **result_extra,
        }
        session.commit()
    return result


_URL_RAW = type_coerce(EventSubscription.__table__.c.url_enc, LargeBinary)
_ARGUMENTS_RAW = type_coerce(EventSubscription.__table__.c.arguments_enc, LargeBinary)


def _repair(session: Session, sub: EventSubscription, plan: SubscribePlan) -> list[str]:
    """A renewal rewrites the stored URL, arguments or secret that this
    process cannot decrypt, from the request (#757), and returns which. The
    handle the row was found by is derived from the same URL and arguments,
    so the values written are the ones stored; the secret is the agent's
    current one, with no previous secret kept (the old one cannot be read
    to sign with). A held subscription then reads again, and the next
    delivery cycle resumes it from its position.

    Only under a key that matches the database: a process whose key fails
    the canary would write values the other processes cannot read, so it
    refuses (an internal error) and changes nothing."""
    url_enc, arguments_enc = session.execute(
        select(_URL_RAW, _ARGUMENTS_RAW).where(EventSubscription.id == sub.id)
    ).one()
    stored = {"url": url_enc, "arguments": arguments_enc, "secret": sub.secret_enc}
    if sub.previous_secret_enc is not None:
        stored["previous_secret"] = sub.previous_secret_enc
    unreadable = []
    for name, value in stored.items():
        try:
            crypto.decrypt(bytes(value))
        except InvalidToken:
            unreadable.append(name)
    if not unreadable:
        return []
    if not key_matches_database(session):
        log.error("event_subscription.key_mismatch", step="subscribe")
        raise RuntimeError("this process's encryption key does not match the database")
    if "url" in unreadable:
        sub.url = plan.url
    if "arguments" in unreadable:
        sub.arguments = plan.subscription.arguments
    if "secret" in unreadable:
        sub.secret_enc = crypto.encrypt(plan.secret)
    if "secret" in unreadable or "previous_secret" in unreadable:
        sub.previous_secret_enc = None
        sub.previous_secret_until = None
    log.info("event_subscription.repaired", subscription=str(sub.id), columns=unreadable)
    return unreadable


def subscribe(
    sessions: Callable[[], Session], caller: Caller | None, request: SubscribeRequest
) -> dict[str, Any]:
    """``events/subscribe``: create, revive or refresh a webhook subscription.

    Three steps so no database transaction stays open across the
    verification POST: read what exists, verify the callback when needed
    (with the token's slot from ``HANDSHAKES``, held until the row is
    written), then write under a per-handle lock. A parallel subscribe by the
    same token to the same URL waits for that slot and looks again. The MCP
    layer runs the same loop itself, the handshake on its own limiter."""
    deadline = time.monotonic() + HANDSHAKE_WAIT_SECONDS
    while True:
        plan = prepare_subscribe(sessions, caller, request)
        if not plan.needs_handshake:
            return finish_subscribe(sessions, plan)
        token_id = plan.caller.token_id
        pending = HANDSHAKES.claim(token_id, plan.callback_key)
        if pending is not None:
            if not pending.wait(max(deadline - time.monotonic(), 0.0)):
                raise handshake_busy()
            continue  # look again: verified now, or this call verifies
        try:
            handshake(sessions, plan)
            return finish_subscribe(sessions, plan)
        finally:
            HANDSHAKES.release(token_id)


def unsubscribe(
    session: Session, caller: Caller | None, *, name: Any, arguments: Any, delivery: Any
) -> dict[str, Any]:
    """``events/unsubscribe``: end the subscription with the same key. A
    subscription that already ended answers an empty result again
    (idempotent); a key that never subscribed is NotFound."""
    caller = require_read(caller)
    sub_args = resolve(name, arguments)
    url, _, _ = _delivery_url(delivery, need_secret=False)
    handle = derive_handle(caller.token_id, url, sub_args.event_type.name, sub_args.canonical)
    with _locked(session, handle):
        sub = session.execute(
            select(EventSubscription)
            .options(*_IDENTITY_ONLY)
            .where(EventSubscription.handle == handle)
        ).scalar_one_or_none()
        if sub is None:
            raise not_found("subscription")
        if sub.status == "active":
            end(session, sub, reason="unsubscribed", actor_token_id=caller.token_id)
    return {}


def end(
    session: Session, sub: EventSubscription, *, reason: str, actor_token_id: uuid.UUID | None
) -> None:
    """End a subscription: no more deliveries, pending ones failed."""
    now = db_now(session)
    sub.status = "ended"
    sub.ended_at = now
    sub.end_reason = reason
    session.execute(
        update(WebhookDelivery)
        .where(
            WebhookDelivery.event_subscription_id == sub.id,
            WebhookDelivery.status == "pending",
        )
        .values(status="failed")
    )
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="event_subscription.end",
        entity_type="event_subscription",
        entity_id=sub.id,
        after={"reason": reason},
    )


def _forget(session: Session, sub_id: uuid.UUID) -> None:
    """Drop a subscription the session failed to load, so nothing touches it
    again in this pass."""
    for obj in list(session.identity_map.values()):
        if isinstance(obj, EventSubscription) and obj.__dict__.get("id") == sub_id:
            session.expunge(obj)


def _undecryptable(exc: BaseException) -> bool:
    """Whether ``exc`` is a stored value this process's key does not open
    (or a key it cannot use at all)."""
    kinds = (InvalidToken, crypto.EncryptionKeyMissing, crypto.EncryptionKeyInvalid)
    cause: BaseException | None = exc
    for _ in range(8):  # an explicit ``raise ... from`` chain, bounded
        if cause is None:
            return False
        if isinstance(cause, kinds):
            return True
        cause = cause.__cause__
    return False


def key_matches_database(session: Session) -> bool:
    """Whether this process's encryption key opens the database's canary, the
    check every start makes (``crypto.verify_canary``). False when
    ``purser admin rotate-key`` ran while this process still holds only the
    old key: then a value it cannot decrypt says nothing about the row."""
    try:
        crypto.verify_canary(session.connection())
    except (
        crypto.EncryptionKeyMismatch,
        crypto.EncryptionKeyMissing,
        crypto.EncryptionKeyInvalid,
        InvalidToken,
    ):
        return False
    return True


class _KeyCheck:
    """``key_matches_database``, asked at most once per pass and only when a
    decryption failure needs the answer."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._ok: bool | None = None

    def ok(self) -> bool:
        if self._ok is None:
            self._ok = key_matches_database(self._session)
            if not self._ok:
                log.error(
                    "event_subscription.key_mismatch",
                    detail="PURSER_ENCRYPTION_KEY in this process does not open the database "
                    "(a key rotation it was not restarted for?). Event subscriptions are "
                    "held, none is ended; restart every Purser process with the current key.",
                )
        return self._ok


def _contained(session: Session, exc: DBAPIError) -> bool:
    """Whether a database error stayed inside the savepoint it happened in:
    the connection is alive and the transaction around it still usable.
    Then the error belongs to one subscription and the pass goes on to the
    next (#735); otherwise the whole step fails and the next cycle retries."""
    return not exc.connection_invalidated and session.is_active


def _note_database_error(session: Session, sub_id: uuid.UUID, exc: DBAPIError, step: str) -> None:
    """A database error that stayed with one subscription leaves more than a
    log line (#735): ``last_error`` becomes INTERNAL_ERROR and ``failed_since``
    is set if it was not, by column (the row may be what cannot be handled),
    with one audit row when it first happens, not one per cycle. Fan-out
    clears both on its first success after it (``fan_out``). The
    subscription is not ended: the next cycle tries again from the same
    position, and a renewal's ``deliveryStatus`` shows the agent the fault."""
    _forget(session, sub_id)
    session.info.setdefault(_NOTED, set()).add(sub_id)
    log.warning(
        "event_subscription.database_error",
        subscription=str(sub_id),
        step=step,
        error=type(exc).__name__,
    )
    try:
        with session.begin_nested():
            first = session.execute(
                update(EventSubscription)
                .where(
                    EventSubscription.id == sub_id,
                    EventSubscription.status == "active",
                    EventSubscription.last_error.is_distinct_from(INTERNAL_ERROR),
                )
                .values(
                    last_error=INTERNAL_ERROR,
                    failed_since=func.coalesce(EventSubscription.failed_since, func.now()),
                )
                .returning(EventSubscription.id)
            ).first()
            if first is not None:
                audit.record(
                    session,
                    actor_token_id=None,
                    action="event_subscription.internal_error",
                    entity_type="event_subscription",
                    entity_id=sub_id,
                    after={"step": step, "error": type(exc).__name__},
                )
    except DBAPIError as again:
        if not _contained(session, again):
            raise
        log.warning(
            "event_subscription.database_error_not_recorded",
            subscription=str(sub_id),
            error=type(again).__name__,
        )


def _hold_unreadable(
    session: Session, sub_id: uuid.UUID, exc: Exception, now: datetime, key: _KeyCheck
) -> None:
    """What the sweep does with a subscription it could not read or judge
    (#735): hold it and try again every cycle, and end it as ``faulted``
    only once that has lasted UNREADABLE_GRACE.

    - A decryption failure while this process's own key fails the canary
      (``key``) is the process's fault, not the row's: nothing is marked or
      ended, however long it lasts.
    - Otherwise the first failure stamps ``unreadable_since`` (one audit row);
      while it is set nothing is fanned out or sent for the subscription and
      its waiting deliveries wait. A later cycle that reads the row clears
      the stamp (``sweep``).
    - Still unreadable UNREADABLE_GRACE after the stamp: ``faulted``."""
    _forget(session, sub_id)
    if _undecryptable(exc) and not key.ok():
        return
    with session.begin_nested():
        row = session.execute(
            select(EventSubscription.unreadable_since)
            .where(EventSubscription.id == sub_id, EventSubscription.status == "active")
            .with_for_update()
        ).first()
        if row is None:
            return
        since: datetime | None = row.unreadable_since
        if since is None:
            session.execute(
                update(EventSubscription)
                .where(EventSubscription.id == sub_id)
                .values(unreadable_since=now)
            )
            retry_until = (now + UNREADABLE_GRACE).isoformat()
            audit.record(
                session,
                actor_token_id=None,
                action="event_subscription.unreadable",
                entity_type="event_subscription",
                entity_id=sub_id,
                after={"error": type(exc).__name__, "retry_until": retry_until},
            )
            log.warning(
                "event_subscription.unreadable",
                subscription=str(sub_id),
                error=type(exc).__name__,
                retry_until=retry_until,
            )
            return
        if now < since + UNREADABLE_GRACE:
            return
    log.warning("event_subscription.faulted", subscription=str(sub_id), error=type(exc).__name__)
    _end_unreadable(session, sub_id)


def _end_unreadable(
    session: Session,
    sub_id: uuid.UUID,
    *,
    reason: str = "faulted",
    actor_token_id: uuid.UUID | None = None,
) -> bool:
    """End a subscription whose stored row cannot be read (its URL, arguments
    or secret no longer decrypt), without loading it through the ORM.
    Returns whether a live subscription was ended."""
    _forget(session, sub_id)
    with session.begin_nested():
        ended = session.execute(
            update(EventSubscription)
            .where(EventSubscription.id == sub_id, EventSubscription.status == "active")
            .values(status="ended", ended_at=func.now(), end_reason=reason)
            .returning(EventSubscription.id)
        ).first()
        if ended is None:
            return False
        session.execute(
            update(WebhookDelivery)
            .where(
                WebhookDelivery.event_subscription_id == sub_id,
                WebhookDelivery.status == "pending",
            )
            .values(status="failed")
        )
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="event_subscription.end",
            entity_type="event_subscription",
            entity_id=sub_id,
            after={"reason": reason},
        )
    return True


def _forbidden_error(reason: str) -> dict[str, Any]:
    return {"code": FORBIDDEN, "message": "Forbidden", "data": {"reason": reason}}


def send_terminated(sub: EventSubscription, error: dict[str, Any], now: datetime) -> None:
    """Best effort, one attempt: tell the receiver its subscription ended,
    only while its origin is still allowed. Never raises."""
    try:
        if sub.origin not in allowed_origins():
            return
        post(
            sub.url,
            handle=sub.handle,
            keys=_keys(sub, now),
            message_id=f"msg_terminated_{secrets.token_hex(12)}",
            payload={"type": "terminated", "error": error},
        )
    except Exception as exc:  # the subscription is ended either way
        log.info("event_subscription.terminated_not_delivered", error=type(exc).__name__)


# -- admin -----------------------------------------------------------------------


def list_for_admin(session: Session, *, include_ended: bool = False) -> list[dict[str, Any]]:
    stmt = (
        select(EventSubscription, ApiToken.name)
        .options(defer(EventSubscription.arguments), defer(EventSubscription.url))
        .join(ApiToken, ApiToken.id == EventSubscription.token_id)
        .order_by(EventSubscription.created_at.desc())
    )
    if not include_ended:
        stmt = stmt.where(EventSubscription.status == "active")
    # Events that could not be read (#757), per subscription: waiting to be
    # tried again, and passed after the bound. Counts only, never which.
    # Skipped means passed by ``count_unreadable_attempt`` (``skipped_at``,
    # with its audit row), never a row failed for another reason.
    waiting = (WebhookDelivery.status == "pending").label("waiting")
    skipped = (
        (WebhookDelivery.status == "failed") & WebhookDelivery.skipped_at.is_not(None)
    ).label("skipped")
    unreadable: dict[tuple[uuid.UUID, str], int] = {}
    for row in session.execute(
        select(
            WebhookDelivery.event_subscription_id.label("sub_id"),
            waiting,
            skipped,
            func.count().label("n"),
        )
        .where(
            WebhookDelivery.event_subscription_id.is_not(None),
            WebhookDelivery.unreadable_since.is_not(None),
        )
        .group_by(WebhookDelivery.event_subscription_id, waiting, skipped)
    ).all():
        if row.waiting:
            unreadable[(row.sub_id, "pending")] = row.n
        elif row.skipped:
            unreadable[(row.sub_id, "failed")] = row.n
    out = []
    for sub, token_name in session.execute(stmt).all():
        try:
            arguments = dict(sub.arguments)
        except Exception:  # an unreadable row still lists, so it can be ended
            arguments = {}
        out.append(
            {
                "id": sub.id,
                "handle": sub.handle,
                "event": sub.event_name,
                "arguments": arguments,
                "origin": sub.origin,
                "token_id": sub.token_id,
                "token_name": token_name,
                "status": sub.status,
                "end_reason": sub.end_reason,
                "created_at": sub.created_at,
                "expires_at": sub.expires_at,
                "last_delivery_at": sub.last_delivery_at,
                "last_error": sub.last_error,
                "failed_since": sub.failed_since,
                "held_since": sub.unreadable_since,
                "events_unreadable": unreadable.get((sub.id, "pending"), 0),
                "events_skipped": unreadable.get((sub.id, "failed"), 0),
            }
        )
    return out


def remove(session: Session, subscription_id: uuid.UUID, *, actor_token_id: uuid.UUID) -> bool:
    """An admin ends a subscription. Returns False when it is unknown or
    already ended. The receiver is told only while its origin is allowed. A
    row that cannot be read (one the delivery job is holding, #735) is ended
    all the same, without a notice: its URL and secret are what cannot be
    read."""
    try:
        sub = session.get(EventSubscription, subscription_id)
    except Exception as exc:
        if not _undecryptable(exc):
            raise
        session.rollback()
        ended = _end_unreadable(
            session, subscription_id, reason="removed", actor_token_id=actor_token_id
        )
        session.commit()
        return ended
    if sub is None or sub.status != "active":
        return False
    now = db_now(session)
    end(session, sub, reason="removed", actor_token_id=actor_token_id)
    session.commit()
    send_terminated(sub, _forbidden_error("removed by an admin"), now)
    return True


# -- the delivery pass -------------------------------------------------------------
#
# Runs after the admin webhooks' own fan-out and delivery have committed
# (webhooks.run_cycle), with its own limits, so an agent's subscriptions can
# neither delay nor undo them: every step below catches its failures, records
# them on the subscription or delivery row concerned, and moves on.


def _token_reason(session: Session, sub: EventSubscription, now: datetime) -> str | None:
    """Why the owning token can no longer receive this subscription, or None.
    The same liveness rule as ``authenticate_token``: absolute expiry, and a
    session's inactivity window (#740); and the token must still be the one
    the subscription was made with (a native grant's refresh replaces it in
    place, #1330)."""
    token = session.get(ApiToken, sub.token_id)
    if token is None or not admin_service.token_is_live(token, now):
        return "revoked"
    if token.token_hash != sub.token_hash:
        return "token_rotated"
    if not security.can_read(list(token.scopes)):
        return "revoked"
    return None


def _retired_error(sub: EventSubscription) -> dict[str, Any] | None:
    """The terminated error when the subscription no longer matches the
    catalog (its event type was removed, or its stored arguments no longer
    satisfy the type's inputSchema), else None."""
    if event_catalog.get(sub.event_name) is None:
        return {"code": NOT_FOUND, "message": "NotFound", "data": {"kind": "event"}}
    try:
        resolve(sub.event_name, sub.arguments)
    except (EventsError, privacy.DisclosureError):
        return {
            "code": UNSUPPORTED,
            "message": "Unsupported",
            "data": {"feature": "inputSchema", "reason": "schema_changed"},
        }
    return None


def _ending(
    session: Session, sub: EventSubscription, now: datetime, allowed: set[str]
) -> tuple[str, dict[str, Any] | None] | None:
    """(reason, terminated error or None) when the subscription must end."""
    if sub.expires_at <= now:
        return "expired", None
    token_reason = _token_reason(session, sub, now)
    if token_reason == "token_rotated":
        # A native grant refreshed its access token in place: the client
        # subscribes again with its new token (#1330).
        return "token_rotated", _forbidden_error("access token replaced")
    if token_reason is not None:
        return "revoked", _forbidden_error("access revoked")
    if sub.origin not in allowed:
        return "destination_not_allowed", None
    retired = _retired_error(sub)
    if retired is not None:
        return "retired", retired
    return None


def sweep(session: Session) -> list[tuple[EventSubscription, dict[str, Any]]]:
    """End what can no longer deliver: lapsed leases (silently), revoked or
    expired tokens, destinations off the allowlist and subscriptions the
    catalog no longer serves. Each subscription is judged in its own
    savepoint, and a failure stays with it: a database error skips it for
    this pass and shows on the row (``_note_database_error``), and a row that
    cannot be read or judged (its URL, arguments
    or secret do not decrypt, or judging raised) is held and retried, ending
    as ``faulted`` only after UNREADABLE_GRACE (``_hold_unreadable``).
    Returns the ones whose receiver gets a ``terminated`` envelope (after
    commit)."""
    now = db_now(session)
    allowed = set(allowed_origins())
    key = _KeyCheck(session)
    session.info[_NOTED] = set()  # a pass starts here
    notify: list[tuple[EventSubscription, dict[str, Any]]] = []
    ids = (
        session.execute(select(EventSubscription.id).where(EventSubscription.status == "active"))
        .scalars()
        .all()
    )
    for sub_id in ids:
        notice: tuple[EventSubscription, dict[str, Any]] | None = None
        try:
            with session.begin_nested():
                sub = session.get(EventSubscription, sub_id)
                if sub is None:
                    continue
                ending = _ending(session, sub, now, allowed)
                if ending is not None:
                    end(session, sub, reason=ending[0], actor_token_id=None)
                    if ending[1] is not None:
                        notice = (sub, ending[1])
                else:
                    _keys(sub, now)  # the signing secrets have to read too
                    if sub.unreadable_since is not None:
                        _readable_again(session, sub)
            # Only once the savepoint is released: a subscription whose
            # ending did not hold must not get a terminated notice.
            if notice is not None:
                notify.append(notice)
        except DBAPIError as exc:
            if not _contained(session, exc):
                raise
            # Its own savepoint is rolled back; judged again next pass.
            _note_database_error(session, sub_id, exc, "sweep")
        except SQLAlchemyError:
            raise  # the session's trouble, not this row's
        except Exception as exc:
            _hold_unreadable(session, sub_id, exc, now, key)
    return notify


def _readable_again(session: Session, sub: EventSubscription) -> None:
    """A held subscription read and judged fine: delivery resumes."""
    since = sub.unreadable_since
    sub.unreadable_since = None
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="event_subscription.readable",
        entity_type="event_subscription",
        entity_id=sub.id,
        after={"unreadable_since": since.isoformat() if since else None},
    )
    log.info("event_subscription.readable", subscription=str(sub.id))


def _pending(session: Session, sub_id: uuid.UUID) -> int:
    count: int = session.execute(
        select(func.count())
        .select_from(WebhookDelivery)
        .where(
            WebhookDelivery.event_subscription_id == sub_id,
            WebhookDelivery.status == "pending",
        )
    ).scalar_one()
    return count


def _enqueue(
    session: Session,
    sub_id: uuid.UUID,
    event_id: uuid.UUID,
    *,
    status: str,
    match_pending: bool = False,
) -> bool:
    """One delivery row. An existing row for the same event (a resubscribe
    replaying events an earlier lease already had) starts over as pending,
    so a replay is never swallowed by the unique key, and takes this
    queueing's time as its ``created_at``, like a row inserted now: the
    rows of one replay then share their timestamps whether they were reset
    or (their old row pruned) inserted, and go out in event order. A
    ``failed`` row (an event whose payload could not be built) is only ever
    inserted: it never rewrites a row that is there, which may record a real
    delivery (#735). ``match_pending`` queues an event whose payload could
    not be read yet, before the subscription's filters were applied (#757):
    the delivery applies them once it reads. Such a row rewrites only a
    ``failed`` row, never a ``delivered`` one: a replay over an event the
    agent already received that has since become unreadable leaves the
    record of that delivery as it is (it could not be sent again)."""
    insert = pg_insert(WebhookDelivery).values(
        event_subscription_id=sub_id,
        event_id=event_id,
        status=status,
        match_pending=match_pending,
    )
    target: dict[str, Any] = {
        "index_elements": ["event_subscription_id", "event_id"],
        "index_where": text("event_subscription_id IS NOT NULL"),
    }
    if status == "pending":
        insert = insert.on_conflict_do_update(
            **target,
            set_={
                "status": status,
                "attempts": 0,
                "created_at": func.now(),
                "next_attempt_at": func.now(),
                "last_attempt_at": None,
                "response_status": None,
                "unreadable_since": None,
                "skipped_at": None,
                "match_pending": match_pending,
            },
            where=(
                WebhookDelivery.status == "failed"
                if match_pending
                else WebhookDelivery.status != "pending"
            ),
        )
    else:
        insert = insert.on_conflict_do_nothing(**target)
    inserted = session.execute(insert.returning(WebhookDelivery.id)).first()
    return inserted is not None


def _fan_out_one(
    session: Session, sub: EventSubscription, until: datetime, room: int, key: _KeyCheck
) -> int:
    """Enqueue at most ``room`` deliveries for one subscription and move its
    position past what it examined. Each event is opened and judged in its
    own savepoint, so one that fails holds up nothing behind it:

    - an event whose payload cannot be built is recorded as a failed
      delivery (never sent) and passed;
    - an event that does not decrypt (its payload, or a row its payload
      reads) under a key that matches the database is queued with its
      filters still to apply (``match_pending``, #757): the delivery retries
      it and passes it only after the bound, with an audit row;
    - while this process's own key fails the canary, the subscription stops
      before that event and nothing is queued or passed for it."""
    sub_args = resolve(sub.event_name, sub.arguments)
    start: Position = (sub.cursor_at, sub.cursor_id)
    rows = _scan(session, sub.event_name, start, until)
    created = 0
    position = start
    stopped = False
    for event, raw in rows:
        if created >= room:
            stopped = True
            break
        try:
            with session.begin_nested():
                _open(event, raw)
                matched = sub_args.matches(session, event) is not None
        except DBAPIError:
            raise
        except Exception as exc:
            if _undecryptable(exc):
                if not key.ok():
                    stopped = True  # held at this event: the process's key is wrong
                    break
                log.warning("event.unreadable", event_id=str(event.id), step="fan_out")
                if _enqueue(session, sub.id, event.id, status="pending", match_pending=True):
                    created += 1
                position = (event.at, event.id)
                continue
            log.warning(
                "event_delivery.unbuildable", subscription=sub.handle, error=type(exc).__name__
            )
            _enqueue(session, sub.id, event.id, status="failed")
            position = (event.at, event.id)
            continue
        if matched and _enqueue(session, sub.id, event.id, status="pending"):
            created += 1
        position = (event.at, event.id)
    if not stopped and len(rows) < SCAN_LIMIT:
        position = max(position, (until, ZERO_ID))
    sub.cursor_at, sub.cursor_id = position
    return created


def _pending_by_token(session: Session) -> dict[uuid.UUID, int]:
    rows = session.execute(
        select(EventSubscription.token_id, func.count())
        .join(WebhookDelivery, WebhookDelivery.event_subscription_id == EventSubscription.id)
        .where(WebhookDelivery.status == "pending")
        .group_by(EventSubscription.token_id)
    ).all()
    return {token_id: count for token_id, count in rows}


def fan_out(session: Session) -> int:
    """Create pending deliveries for the matching events past each live
    subscription's position, a fair share per token and then per
    subscription (#740). Each token gets at most FANOUT_PER_TOKEN new
    deliveries per pass, and none while MAX_PENDING_PER_TOKEN of its
    deliveries wait; within a token each subscription gets an equal share of
    what is left (at most FANOUT_PER_SUBSCRIPTION, none while
    MAX_PENDING_PER_SUBSCRIPTION of its own wait), taken most caught-up
    first so a share one does not need passes to those further behind. A
    cap only delays: a subscription's position stops before the first event
    it did not queue, so the next pass resumes there and nothing is skipped.
    A subscription that fails here, a database error included (#735), is
    left where it was (its own savepoint) and the rest proceed; a database
    error shows on its row until a later fan-out of it succeeds
    (``_note_database_error``). One the sweep is holding as unreadable is not
    touched."""
    created = 0
    until = barrier(session)
    key = _KeyCheck(session)
    pending = _pending_by_token(session)
    live = session.execute(
        select(EventSubscription.id, EventSubscription.token_id)
        .where(
            EventSubscription.status == "active",
            EventSubscription.unreadable_since.is_(None),
        )
        .order_by(
            EventSubscription.token_id,
            EventSubscription.cursor_at.desc(),
            EventSubscription.cursor_id.desc(),
        )
    ).all()
    by_token: dict[uuid.UUID, list[uuid.UUID]] = {}
    for sub_id, token_id in live:
        by_token.setdefault(token_id, []).append(sub_id)
    for token_id, sub_ids in by_token.items():
        left = min(FANOUT_PER_TOKEN, MAX_PENDING_PER_TOKEN - pending.get(token_id, 0))
        for index, sub_id in enumerate(sub_ids):
            if left <= 0:
                break
            share = -(-left // (len(sub_ids) - index))  # ceiling: nothing left unused
            room = min(
                share,
                FANOUT_PER_SUBSCRIPTION,
                MAX_PENDING_PER_SUBSCRIPTION - _pending(session, sub_id),
            )
            if room <= 0:
                continue
            try:
                with session.begin_nested():
                    sub = session.get(EventSubscription, sub_id)
                    made = _fan_out_one(session, sub, until, room, key) if sub is not None else 0
                    if (
                        sub is not None
                        and sub.last_error == INTERNAL_ERROR
                        and sub_id not in session.info.get(_NOTED, ())
                    ):
                        # Judged and fanned out without a database error.
                        sub.last_error = None
                        sub.failed_since = None
            except SQLAlchemyError as exc:
                if not isinstance(exc, DBAPIError) or not _contained(session, exc):
                    raise
                # A database error for this one subscription: its savepoint
                # is rolled back, it stays where it was, the rest proceed.
                _note_database_error(session, sub_id, exc, "fan_out")
                continue
            except Exception as exc:
                # Left where it was; the sweep holds a row that cannot be read.
                log.warning(
                    "event_subscription.fan_out_failed",
                    subscription=str(sub_id),
                    error=type(exc).__name__,
                )
                _forget(session, sub_id)
                continue
            left -= made
            created += made
    session.flush()
    return created


# ``_attempt``'s outcome for a ``match_pending`` delivery whose event, once
# read, does not pass the subscription's filters: removed, not counted.
UNMATCHED = "unmatched"


class _Undecryptable(Exception):
    """A delivery attempt met a stored value this process cannot decrypt.
    ``subscription`` says whose: the subscription's own row or secret (the
    sweep decides what becomes of it; the delivery waits untouched), or the
    event and what its payload reads."""

    def __init__(self, *, subscription: bool) -> None:
        super().__init__("undecryptable")
        self.subscription = subscription


def privacy_record(
    event_type: event_catalog.EventType | None, occurrences: list[dict[str, Any]]
) -> dict[str, Any]:
    """What a call row says about the events served, the same for a poll and
    for a webhook delivery: the fields left out, and whether a single amount
    was returned."""
    returned_amount = event_type is not None and any(
        key in occurrence["data"] for occurrence in occurrences for key in event_type.amounts
    )
    withheld = {
        field for occurrence in occurrences for field in occurrence["data"].get("withheld", [])
    }
    return privacy.audit_record(
        requested=withheld,
        withheld=withheld,
        observed={privacy.AMOUNT} if returned_amount else set(),
    )


def _record_delivered(
    session: Session,
    sub: EventSubscription,
    event_type: event_catalog.EventType,
    delivery: WebhookDelivery,
    payload: dict[str, Any],
) -> None:
    """The audit call row for an event a receiver accepted (#735): what a
    poll returning the same event writes (``mcp.events/poll``), under the
    subscription's token. One per delivery, in the transaction that marks it
    delivered, so retries add none and a delivery is never recorded twice;
    with its completion record, since the receiver's 2xx is the evidence.
    Like the poll's it never undoes the delivery: a row that cannot be
    written is counted as a capture failure."""
    session.flush()  # the delivery's own state first: its errors are not the audit's
    try:
        with session.begin_nested():
            audit.add_call(
                session,
                actor_token_id=sub.token_id,
                kind=audit.KIND_READ,
                action="mcp.events/deliver",
                entity_type="event",
                entity_id=None,
                request_id=uuid.uuid4(),
                detail={
                    "method": "events/deliver",
                    "event": sub.event_name,
                    "ok": True,
                    "rows": 1,
                    "subscription": sub.handle,
                    "delivery_id": str(delivery.id),
                    "attempts": delivery.attempts,
                    "privacy": privacy_record(event_type, [payload]),
                    "completion_point": "events_webhook",
                },
                channel="mcp",
                outcome="shared",
                receipt="returned",
            )
    except Exception as exc:
        audit.capture_failed()
        log.error(
            "audit capture unavailable", action="mcp.events/deliver", error=type(exc).__name__
        )


def deliver(session: Session, delivery: WebhookDelivery, now: datetime) -> str:
    """Attempt one MCP subscription delivery; returns delivered, retried or
    failed, or UNMATCHED (the row closed unsent) for a ``match_pending`` delivery
    whose event, once read, does not pass the subscription's filters (#757).
    Re-checks the subscription, its token and its destination first.
    A delivery whose payload cannot be built counts as a failed attempt on
    its own row. The one thing raised is ``_Undecryptable``: a stored value
    did not decrypt, which is not an attempt until ``process_due`` says so."""
    return _attempt(session, delivery, now)[0]


def _attempt(session: Session, delivery: WebhookDelivery, now: datetime) -> tuple[str, bool]:
    """``deliver``, and whether nothing answered at all (UNREACHABLE)."""
    try:
        sub = session.get(EventSubscription, delivery.event_subscription_id)
    except Exception as exc:
        if _undecryptable(exc):
            raise _Undecryptable(subscription=True) from None
        raise
    try:
        event = session.get(Event, delivery.event_id)
    except Exception as exc:
        if _undecryptable(exc):
            raise _Undecryptable(subscription=False) from None
        raise
    if sub is None or event is None:
        delivery.status = "failed"
        return "failed", False
    if sub.status != "active" or sub.expires_at <= now:
        delivery.status = "failed"
        return "failed", False
    try:
        stop = _token_reason(session, sub, now) is not None or sub.origin not in allowed_origins()
        sub_args = resolve(sub.event_name, sub.arguments)
    except Exception:
        stop = True  # retired or unreadable: the sweep ends it
    if stop:
        # The sweep ends it on the next pass; send nothing more now.
        delivery.status = "failed"
        return "failed", False
    if delivery.match_pending:
        # Queued before its filters could be read (#757): apply them now.
        try:
            matched = sub_args.matches(session, event) is not None
        except Exception as exc:
            if _undecryptable(exc):
                raise _Undecryptable(subscription=False) from None
            log.warning(
                "event_delivery.unbuildable", subscription=sub.handle, error=type(exc).__name__
            )
            delivery.status = "failed"
            delivery.match_pending = False
            return "failed", False
        if not matched:
            # It would never have been queued: closed unsent, uncounted, and
            # not a skip. Never deleted, so no record is lost (#757).
            delivery.status = "failed"
            delivery.match_pending = False
            delivery.unreadable_since = None
            return UNMATCHED, False
        delivery.match_pending = False
    if delivery.unreadable_since is not None:
        # It reads again: a fresh set of attempts for whatever the endpoint
        # does with it.
        log.info("event_delivery.readable", delivery_id=str(delivery.id))
        delivery.unreadable_since = None
        delivery.attempts = 0
    delivery.attempts += 1
    delivery.last_attempt_at = now
    final = False
    ok = False
    unreachable = False
    payload: dict[str, Any] = {}
    try:
        try:
            keys = _keys(sub, now)
        except Exception as exc:
            if _undecryptable(exc):
                raise _Undecryptable(subscription=True) from None
            raise
        payload = occurrence(session, sub_args.event_type, event, sub_args.withheld)
        payload["cursor"] = encode_cursor(watermark(session, sub))
        if len(body_bytes(payload)) > MAX_BODY_BYTES:
            raise CallbackFailure("http_4xx", 413)
        response = post(
            sub.url,
            handle=sub.handle,
            keys=keys,
            message_id=f"msg_{delivery.id.hex}",
            payload=payload,
        )
        delivery.response_status = response.status_code
        ok = 200 <= response.status_code < 300
        if not ok:
            sub.last_error = _status_category(response.status_code)
            final = response.status_code in (410, 413)
    except CallbackFailure as failure:
        delivery.response_status = failure.status
        sub.last_error = failure.reason
        final = failure.status == 413
        unreachable = failure.status is None and failure.reason in UNREACHABLE
    except _Undecryptable:
        raise
    except Exception as exc:  # a poison delivery never wedges the batch
        if _undecryptable(exc):
            raise _Undecryptable(subscription=False) from None
        delivery.response_status = None
        log.warning("event_delivery.error", delivery_id=str(delivery.id), error=type(exc).__name__)
    if ok:
        delivery.status = "delivered"
        sub.last_delivery_at = now
        sub.last_error = None
        sub.failed_since = None
        _record_delivered(session, sub, sub_args.event_type, delivery, payload)
        return "delivered", False
    if sub.failed_since is None:
        sub.failed_since = now
    if final or delivery.attempts >= MAX_ATTEMPTS:
        delivery.status = "failed"
        return "failed", unreachable
    delivery.next_attempt_at = now + timedelta(seconds=BACKOFF_SECONDS[delivery.attempts - 1])
    return "retried", unreachable


def _due_in_turn(session: Session) -> list[tuple[uuid.UUID, uuid.UUID, str]]:
    """The due MCP deliveries this pass takes, as (delivery, token, origin),
    in round-robin order (#740): every token's first before any token's
    second, and within a token every subscription's first before any
    subscription's second; within a subscription by due time, then by the
    event's own position (deliveries made in one fan-out share their
    timestamps, so the event order breaks the tie). One token's backlog
    therefore never delays another token by more than one turn."""
    due = (
        select(
            WebhookDelivery.id.label("id"),
            WebhookDelivery.event_subscription_id.label("sub_id"),
            WebhookDelivery.next_attempt_at.label("next_at"),
            WebhookDelivery.created_at.label("created_at"),
            EventSubscription.token_id.label("token_id"),
            EventSubscription.origin.label("origin"),
            Event.at.label("event_at"),
            Event.id.label("event_id"),
            func.row_number()
            .over(
                partition_by=WebhookDelivery.event_subscription_id,
                order_by=(
                    WebhookDelivery.next_attempt_at,
                    WebhookDelivery.created_at,
                    Event.at,
                    Event.id,
                ),
            )
            .label("in_sub"),
        )
        .join(EventSubscription, EventSubscription.id == WebhookDelivery.event_subscription_id)
        .join(Event, Event.id == WebhookDelivery.event_id)
        .where(
            WebhookDelivery.status == "pending",
            WebhookDelivery.next_attempt_at <= func.now(),
            # Held by the sweep as unreadable (#735): its deliveries wait.
            EventSubscription.unreadable_since.is_(None),
        )
        .subquery()
    )
    turns = select(
        due,
        func.row_number()
        .over(partition_by=due.c.token_id, order_by=(due.c.in_sub, due.c.next_at, due.c.sub_id))
        .label("in_token"),
    ).subquery()
    rows = session.execute(
        select(turns.c.id, turns.c.token_id, turns.c.origin)
        .order_by(
            turns.c.in_token,
            turns.c.next_at,
            turns.c.created_at,
            turns.c.event_at,
            turns.c.event_id,
            turns.c.id,
        )
        .limit(MCP_BATCH)
    ).all()
    return [(row.id, row.token_id, row.origin) for row in rows]


def process_due(session: Session) -> dict[str, int]:
    """Send due MCP deliveries: at most MCP_BATCH per cycle, taken in turn
    across tokens and their subscriptions (``_due_in_turn``), and none
    started after MCP_BUDGET_SECONDS of the pass (each request is itself
    limited to REQUEST_DEADLINE_SECONDS). After an attempt to an origin that
    nothing answered, the same token's other deliveries to that origin wait
    for the next pass, untouched. Each delivery commits on its own, so one
    that fails, or a database error, never undoes the ones already sent.
    A delivery that met a value this process cannot decrypt (#735) is left
    exactly as it was when the subscription's own row or secret was the
    unreadable thing (the sweep holds or ends that subscription), and when
    this process's key fails the canary nothing more is attempted in the
    pass (a restart with the right key resumes it). An event or payload that
    does not decrypt under a key that does match the database counts a
    failed attempt and is passed only after the bound
    (``count_unreadable_attempt``, #757), so it never holds up the
    deliveries behind it and is never passed silently."""
    stats = {"delivered": 0, "retried": 0, "failed": 0}
    started = time.monotonic()
    key = _KeyCheck(session)
    due = _due_in_turn(session)
    session.commit()
    unreachable: set[tuple[uuid.UUID, str]] = set()
    for delivery_id, token_id, origin in due:
        if time.monotonic() - started > MCP_BUDGET_SECONDS:
            break
        if (token_id, origin) in unreachable:
            continue
        try:
            delivery = session.get(WebhookDelivery, delivery_id)
            if delivery is None or delivery.status != "pending":
                session.rollback()
                continue
            outcome, no_answer = _attempt(session, delivery, datetime.now(UTC))
            if outcome in stats:
                stats[outcome] += 1
            session.commit()
            if no_answer:
                unreachable.add((token_id, origin))
        except _Undecryptable as unread:
            session.rollback()
            if not key.ok():
                break  # this process's key is wrong: hold everything, count nothing
            try:
                counted = None
                if not unread.subscription:
                    counted = count_unreadable_attempt(session, delivery_id)
                session.commit()
            except Exception as exc:
                session.rollback()
                log.warning(
                    "event_delivery.pass_error",
                    delivery_id=str(delivery_id),
                    error=type(exc).__name__,
                )
                continue
            if counted is not None:
                stats[counted] += 1
            log.warning(
                "event_delivery.undecryptable",
                delivery_id=str(delivery_id),
                subscription_row=unread.subscription,
                counted=counted is not None,
            )
        except Exception as exc:
            session.rollback()
            log.warning(
                "event_delivery.pass_error", delivery_id=str(delivery_id), error=type(exc).__name__
            )
    return stats


def _unreadable_backoff(attempts: int) -> timedelta:
    if attempts <= len(BACKOFF_SECONDS):
        return timedelta(seconds=BACKOFF_SECONDS[attempts - 1])
    return UNREADABLE_RETRY


def count_unreadable_attempt(session: Session, delivery_id: uuid.UUID) -> str | None:
    """The one rule for a delivery that could not be built because a stored
    value did not decrypt while this process's key matches the database
    (#757), for an agent's delivery and an admin webhook's alike (the caller
    has checked the key: while it fails the canary nothing is counted).

    One failed attempt, by column (the row's event may not load through the
    ORM), backed off like any failure and then hourly, so it never holds up
    the deliveries behind it. The first one stamps ``unreadable_since``. It
    is passed (``failed``) only once it has been unreadable for
    UNREADABLE_GRACE and tried MAX_ATTEMPTS times: a rotation that restarted
    one process before the other has a day to finish, as a subscription row
    does (#735), and a process that runs seldom still tries it MAX_ATTEMPTS
    times. One audit row when it starts, one when it is passed, naming the
    event and never its payload. Returns retried or failed, or None when the
    row is no longer waiting."""
    row = session.execute(
        select(
            WebhookDelivery.attempts,
            WebhookDelivery.unreadable_since,
            WebhookDelivery.event_id,
            WebhookDelivery.event_subscription_id,
            WebhookDelivery.subscription_id,
        )
        .where(WebhookDelivery.id == delivery_id, WebhookDelivery.status == "pending")
        .with_for_update()
    ).first()
    if row is None:
        return None
    now = datetime.now(UTC)
    attempts = row.attempts + 1
    since: datetime = row.unreadable_since or now
    passed = attempts >= MAX_ATTEMPTS and now >= since + UNREADABLE_GRACE
    values: dict[str, Any] = {
        "attempts": attempts,
        "last_attempt_at": now,
        "response_status": None,
        "unreadable_since": since,
    }
    if passed:
        values["status"] = "failed"
        values["skipped_at"] = now  # exactly the rows the audit says were skipped
    else:
        values["next_attempt_at"] = now + _unreadable_backoff(attempts)
    session.execute(
        update(WebhookDelivery).where(WebhookDelivery.id == delivery_id).values(**values)
    )
    if row.event_subscription_id is not None:
        began, skipped = "event_delivery.unreadable", "event_delivery.skipped"
        entity_type, entity_id = "event_subscription", row.event_subscription_id
    else:
        began, skipped = "webhook.delivery_unreadable", "webhook.delivery_skipped"
        entity_type, entity_id = "webhook_subscription", row.subscription_id
    detail = {"event_id": str(row.event_id), "delivery_id": str(delivery_id)}
    if row.unreadable_since is None:
        retry_until = (since + UNREADABLE_GRACE).isoformat()
        audit.record(
            session,
            actor_token_id=None,
            action=began,
            entity_type=entity_type,
            entity_id=entity_id,
            after={**detail, "retry_until": retry_until},
        )
        log.warning(began, **detail, retry_until=retry_until)
    if passed:
        audit.record(
            session,
            actor_token_id=None,
            action=skipped,
            entity_type=entity_type,
            entity_id=entity_id,
            after={**detail, "attempts": attempts, "reason": "unreadable"},
        )
        log.warning(skipped, **detail, attempts=attempts)
    return "failed" if passed else "retried"


def run_pass(session: Session) -> dict[str, int]:
    """The MCP Events part of a delivery cycle: sweep, fan out, deliver, each
    step committed on its own and none able to raise into the caller (the
    admin webhooks' work has already committed)."""
    stats = {"deliveries_created": 0, "delivered": 0, "retried": 0, "failed": 0}
    notify: list[tuple[EventSubscription, dict[str, Any]]] = []
    try:
        notify = sweep(session)
        session.commit()
    except Exception as exc:
        session.rollback()
        log.warning("event_subscription.sweep_failed", error=type(exc).__name__)
    now = datetime.now(UTC)
    started = time.monotonic()
    for sub, error in notify:
        # Best effort, and inside the pass's time budget: a token revoked with
        # many subscriptions cannot stretch the cycle.
        if time.monotonic() - started > MCP_BUDGET_SECONDS:
            break
        send_terminated(sub, error, now)
    try:
        stats["deliveries_created"] = fan_out(session)
        session.commit()
    except Exception as exc:
        session.rollback()
        log.warning("event_subscription.fan_out_failed", error=type(exc).__name__)
    try:
        stats.update(process_due(session))
    except Exception as exc:
        session.rollback()
        log.warning("event_delivery.pass_failed", error=type(exc).__name__)
    return stats


# -- retention (#735) ----------------------------------------------------------
#
# What may go, and why nothing that is still needed does:
#
# - A delivery row is deleted only in a final state (``delivered`` or
#   ``failed``), and the status and the age are checked again by the DELETE
#   itself, on the row as it is when its turn comes: a replay that has just
#   set a row back to ``pending`` keeps it, and so does one that has already
#   delivered it again (a fresh log row). A pending row (an event not yet
#   delivered) is never deleted, whatever its age.
# - An agent subscription's final rows are a log and nothing else: fan-out
#   only moves forward from the subscription's position, the watermark reads
#   pending rows only, and a replay inserts a row that is gone exactly as it
#   resets one that is there (``_enqueue``).
# - An admin webhook's fan-out scans ``events.at >= cursor_at`` and relies on
#   the row already there to not send the boundary events twice, so its rows
#   are deleted only for events strictly before the subscription's cursor.
# - A subscription row is deleted only once ended for the whole retention,
#   with no delivery row left, past the time its verified callback is
#   remembered (VERIFIED_FOR), and not while a subscribe or unsubscribe for
#   the same handle is in progress (the handle's advisory lock).

_PRUNE_AGENT_DELIVERIES = text(
    """
    DELETE FROM webhook_deliveries d
    WHERE d.id IN (
        SELECT c.id FROM webhook_deliveries c
        WHERE c.event_subscription_id IS NOT NULL
          AND c.status IN ('delivered', 'failed')
          AND COALESCE(c.last_attempt_at, c.created_at) < :cutoff
        LIMIT :batch)
      AND d.status IN ('delivered', 'failed')
      AND COALESCE(d.last_attempt_at, d.created_at) < :cutoff
    """
)

_PRUNE_ADMIN_DELIVERIES = text(
    """
    DELETE FROM webhook_deliveries d
    WHERE d.id IN (
        SELECT c.id FROM webhook_deliveries c
        JOIN webhook_subscriptions s ON s.id = c.subscription_id
        JOIN events e ON e.id = c.event_id
        WHERE c.status IN ('delivered', 'failed')
          AND COALESCE(c.last_attempt_at, c.created_at) < :cutoff
          AND e.at < s.cursor_at
          -- kept while its event is within the news window, by the
          -- database's clock: the row is how a webhook knows it was told
          -- about a row a correction now restates (decision 184)
          AND e.at < now() - :news_window
        LIMIT :batch)
      AND d.status IN ('delivered', 'failed')
      AND COALESCE(d.last_attempt_at, d.created_at) < :cutoff
    """
)

_PRUNE_SUBSCRIPTIONS = text(
    """
    DELETE FROM event_subscriptions s
    WHERE s.id IN (
        SELECT c.id FROM event_subscriptions c
        WHERE c.status = 'ended'
          AND c.ended_at < :cutoff
          AND (c.verified_at IS NULL OR c.verified_at < :verified_before)
          AND NOT EXISTS (
            SELECT 1 FROM webhook_deliveries d WHERE d.event_subscription_id = c.id)
          AND pg_try_advisory_xact_lock(hashtextextended(c.handle, 0))
        LIMIT :batch)
      AND s.status = 'ended'
      AND s.ended_at < :cutoff
      AND NOT EXISTS (
        SELECT 1 FROM webhook_deliveries d WHERE d.event_subscription_id = s.id)
    """
)


def _delete_in_batches(session: Session, statement: Any, params: dict[str, Any], batch: int) -> int:
    total = 0
    for _ in range(PRUNE_MAX_BATCHES):
        result = session.execute(statement, {**params, "batch": batch})
        session.commit()  # short transactions: delivery never waits on a long lock
        deleted = int(getattr(result, "rowcount", 0) or 0)
        total += deleted
        if deleted < batch:
            break
    return total


def prune_expired(now: datetime | None = None) -> dict[str, int]:
    """Delete finished deliveries (agents' and admin webhooks') and ended
    event subscriptions older than ``delivery_retention_days``, in batches.
    See the notes above for what is never deleted. Returns the counts; a run
    that deleted anything writes one audit row."""
    from purser.db import get_sessionmaker

    retention = appsettings.effective().delivery_retention_days
    moment = now or datetime.now(UTC)
    cutoff = moment - timedelta(days=retention)
    params = {"cutoff": cutoff}
    with get_sessionmaker()() as session:
        counts = {
            "agent_deliveries": _delete_in_batches(
                session, _PRUNE_AGENT_DELIVERIES, params, PRUNE_BATCH
            ),
            "admin_deliveries": _delete_in_batches(
                session,
                _PRUNE_ADMIN_DELIVERIES,
                {**params, "news_window": webhook_data.NEWS_WINDOW},
                PRUNE_BATCH,
            ),
            "subscriptions": _delete_in_batches(
                session,
                _PRUNE_SUBSCRIPTIONS,
                {**params, "verified_before": moment - VERIFIED_FOR},
                PRUNE_SUBSCRIPTION_BATCH,
            ),
        }
        if any(counts.values()):
            audit.record(
                session,
                actor_token_id=None,
                action="event_delivery.prune",
                entity_type="event_subscription",
                after={**counts, "retention_days": retention},
            )
            session.commit()
    return counts


def prune_job() -> None:
    """Scheduled daily (``webhooks.prune_daily``)."""
    counts = prune_expired()
    if any(counts.values()):
        log.info("pruned delivery log", **counts)
