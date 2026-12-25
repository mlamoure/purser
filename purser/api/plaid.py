"""Plaid: keys, Hosted Link sessions, repair, removal (#688 slice 1b,
DESIGN §7.7 and §9).

The status read and the keys (set, test, remove) take admin scope, from an
administrator's sign-in or an admin API token (decision 206): an
administrator may script them. Every link route (start, read, poll, remove)
needs an **administrator's own sign-in**, in the browser or on a device
approved for that role (decision 420), never an API token of any scope: a
new link can use one of a Trial plan's Items for good, and a hosted link URL
works for whoever holds it. An agent reads how links stand through
``feed_status`` and Needs attention, and tells the person; it never links,
repairs or removes.

Nothing here ever returns the client id, the secret, an access token, a
public token or a link token. A session's hosted URL is returned only to an
administrator's own sign-in, while the session waits.
"""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from purser import appsettings, networth
from purser.admin.auth import AdminSessionToken, AdminToken
from purser.api.disclosure import NOTHING, disclose
from purser.config import get_settings
from purser.crypto import EncryptionKeyMissing
from purser.db import DbSession
from purser.feed import plaid_link
from purser.live.topics import CLOCK, FEEDS, SETTINGS, live

UNAVAILABLE = "Plaid is not available in this version of Purser."


def plaid_released() -> None:
    """Plaid is built but not released (#1030): unless PURSER_PLAID_ENABLED
    is set, every route here answers 404, read per request. It runs before
    authentication, the same for every caller: that a version leaves Plaid
    out is no secret, and nothing past this check runs."""
    if not get_settings().plaid_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, UNAVAILABLE)


router = APIRouter(
    prefix="/plaid",
    tags=["plaid"],
    dependencies=[Depends(plaid_released)],
    responses={
        404: {
            "description": "Plaid is off: every /plaid route answers 404 unless "
            "PURSER_PLAID_ENABLED is set."
        }
    },
)


class PlaidKeysIn(BaseModel):
    """The keys, checked by the service rather than the schema: a schema
    refusal (422) echoes the request body, which holds the secret."""

    client_id: str = ""
    secret: str = ""
    # sandbox or production.
    environment: str = ""


class PlaidCountsOut(BaseModel):
    """Purser's own count, an estimate: the Items it created in the current
    environment (removed ones included: on a Trial a removed Item still
    counts), how many are active, and the sessions that ended without an
    exchange after the person reached their bank (each may have created an
    Item). The Plaid Dashboard has the real count; no Plaid API reports it."""

    linked: int
    active: int
    unexchanged: int


class PlaidItemOut(BaseModel):
    connection_id: uuid.UUID
    institution: str | None
    environment: str
    products: list[str]
    # What Plaid bills for this Item, as its /item/get last said.
    billed_products: list[str]
    consent_expires_at: datetime | None
    linked_at: datetime
    status: str | None


class PlaidSessionOut(BaseModel):
    """One Hosted Link session. ``state``: waiting, linked, repaired, exited,
    expired, duplicate (the same login as a link Purser holds; not
    exchanged) or failed. ``url`` is the Hosted Link address, only for an
    administrator's own sign-in and only while the session waits; the list in
    the Plaid status never carries it."""

    id: uuid.UUID
    purpose: Literal["new", "repair"]
    connection_id: uuid.UUID | None
    environment: str
    state: str
    institution: str | None
    accounts: int | None
    outcome: str | None
    expires_at: datetime
    created_at: datetime
    finished_at: datetime | None
    url: str | None = None


class PlaidStatusOut(BaseModel):
    configured: bool
    client_id_set: bool
    secret_set: bool
    environment: Literal["sandbox", "production"] | None
    counts: PlaidCountsOut
    items: list[PlaidItemOut]
    sessions: list[PlaidSessionOut]


class PlaidTestOut(BaseModel):
    ok: bool
    environment: str
    error_code: str | None


class PlaidLinkIn(BaseModel):
    purpose: Literal["new", "repair"]
    # The Plaid link to repair (repair only).
    connection_id: uuid.UUID | None = None
    # A new link: the person confirmed that starting it can use one of their
    # Plaid Items for good, and that the institution is not one already
    # linked (Repair that one instead).
    confirm: bool = False


class PlaidConfirmIn(BaseModel):
    confirm: bool = False


class PlaidRemoveOut(BaseModel):
    connection_id: uuid.UUID
    # removed, or already_gone (Plaid no longer had the Item).
    plaid: str
    unmapped_accounts: list[str]


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, EncryptionKeyMissing):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, plaid_link.PlaidLinkError) and exc.conflict:
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


@router.get("", dependencies=[disclose(NOTHING)])
@live(FEEDS, SETTINGS)
def plaid_status(token: AdminToken, session: DbSession) -> PlaidStatusOut:
    """Whether Plaid keys are set (never the keys), the environment, Purser's
    estimated Item count, the links it holds and its latest link sessions
    (admin scope)."""
    return PlaidStatusOut.model_validate(plaid_link.status(session))


@router.put("/keys")
def set_plaid_keys(body: PlaidKeysIn, token: AdminToken, session: DbSession) -> PlaidStatusOut:
    """Store the Plaid client id, secret and environment (admin scope: an
    administrator's sign-in or an admin API token; audited as `config.update`
    with the secrets masked). The
    environment cannot change while a Plaid link exists (409)."""
    try:
        plaid_link.set_keys(
            session,
            client_id=body.client_id,
            secret=body.secret,
            environment=body.environment,
            actor_token_id=token.id,
        )
    except (plaid_link.PlaidLinkError, EncryptionKeyMissing) as exc:
        raise _error(exc) from exc
    session.commit()
    appsettings.invalidate()
    return PlaidStatusOut.model_validate(plaid_link.status(session))


@router.delete("/keys")
def clear_plaid_keys(token: AdminToken, session: DbSession) -> PlaidStatusOut:
    """Remove the stored keys (admin scope; refused while a Plaid link exists)."""
    try:
        plaid_link.clear_keys(session, actor_token_id=token.id)
    except plaid_link.PlaidLinkError as exc:
        raise _error(exc) from exc
    session.commit()
    appsettings.invalidate()
    return PlaidStatusOut.model_validate(plaid_link.status(session))


@router.post("/keys/test")
def test_plaid_keys(token: AdminToken, session: DbSession) -> PlaidTestOut:
    """One free call with the stored keys (admin scope): whether Plaid accepts
    them. Plaid answers rejected keys with one generic code for both."""
    try:
        return PlaidTestOut(**plaid_link.test_keys())
    except plaid_link.PlaidLinkError as exc:
        raise _error(exc) from exc


@router.post("/links", status_code=status.HTTP_201_CREATED)
def start_plaid_link(
    body: PlaidLinkIn, token: AdminSessionToken, session: DbSession
) -> PlaidSessionOut:
    """Start a Hosted Link session: a new link (`confirm` required) or a
    repair of an existing one (Plaid's update mode, no new Item). Takes an
    administrator's own sign-in, never an API token. Returns the hosted URL
    to open in the administrator's own browser."""
    try:
        link_session, url = plaid_link.start_link(
            session,
            purpose=body.purpose,
            connection_id=body.connection_id,
            confirm=body.confirm,
            actor_token_id=token.id,
        )
    except (plaid_link.PlaidLinkError, EncryptionKeyMissing) as exc:
        raise _error(exc) from exc
    session.commit()
    view = plaid_link.session_view(link_session, token.id)
    view["url"] = url
    return PlaidSessionOut.model_validate(view)


@router.get("/links/{session_id}", dependencies=[disclose(NOTHING)])
@live(FEEDS, CLOCK)
def get_plaid_link(
    session_id: uuid.UUID, token: AdminSessionToken, session: DbSession
) -> PlaidSessionOut:
    """How a link session stands, as Purser last recorded it. Read-only: it
    asks Plaid nothing (the poll below does)."""
    from purser.models import PlaidLinkSession

    link_session = session.get(PlaidLinkSession, session_id)
    if link_session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such Plaid link session")
    return PlaidSessionOut.model_validate(plaid_link.session_view(link_session, token.id))


@router.post("/links/{session_id}/poll")
def poll_plaid_link(
    session_id: uuid.UUID, token: AdminSessionToken, session: DbSession
) -> PlaidSessionOut:
    """Ask Plaid how a waiting session stands (`/link/token/get`) and act on
    a finished one: a new link is exchanged and stored (committed at once), a
    repair is recorded (never exchanged). The admin page calls it every few
    seconds while a link waits; the scheduler's minute job does the same when
    the page is closed. A POST, so a cross-site page cannot trigger it."""
    try:
        link_session = plaid_link.advance(session, session_id)
    except plaid_link.PlaidLinkError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    session.commit()
    networth.consume_watermark()
    return PlaidSessionOut.model_validate(plaid_link.session_view(link_session, token.id))


@router.post("/connections/{connection_id}/remove")
def remove_plaid_link(
    connection_id: uuid.UUID, body: PlaidConfirmIn, token: AdminSessionToken, session: DbSession
) -> PlaidRemoveOut:
    """Remove a Plaid link (`/item/remove`; `confirm` required). Its accounts
    keep their history and stop syncing; on a paid plan this ends the Item's
    subscriptions, on a Trial plan it does not give the Item back."""
    try:
        result = plaid_link.remove_item(
            session, connection_id=connection_id, confirm=body.confirm, actor_token_id=token.id
        )
    except (plaid_link.PlaidLinkError, EncryptionKeyMissing) as exc:
        raise _error(exc) from exc
    session.commit()
    return PlaidRemoveOut(**result)
