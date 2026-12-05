"""Webhook receivers agents asked for, waiting for a person (#781, decision 159).

MCP event webhooks go only to origins an admin allowed (decision 150). The
list is empty until someone names a receiver, and naming one used to mean
reading the agent platform's documentation and typing an origin. The agent,
meanwhile, had already sent Purser that address in ``events/subscribe`` and
been refused.

This module keeps that refused request: which token asked, for which origin,
when and how often. An admin then allows it with one click, in the web UI or
with an admin token over REST, or dismisses it. Allowing adds the origin to
the allowlist (the runtime ``event_callback_origins`` setting) and the agent
subscribes again.

What it never does: send anything to a requested origin, or allow one by
itself. Where money data may be sent stays a person's decision. An agent that
has read a poisoned memo could otherwise subscribe a receiver elsewhere and
get a standing feed of amounts, dates and account paths nobody approved.

Bounds, since any ``read`` token reaches this: at most ``MAX_PER_TOKEN`` rows
per token, waiting or dismissed (more are refused unrecorded), only an ASCII https origin of
ordinary length is kept (a lookalike name must not be put in front of a
person to approve), a row nobody asked for again in ``LAPSE`` is deleted, and
a dismissed origin stays dismissed however often it is asked for.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from purser import appsettings, audit, network
from purser.config import get_settings
from purser.logging import get_logger
from purser.models import ApiToken, AppSetting, EventCallbackRequest

log = get_logger(__name__)

# Receivers one token may have waiting or dismissed at a time.
MAX_PER_TOKEN = 5
# A request nobody repeated for this long is forgotten.
LAPSE = timedelta(days=30)
MAX_ORIGIN_LENGTH = 300
_LOCK = "event_callback_origins"

Approval = Literal["requested", "dismissed", "not_recorded"]


@dataclass(frozen=True)
class Noted:
    """What became of a refused receiver: ``requested`` (waiting for a
    person), ``dismissed`` (a person said no to it before) or
    ``not_recorded`` (over the token's cap, not a recordable origin, or the
    write failed)."""

    approval: Approval
    request_id: uuid.UUID | None = None


def recordable(origin: str) -> bool:
    """Whether an origin may be put in front of a person to approve: plain
    ASCII (an internationalized name arrives as ``xn--`` from a real client;
    raw Unicode can imitate another name), printable, of ordinary length, and
    no wildcard, which the allowlist refuses (#871)."""
    return (
        0 < len(origin) <= MAX_ORIGIN_LENGTH
        and origin.isascii()
        and origin.isprintable()
        and not any(c in origin for c in " *?")
    )


def note(sessions: Callable[[], Session], token_id: uuid.UUID, origin: str) -> Noted:
    """Record that ``token_id`` asked for a receiver at ``origin`` (already a
    normalized https origin) and was refused. Its own transaction, and it
    never raises: the refusal the caller is about to send must not be
    replaced by a bookkeeping error."""
    if not recordable(origin):
        return Noted("not_recorded")
    try:
        with sessions() as session:
            now: datetime = session.execute(select(func.now())).scalar_one()
            session.execute(
                delete(EventCallbackRequest).where(EventCallbackRequest.last_asked_at < now - LAPSE)
            )
            row = session.execute(
                select(EventCallbackRequest)
                .where(
                    EventCallbackRequest.token_id == token_id,
                    EventCallbackRequest.origin == origin,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if row is not None:
                row.asks += 1
                row.last_asked_at = now
                noted = Noted("dismissed" if row.status == "dismissed" else "requested", row.id)
                session.commit()
                return noted
            held = session.execute(
                select(func.count())
                .select_from(EventCallbackRequest)
                .where(EventCallbackRequest.token_id == token_id)
            ).scalar_one()
            if held >= MAX_PER_TOKEN:
                session.commit()  # the lapsed rows above
                return Noted("not_recorded")
            # Two subscribes at once (an agent asking for several event types)
            # must end as one row: the loser of the insert counts as a repeat.
            inserted = session.execute(
                pg_insert(EventCallbackRequest)
                .values(token_id=token_id, origin=origin)
                .on_conflict_do_update(
                    index_elements=["token_id", "origin"],
                    set_={"asks": EventCallbackRequest.asks + 1, "last_asked_at": now},
                )
                .returning(
                    EventCallbackRequest.id, EventCallbackRequest.status, EventCallbackRequest.asks
                )
            ).one()
            if inserted.asks == 1:
                audit.record(
                    session,
                    actor_token_id=token_id,
                    action="event_callback_request.create",
                    entity_type="event_callback_request",
                    entity_id=inserted.id,
                    after={"origin": origin},
                )
            session.commit()
            return Noted(
                "dismissed" if inserted.status == "dismissed" else "requested", inserted.id
            )
    except SQLAlchemyError:
        log.warning("event_callback_request.note_failed")  # never the origin
        return Noted("not_recorded")


def refusal(noted: Noted) -> dict[str, Any]:
    """What the refused ``events/subscribe`` tells the agent about its
    request, merged into the error's data."""
    if noted.approval == "requested":
        return {
            "approval": "requested",
            "request": str(noted.request_id),
            "hint": "Purser recorded this receiver and is waiting for the person to allow it. "
            "Tell them: Settings > Agents & API > Events shows the request with an Allow "
            "button. A token with the admin scope can allow it too: POST "
            f"/events/callback-requests/{noted.request_id}/approve. Then subscribe again.",
        }
    if noted.approval == "dismissed":
        return {
            "approval": "dismissed",
            "request": str(noted.request_id),
            "hint": "The person dismissed this receiver. Do not ask for it again unless they "
            "tell you to; they can still allow it under Settings > Agents & API > Events.",
        }
    return {
        "approval": "not_recorded",
        "hint": "An admin adds the origin under Settings > Agents & API > Events (event "
        "callback origins) or in PURSER_EVENT_CALLBACK_ORIGINS. This request was not "
        f"recorded for approval: a token may have at most {MAX_PER_TOKEN} receivers waiting or "
        "dismissed, and only a plain https origin is recorded.",
    }


def list_for_admin(session: Session, *, include_dismissed: bool = False) -> list[dict[str, Any]]:
    """The requests a person can act on, oldest first; lapsed ones left out."""
    now: datetime = session.execute(select(func.now())).scalar_one()
    stmt = (
        select(EventCallbackRequest, ApiToken.name)
        .join(ApiToken, ApiToken.id == EventCallbackRequest.token_id)
        .where(
            EventCallbackRequest.last_asked_at >= now - LAPSE,
            # An expired token cannot subscribe: its request has no use.
            or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now),
        )
        .order_by(EventCallbackRequest.first_asked_at, EventCallbackRequest.id)
    )
    if not include_dismissed:
        stmt = stmt.where(EventCallbackRequest.status == "pending")
    return [
        {
            "id": row.id,
            "origin": row.origin,
            "token_id": row.token_id,
            "token_name": token_name,
            "status": row.status,
            "asks": row.asks,
            "first_asked_at": row.first_asked_at,
            "last_asked_at": row.last_asked_at,
        }
        for row, token_name in session.execute(stmt).all()
    ]


def _stored_origins(session: Session) -> list[str]:
    """The allowlist as stored now, read behind a transaction lock rather
    than from the settings cache, so two approvals at once (two processes, or
    the first one, which creates the override row) cannot lose each other's
    origin. No override row: the environment's list."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": _LOCK})
    stored = session.execute(
        select(AppSetting).where(AppSetting.key == "event_callback_origins").with_for_update()
    ).scalar_one_or_none()
    raw = stored.value if stored is not None else get_settings().event_callback_origins
    try:
        return list(network.parse_callback_origins(raw or ()))
    except ValueError:
        return []  # an unreadable list allows nothing today; start it again


def approve(
    session: Session, request_id: uuid.UUID, *, actor_token_id: uuid.UUID
) -> dict[str, Any] | None:
    """Allow the requested origin: add it to the allowlist (a runtime
    override over whatever is in effect, the environment's list included) and
    delete every request for it, whichever token asked. ``None`` when there is
    no such request; ``ValueError`` (nothing changed) when the allowlist
    refuses the origin, a wildcard kept before such requests were refused
    (#871). Commits, then drops the settings cache."""
    row = session.execute(
        select(EventCallbackRequest).where(EventCallbackRequest.id == request_id).with_for_update()
    ).scalar_one_or_none()
    if row is None:
        return None
    # Re-checked through the allowlist's own parser: a stored row is not
    # trusted to be something the list accepts.
    origin = network.parse_callback_origin(row.origin)
    current = _stored_origins(session)
    added = origin not in current
    if added:
        current.append(origin)
        appsettings.set_values(
            session, {"event_callback_origins": current}, actor_token_id=actor_token_id
        )
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="event_callback_request.approve",
        entity_type="event_callback_request",
        entity_id=row.id,
        after={"origin": origin, "requested_by": str(row.token_id), "added": added},
    )
    session.execute(delete(EventCallbackRequest).where(EventCallbackRequest.origin == row.origin))
    session.commit()
    appsettings.invalidate()
    return {"origin": origin, "origins": current, "added": added}


def dismiss(session: Session, request_id: uuid.UUID, *, actor_token_id: uuid.UUID) -> bool:
    """Say no to a request: it leaves the list and stays dismissed when the
    agent asks again. False when there is no pending request with that id."""
    row = session.execute(
        select(EventCallbackRequest).where(EventCallbackRequest.id == request_id).with_for_update()
    ).scalar_one_or_none()
    if row is None or row.status != "pending":
        return False
    row.status = "dismissed"
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="event_callback_request.dismiss",
        entity_type="event_callback_request",
        entity_id=row.id,
        after={"origin": row.origin, "requested_by": str(row.token_id)},
    )
    session.commit()
    return True
