"""Events replay + webhook subscription API."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import webhooks as service
from purser.admin.auth import AdminToken, ReadToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.db import get_session
from purser.ledger import LedgerError, NotFoundError
from purser.models import WebhookDelivery, WebhookSubscription

DbSession = Annotated[Session, Depends(get_session)]

events_router = APIRouter(prefix="/events", tags=["events"])
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class EventOut(BaseModel):
    id: uuid.UUID
    at: datetime
    type: str
    entity_type: str | None
    entity_id: uuid.UUID | None
    payload: dict[str, Any]


class SubscriptionCreate(BaseModel):
    url: str
    event_types: list[str] = ["*"]
    secret: str | None = None  # stored encrypted; used for HMAC signatures


class SubscriptionOut(BaseModel):
    id: uuid.UUID
    url: str
    event_types: list[str]
    active: bool
    has_secret: bool


class DeliveryOut(BaseModel):
    id: uuid.UUID
    event_id: uuid.UUID
    status: str
    attempts: int
    response_status: int | None
    last_attempt_at: datetime | None
    next_attempt_at: datetime


def _handle(exc: LedgerError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if isinstance(exc, NotFoundError) else 422
    return HTTPException(code, str(exc))


@events_router.get(
    "",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                # Payload keys by name, across event types (#648): a match
                # card's label and an agent proposal's name, a reconcile
                # note; one row's or one bill's amount wherever an event
                # carries it. Balances (reported, statement, bank_balance,
                # low, value) are aggregates and stay; drift's delta goes
                # with recurring.price_changed's (its two balances stay).
                description=(
                    "[].payload.description",
                    "[].payload.memo",
                    "[].payload.lines[].memo",
                    "[].payload.label",
                    "[].payload.name",
                    "[].payload.note",
                ),
                amount=(
                    "[].payload.amount",
                    "[].payload.lines[].amount",
                    "[].payload.previous_amount",
                    "[].payload.posted_amount",
                    "[].payload.expected_amount",
                    "[].payload.variance",
                    "[].payload.old_estimate",
                    "[].payload.new_estimate",
                    "[].payload.delta",
                    "[].payload.adjustment",
                    "[].payload.remainder",
                ),
            )
        )
    ],
)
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
    return [EventOut.model_validate(e, from_attributes=True) for e in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_subscription(
    body: SubscriptionCreate, token: AdminToken, session: DbSession
) -> SubscriptionOut:
    try:
        subscription = service.create_subscription(
            session,
            url=body.url,
            event_types=body.event_types,
            secret=body.secret,
            actor_token_id=token.id,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return SubscriptionOut(
        id=subscription.id,
        url=subscription.url,
        event_types=subscription.event_types,
        active=subscription.active,
        has_secret=subscription.secret_enc is not None,
    )


@router.get("", dependencies=[disclose(NOTHING)])
def list_subscriptions(token: AdminToken, session: DbSession) -> list[SubscriptionOut]:
    rows = session.execute(select(WebhookSubscription)).scalars()
    return [
        SubscriptionOut(
            id=s.id,
            url=s.url,
            event_types=s.event_types,
            active=s.active,
            has_secret=s.secret_enc is not None,
        )
        for s in rows
    ]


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


@router.get("/{subscription_id}/deliveries", dependencies=[disclose(NOTHING)])
def list_deliveries(
    subscription_id: uuid.UUID, token: AdminToken, session: DbSession
) -> list[DeliveryOut]:
    rows = session.execute(
        select(WebhookDelivery)
        .where(WebhookDelivery.subscription_id == subscription_id)
        .order_by(WebhookDelivery.created_at.desc())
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
        description="unsubscribed, expired, revoked, removed, destination_not_allowed, "
        "retired (the event type or its arguments are no longer served) or faulted "
        "(the stored subscription could not be read)"
    )
    created_at: datetime
    expires_at: datetime = Field(description="When the lease ends unless the agent renews it.")
    last_delivery_at: datetime | None
    last_error: str | None = Field(description="A category, e.g. timeout or http_4xx.")


@events_router.get("/subscriptions", dependencies=[disclose(NOTHING)])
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
