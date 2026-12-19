"""Events replay + webhook subscription API."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import event_registry, events, webhook_data
from purser import webhooks as service
from purser.admin import security
from purser.admin.auth import AdminToken, ReadToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.db import DbSession
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import CLOCK, SETTINGS, WRITES, live
from purser.models import Event, WebhookDelivery, WebhookSubscription

events_router = APIRouter(prefix="/events", tags=["events"])
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class EventOut(BaseModel):
    id: uuid.UUID
    at: datetime
    type: str
    entity_type: str | None
    entity_id: uuid.UUID | None
    payload: dict[str, Any]
    correction: dict[str, str | None] | None = None
    undeclared: list[str] | None = Field(
        default=None,
        description="Payload keys left out because this build declares no such key for the "
        "event type (an event type it does not declare leaves out its whole payload): a token "
        "without admin scope gets only declared keys. Null when nothing was left out.",
    )


class WebhookFilters(BaseModel):
    """Conditions an admin webhook applies (#1014); every one given must hold.
    An event that does not carry the fact a filter tests does not match."""

    model_config = ConfigDict(extra="forbid")

    account: str | None = Field(
        default=None,
        description="Only events whose account is this path or beneath it (assets.checking).",
    )
    category: str | None = Field(
        default=None, description="Only events whose category is this path or beneath it."
    )
    min_amount: str | None = Field(
        default=None,
        description='Only events whose amount is at least this much, either sign ("100.00").',
    )
    max_amount: str | None = Field(
        default=None, description="Only events whose amount is at most this much, either sign."
    )
    direction: str | None = Field(
        default=None,
        description="in (money into the event's account) or out (money out of it).",
    )
    text: list[str] | None = Field(
        default=None,
        description="Only events whose payee or description contains any of these (case and "
        "accents ignored); at most 10 terms of at most 100 characters.",
    )


class WebhookAuthHeaderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="Authorization", description="The header's name.")
    value: str | None = Field(
        default=None,
        description="Sent with every delivery; stored encrypted, never returned. Required when "
        "adding a header; left out on an edit, the stored value is kept under the new name.",
    )


class WebhookOpenClawIn(BaseModel):
    """The OpenClaw preset: POST <gateway>/hooks/agent with the hook token."""

    model_config = ConfigDict(extra="forbid")

    token: str | None = Field(
        default=None,
        description="The gateway's hook token (hooks.token), sent as Authorization: Bearer. "
        "Required on create; on an edit, left out keeps the one stored. Never returned.",
    )
    agent_id: str | None = Field(default=None, description="The agent that answers (agentId).")
    deliver: bool | None = Field(
        default=None, description="Whether OpenClaw delivers the answer (its default is true)."
    )
    channel: str | None = Field(
        default=None, description="Where the answer goes, a channel id; together with to."
    )
    to: str | None = Field(default=None, description="The recipient on that channel.")
    instruction: str | None = Field(
        default=None,
        description="A line for the agent, put before the event's facts (\"tell me the amount "
        'and date"); at most 500 characters.',
    )


class WebhookOpenClawOut(BaseModel):
    agent_id: str | None
    deliver: bool | None
    channel: str | None
    to: str | None
    instruction: str | None


class SubscriptionCreate(BaseModel):
    kind: Literal["generic", "openclaw"] = Field(
        default="generic",
        description="generic: Purser's own body, signed when there is a secret; openclaw: "
        "OpenClaw's agent hook (url is the gateway's address).",
    )
    url: str
    event_types: list[str] = ["*"]
    secret: str | None = None  # stored encrypted; used for HMAC signatures
    filters: WebhookFilters | None = None
    include_corrections: bool = Field(
        default=False,
        description="Also deliver transaction.posted events that restate a posted row: the "
        "reversal and replacement of an edit, a void, a split or a restore.",
    )
    auth_header: WebhookAuthHeaderIn | None = None
    openclaw: WebhookOpenClawIn | None = None


class WebhookSubscriptionUpdate(BaseModel):
    """What to change; a field left out stays as it is. secret, filters and
    auth_header set to null are removed. filters and openclaw replace the
    whole set (openclaw keeps the stored hook token when token is left out)."""

    url: str | None = None
    event_types: list[str] | None = None
    secret: str | None = None
    filters: WebhookFilters | None = None
    include_corrections: bool | None = None
    auth_header: WebhookAuthHeaderIn | None = None
    openclaw: WebhookOpenClawIn | None = None
    active: bool | None = None


class SubscriptionOut(BaseModel):
    id: uuid.UUID
    kind: str = Field(default="generic", description="generic or openclaw")
    url: str
    event_types: list[str]
    active: bool
    has_secret: bool
    filters: dict[str, Any] | None = Field(
        default=None,
        description="The filters that are set (the keys of WebhookFilters); null when it has "
        "none, or when they cannot be read.",
    )
    include_corrections: bool = False
    has_auth_header: bool = Field(default=False, description="Whether a header value is stored.")
    auth_header_name: str | None = None
    openclaw: WebhookOpenClawOut | None = None
    unreadable: list[str] = Field(
        default_factory=list,
        description="Stored values this server cannot decrypt (filters, openclaw): a "
        "subscription whose filters cannot be read is held until they are set again.",
    )
    failing_since: datetime | None = Field(
        default=None,
        description="Since when its receiver has not accepted a delivery (it did not answer, "
        "or answered other than 2xx): the last time one was accepted, or when the first one "
        "tried was queued if none ever was. Null while deliveries get through.",
    )
    given_up: int = Field(
        default=0,
        description="Deliveries given up since failing_since: after five attempts, or still "
        "undelivered 24 hours after they were queued. 0 while deliveries get through.",
    )


class WebhookTestOut(BaseModel):
    delivered: bool = Field(description="The receiver answered 2xx.")
    response_status: int | None = Field(description="The status the receiver answered.")
    error: str | None = Field(
        description="When nothing answered: timeout, connection_failed, request_failed or "
        "invalid_request."
    )


class WebhookEventTypeOut(BaseModel):
    type: str
    last_30_days: int = Field(description="How often it fired in the last 30 days, before filters.")
    has_facts: bool = Field(
        description="Whether its body carries data facts (account, amount...): filters other "
        "than event types match only events that do."
    )


class DeliveryOut(BaseModel):
    id: uuid.UUID
    event_id: uuid.UUID
    status: str
    attempts: int
    response_status: int | None
    last_attempt_at: datetime | None
    next_attempt_at: datetime
    unreadable_since: datetime | None = Field(
        description="When the delivery first could not be built because its event (or the "
        "webhook's secret) did not decrypt. It is retried, and given up only after 24 hours "
        "and five attempts."
    )
    skipped_at: datetime | None = Field(
        description="When it was given up because it could not be read (status failed): the "
        "event was skipped, not refused by the receiver."
    )


# What ``GET /events`` withholds, built from ``purser.event_registry``, where
# every event type Purser emits declares each payload key (#979): the keys
# that are a single amount anywhere go with ``withhold=amount`` (one row's or
# one bill's amount, a split line's, what a true-up held back, a budget
# line's own figures), the keys that are a person's or a bank's words with
# ``withhold=description``, payee names by value with ``withhold=payee``.
# Balances and other kept decimals stay, each with its reason in the
# registry. By key path across types, as the stream mixes them.
EVENTS_EMITS = Emits(
    payee=True,
    narrative=True,
    description=event_registry.event_paths("text"),
    amount=event_registry.event_paths("amounts"),
)


def _handle(exc: LedgerError) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, service.TooManyTests):
        return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc))
    return HTTPException(422, str(exc))


@events_router.get(
    "",
    dependencies=[disclose(EVENTS_EMITS)],
)
@live(*WRITES)
def replay_events(
    token: ReadToken,
    session: DbSession,
    since_id: Annotated[uuid.UUID | None, Query()] = None,
    since: Annotated[datetime | None, Query()] = None,
    type: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[EventOut]:
    """Durable event replay — a subscriber that was down for a day catches
    up by paging from its last seen event id or timestamp."""
    try:
        rows = service.replay_events(
            session, since_id=since_id, since=since, type_=type, limit=limit
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    out = [EventOut.model_validate(e, from_attributes=True) for e in rows]
    if not security.is_admin(token.scopes):
        # Only what the registry declares reaches a token without admin
        # scope (#979): a key a running instance emitted outside its
        # declaration was logged, not refused, so it is left out here.
        for item in out:
            item.payload, dropped = event_registry.declared_only(item.type, item.payload)
            item.undeclared = dropped or None
    for item, raw in zip(out, rows, strict=True):
        correction = (
            webhook_data.event_correction(session, raw)
            if raw.type == "transaction.posted"
            else None
        )
        projected = events.public_event(
            session, raw, {"payload": item.payload, "correction": correction}
        )
        item.entity_id = uuid.UUID(projected["entity_id"]) if projected["entity_id"] else None
        item.payload = projected["data"]["payload"]
        item.correction = projected["data"]["correction"]
    return out


def _out(
    subscription: WebhookSubscription, health: dict[uuid.UUID, dict[str, Any]]
) -> SubscriptionOut:
    return SubscriptionOut.model_validate(
        {**service.describe(subscription), **health.get(subscription.id, {})}
    )


def _one(session: Session, subscription: WebhookSubscription) -> SubscriptionOut:
    return _out(subscription, service.receiver_health(session, [subscription.id]))


def _dump(model: BaseModel | None) -> dict[str, Any] | None:
    return model.model_dump(exclude_unset=True) if model is not None else None


@router.post("", status_code=status.HTTP_201_CREATED)
def create_subscription(
    body: SubscriptionCreate, token: AdminToken, session: DbSession
) -> SubscriptionOut:
    """Add an admin webhook: Purser's signed body to a receiver you run, or
    (kind openclaw) an OpenClaw gateway's agent hook. Secrets, header values
    and the hook token are stored encrypted and never returned."""
    try:
        subscription = service.create_subscription(
            session,
            url=body.url,
            event_types=body.event_types,
            secret=body.secret,
            actor_token_id=token.id,
            kind=body.kind,
            filters=_dump(body.filters),
            include_corrections=body.include_corrections,
            auth_header=_dump(body.auth_header) if body.auth_header is not None else None,
            openclaw=_dump(body.openclaw),
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _one(session, subscription)


@router.get("", dependencies=[disclose(NOTHING)])
@live(SETTINGS)
def list_subscriptions(token: AdminToken, session: DbSession) -> list[SubscriptionOut]:
    rows = list(session.execute(select(WebhookSubscription)).scalars())
    health = service.receiver_health(session, [s.id for s in rows])
    return [_out(s, health) for s in rows]


@router.get("/event-types", dependencies=[disclose(NOTHING)])
@live()
def list_event_types(token: AdminToken, session: DbSession) -> list[WebhookEventTypeOut]:
    """Every event type Purser records and how often each fired in the last
    30 days (before filters): with OpenClaw, each delivered event starts an
    agent turn."""
    return [WebhookEventTypeOut.model_validate(r) for r in service.event_type_counts(session)]


@router.patch("/{subscription_id}")
def update_subscription(
    subscription_id: uuid.UUID,
    body: WebhookSubscriptionUpdate,
    token: AdminToken,
    session: DbSession,
) -> SubscriptionOut:
    """Edit a webhook; a field left out stays as it is. Filters and event
    types apply to events from now on. active true turns it back on from
    the newest event."""
    changes: dict[str, Any] = {}
    for name in body.model_fields_set:
        value = getattr(body, name)
        if isinstance(value, BaseModel):
            value = value.model_dump(exclude_unset=True)
        changes[name] = value
    for name in ("url", "event_types", "include_corrections", "active"):
        if name in changes and changes[name] is None:
            raise HTTPException(422, f"{name} cannot be null")
    try:
        subscription = service.update_subscription(
            session, subscription_id=subscription_id, changes=changes, actor_token_id=token.id
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _one(session, subscription)


@router.delete("/{subscription_id}")
def deactivate(subscription_id: uuid.UUID, token: AdminToken, session: DbSession) -> dict[str, str]:
    try:
        service.deactivate_subscription(
            session, subscription_id=subscription_id, actor_token_id=token.id
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return {"status": "deactivated"}


@router.post("/{subscription_id}/test")
def send_test(subscription_id: uuid.UUID, token: AdminToken, session: DbSession) -> WebhookTestOut:
    """Send a clearly marked test event (type webhook.test, test: true; for
    OpenClaw a message that says it is a test, which starts an agent turn)
    to this webhook's address with its headers, and say what the receiver
    answered. Works on a webhook that is turned off."""
    try:
        result = service.send_test(
            session, subscription_id=subscription_id, actor_token_id=token.id
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    return WebhookTestOut.model_validate(result)


@router.get("/{subscription_id}/deliveries", dependencies=[disclose(NOTHING)])
@live(SETTINGS, CLOCK)
def list_deliveries(
    subscription_id: uuid.UUID, token: AdminToken, session: DbSession
) -> list[DeliveryOut]:
    rows = session.execute(
        select(WebhookDelivery)
        .join(Event, Event.id == WebhookDelivery.event_id)
        .where(WebhookDelivery.subscription_id == subscription_id)
        # Newest first; one fan-out's rows share created_at, so the event's
        # (at, id) orders them and decides which fall past the limit (#907).
        .order_by(WebhookDelivery.created_at.desc(), Event.at.desc(), Event.id.desc())
        .limit(100)
    ).scalars()
    return [DeliveryOut.model_validate(d, from_attributes=True) for d in rows]


@router.post("/deliver")
def run_delivery(token: AdminToken, session: DbSession) -> dict[str, int]:
    """Run one late-bill + fan-out + delivery cycle now (also scheduled)."""
    return service.run_cycle(session)


# -- MCP Events webhook subscriptions (#721, decision 150) --------------------


class EventSubscriptionOut(BaseModel):
    id: uuid.UUID
    handle: str = Field(description="The subscription id the agent was given (sub_...).")
    event: str
    arguments: dict[str, Any] = Field(description="The subscription's filters and withhold.")
    origin: str = Field(description="Where it delivers: the callback URL's origin.")
    token_id: uuid.UUID
    token_name: str = Field(description="The API token that subscribed (its owner).")
    status: str = Field(description="active or ended")
    end_reason: str | None = Field(
        description="unsubscribed, expired, revoked, token_rotated (a signed-in app "
        "refreshed the access token it subscribed with), removed, destination_not_allowed, "
        "retired (the event type or its arguments are no longer served) or faulted "
        "(the stored subscription could not be read)"
    )
    created_at: datetime
    expires_at: datetime = Field(description="When the lease ends unless the agent renews it.")
    last_delivery_at: datetime | None
    last_error: str | None = Field(
        description="A category, e.g. timeout or http_4xx; internal_error when Purser itself "
        "could not serve it."
    )
    failed_since: datetime | None = Field(description="Since when deliveries have been failing.")
    held_since: datetime | None = Field(
        description="Since when Purser's delivery job cannot read the stored subscription (its "
        "URL, filters or secret do not decrypt): nothing is sent while it is held, and it ends as "
        "faulted after 24 hours. The agent renewing it, or the worker restarted with the current "
        "key, resumes it with nothing skipped."
    )
    events_unreadable: int = Field(
        description="Events waiting for it that cannot be read now: retried, and skipped after "
        "24 hours."
    )
    events_skipped: int = Field(
        description="Events skipped because they could not be read, still in the delivery log."
    )


@events_router.get("/subscriptions", dependencies=[disclose(NOTHING)])
@live(SETTINGS, CLOCK)
def list_event_subscriptions(
    token: AdminToken,
    session: DbSession,
    include_ended: Annotated[bool, Query()] = False,
) -> list[EventSubscriptionOut]:
    """Agents' MCP event subscriptions (webhook delivery), newest first:
    which token subscribed to which event, where it delivers and how it is
    doing. Live ones only unless include_ended."""
    from purser import event_subscriptions

    rows = event_subscriptions.list_for_admin(session, include_ended=include_ended)
    return [EventSubscriptionOut.model_validate(r) for r in rows]


@events_router.delete("/subscriptions/{subscription_id}")
def remove_event_subscription(
    subscription_id: uuid.UUID, token: AdminToken, session: DbSession
) -> dict[str, str]:
    """End an agent's subscription now: no more deliveries, and the receiver
    gets a signed terminated notice. The agent subscribing again starts a new
    one (it needs an allowed origin and a token that can read)."""
    from purser import event_subscriptions

    if not event_subscriptions.remove(session, subscription_id, actor_token_id=token.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no live subscription with that id")
    return {"status": "ended"}


# -- Receivers agents asked for (#781, decision 159) ---------------------------


class CallbackRequestOut(BaseModel):
    id: uuid.UUID
    origin: str = Field(description="The https origin the agent asked to have events sent to.")
    token_id: uuid.UUID
    token_name: str = Field(description="The API token that asked.")
    status: str = Field(description="pending or dismissed")
    asks: int = Field(description="How many times this token asked for this origin.")
    first_asked_at: datetime
    last_asked_at: datetime


class CallbackApprovalOut(BaseModel):
    origin: str = Field(description="The origin that is now allowed.")
    origins: list[str] = Field(description="The allowed callback origins after the change.")
    added: bool = Field(description="False when the origin was already on the list.")


@events_router.get("/callback-requests", dependencies=[disclose(NOTHING)])
@live(SETTINGS, CLOCK)
def list_callback_requests(
    token: AdminToken,
    session: DbSession,
    include_dismissed: Annotated[bool, Query()] = False,
) -> list[CallbackRequestOut]:
    """Webhook receivers agents asked for that are not allowed yet, oldest
    first: which token asked, for which origin, and how often. Recorded when
    events/subscribe is refused; nothing is sent to an origin listed here.
    Pending ones only unless include_dismissed."""
    from purser import event_callback_requests

    rows = event_callback_requests.list_for_admin(session, include_dismissed=include_dismissed)
    return [CallbackRequestOut.model_validate(r) for r in rows]


@events_router.post("/callback-requests/{request_id}/approve")
def approve_callback_request(
    request_id: uuid.UUID, token: AdminToken, session: DbSession
) -> CallbackApprovalOut:
    """Allow the origin an agent asked for: it joins the allowed callback
    origins (event_callback_origins) and the request is removed. The agent
    then subscribes again. Admin scope, so a person in the web UI or a token
    with the admin scope can do it. An origin the list cannot hold (a
    wildcard) answers 422 with the reason; dismiss that request."""
    from purser import event_callback_requests

    try:
        done = event_callback_requests.approve(session, request_id, actor_token_id=token.id)
    except ValueError as exc:  # the allowlist refuses the origin (#871)
        session.rollback()
        raise HTTPException(422, str(exc)) from exc
    if done is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no callback request with that id")
    return CallbackApprovalOut.model_validate(done)


@events_router.delete("/callback-requests/{request_id}")
def dismiss_callback_request(
    request_id: uuid.UUID, token: AdminToken, session: DbSession
) -> dict[str, str]:
    """Dismiss a request: it leaves the list, and the agent is told it was
    dismissed if it asks for the same origin again. The origin can still be
    allowed later (approve, or event_callback_origins)."""
    from purser import event_callback_requests

    if not event_callback_requests.dismiss(session, request_id, actor_token_id=token.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no pending callback request with that id")
    return {"status": "dismissed"}
