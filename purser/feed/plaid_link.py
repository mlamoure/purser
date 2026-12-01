"""Plaid keys, linking, repair, removal and token rotation (#688 slice 1b,
DESIGN §7.7).

**Keys.** A person brings their own Plaid team's client id and secret and
says which environment they are for (Sandbox or Production). They are
standalone ``app_settings`` rows (``plaid_client_id`` and ``plaid_secret``
are secrets: Fernet at rest, write-only, audited as set or unset only;
``plaid_environment`` is plain). The environment cannot change while a
Plaid link exists, because an Item and its access token belong to one
environment; no request parameter can switch it.

**Linking** uses Plaid's Hosted Link and polling, so it works from a home
network with no public address, no redirect address and no webhook:

1. The administrator confirms first (``confirm``), seeing the Plaid links
   Purser already holds: a link started can use one of a Trial plan's Items
   for good, whether or not it finishes, so the confirmation comes before the
   session exists (design amendment 1). One new-link session at a time.
2. ``/link/token/create`` with a ``hosted_link`` object, Investments as the
   product and Transactions and Liabilities as additionally consented
   products (amendment 3). The hosted URL is shown to the administrator who
   started the session, to open in their own browser; it and the link token
   are kept encrypted while the session is open and cleared when it ends.
3. Purser polls ``/link/token/get`` (from the admin page while it is open,
   and every minute from the scheduler) until a session finishes, the person
   exits, or the URL expires.
4. A finished new link is exchanged at once (``/item/public_token/exchange``)
   unless it is the same login as a link Purser already holds, and stored as
   one connection (``provider = 'plaid'``) with the access token encrypted in
   ``connections.credential_enc``; its first sync runs.
5. A session that ends without an exchange is recorded with its institution
   when Plaid names it, the time and the outcome, because the Item may still
   have been created (amendment 1).

**Repair** is Plaid's update mode: a session created with the Item's access
token. Purser dispatches on the purpose it stored for the session and never
exchanges on a repair (amendment 2): the Item, its token and its account ids
stay the same.

**Removal** calls ``/item/remove``, clears the token, unmaps the Item's
accounts (they keep their history and stop syncing, as closing an account
unmaps it, §3.4) and keeps the connection as ``disabled`` with its
``plaid_items`` row, so Purser's count of the Items it created stays true.

The agent never starts any of this: every route here needs an
administrator's own browser sign-in (DESIGN §9).
"""

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from purser import appsettings, audit, crypto
from purser.feed import plaid
from purser.feed.providers import plaid as plaid_provider
from purser.feed.providers.plaid import _dict
from purser.logging import get_logger
from purser.models import Account, Connection, PlaidItem, PlaidLinkSession

log = get_logger(__name__)

KEY_CLIENT_ID = appsettings.PLAID_CLIENT_ID
KEY_SECRET = appsettings.PLAID_SECRET
KEY_ENVIRONMENT = appsettings.PLAID_ENVIRONMENT

CLIENT_NAME = "Purser"
COUNTRY_CODES = ["US", "CA"]  # Plaid's Trial plan: US and Canada
PRODUCTS = ["investments"]
# Consented at the first link so later slices never need a new Item
# (amendment 3); Plaid bills a consented product only from its first use.
ADDITIONAL_PRODUCTS = ["transactions", "liabilities"]
# How long after linking (or mapping an account) every sync asks for the
# whole 24-month window of investment transactions (#688 slice 2).
HISTORY_PULL_DAYS = 7
# The longest wait between attempts while the answer is not whole.
HISTORY_RETRY_MAX_DAYS = 7
# After this many answers in a row that were not whole or could not be
# imported, the link's history is a Needs attention item (#1013): a lasting
# failure is backed off to about one attempt a week and the link otherwise
# reads healthy, so a person has to be told.
HISTORY_FAILURES_ATTENTION = 3
# Transactions' history depth is fixed when it is first initialised, and
# asking later for more has no effect (spike, item 7): ask for the most.
TRANSACTIONS_DAYS_REQUESTED = 730
URL_LIFETIME_SECONDS = 30 * 60
# A session may finish just before its URL expires: keep polling a while.
EXPIRY_GRACE = timedelta(minutes=10)
# A public token can be exchanged for 30 minutes after it is issued.
PUBLIC_TOKEN_LIFETIME = timedelta(minutes=30)
# The admin page polls every few seconds; Plaid is asked at most this often
# per session from one process.
MIN_POLL_SECONDS = 3.0

WAITING = "waiting"
LINKED = "linked"
REPAIRED = "repaired"
EXITED = "exited"
EXPIRED = "expired"
DUPLICATE = "duplicate"
FAILED = "failed"
STATES = (WAITING, LINKED, REPAIRED, EXITED, EXPIRED, DUPLICATE, FAILED)
NEW = "new"
REPAIR = "repair"

_last_polled: dict[uuid.UUID, float] = {}


class PlaidLinkError(Exception):
    """A request about Plaid that cannot be carried out as asked (422), or
    that conflicts with what exists (``conflict``: 409)."""

    def __init__(self, message: str, *, conflict: bool = False) -> None:
        super().__init__(message)
        self.conflict = conflict


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def keys() -> plaid.Keys | None:
    """The stored keys, or None until a person entered both. Read for a call
    only; never logged or returned."""
    values = appsettings.overrides()
    client_id = values.get(KEY_CLIENT_ID)
    secret = values.get(KEY_SECRET)
    environment = values.get(KEY_ENVIRONMENT)
    if not (isinstance(client_id, str) and client_id and isinstance(secret, str) and secret):
        return None
    if environment not in plaid.ENVIRONMENTS:
        return None
    return plaid.Keys(environment=environment, client_id=client_id, secret=secret)


def _require_keys() -> plaid.Keys:
    found = keys()
    if found is None:
        raise PlaidLinkError("enter your Plaid client id, secret and environment first")
    return found


def active_items(session: Session) -> list[PlaidItem]:
    return list(
        session.execute(
            select(PlaidItem).where(PlaidItem.removed_at.is_(None)).order_by(PlaidItem.linked_at)
        ).scalars()
    )


def set_keys(
    session: Session,
    *,
    client_id: str,
    secret: str,
    environment: str,
    actor_token_id: uuid.UUID | None,
) -> None:
    """Store the keys (audited as ``config.update`` with the secrets masked).
    The caller commits, then calls ``appsettings.invalidate()``."""
    client_id, secret = client_id.strip(), secret.strip()
    if not client_id or not secret:
        raise PlaidLinkError("both the client id and the secret are needed")
    if len(client_id) > 200 or len(secret) > 200:
        raise PlaidLinkError("a Plaid client id or secret is at most 200 characters")
    if not (plaid.sendable(client_id) and plaid.sendable(secret)):
        # A request header carries them (#961); the message names neither.
        raise PlaidLinkError("a Plaid client id or secret is printable ASCII characters only")
    if environment not in plaid.ENVIRONMENTS:
        raise PlaidLinkError(f"environment must be one of {', '.join(plaid.ENVIRONMENTS)}")
    current = appsettings.overrides().get(KEY_ENVIRONMENT)
    if current and current != environment and active_items(session):
        raise PlaidLinkError(
            "Plaid links exist in the "
            f"{current} environment; remove them before switching to {environment}",
            conflict=True,
        )
    appsettings.set_values(
        session,
        {KEY_CLIENT_ID: client_id, KEY_SECRET: secret, KEY_ENVIRONMENT: environment},
        actor_token_id=actor_token_id,
    )


def clear_keys(session: Session, *, actor_token_id: uuid.UUID | None) -> None:
    if active_items(session):
        raise PlaidLinkError("remove every Plaid link before removing the keys", conflict=True)
    for key in (KEY_CLIENT_ID, KEY_SECRET, KEY_ENVIRONMENT):
        appsettings.reset_value(session, key, actor_token_id=actor_token_id)


def test_keys(*, client: httpx.Client | None = None) -> dict[str, Any]:
    """One free call with the stored keys (``/institutions/get``, one
    institution): whether Plaid accepts them. Plaid answers rejected keys
    with one generic code, so the answer does not say which key is wrong."""
    found = _require_keys()
    try:
        plaid.call(
            found,
            "/institutions/get",
            {"count": 1, "offset": 0, "country_codes": COUNTRY_CODES},
            client=client,
        )
    except plaid.PlaidError as exc:
        return {"ok": False, "environment": found.environment, "error_code": exc.error_code}
    return {"ok": True, "environment": found.environment, "error_code": None}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def item_counts(session: Session, environment: str | None) -> dict[str, int]:
    """Purser's own count: the Items it created in ``environment`` (removed
    ones included, since on a Trial a removed Item still counts), and the
    sessions that ended without an exchange after the person reached the bank
    (each may have created an Item). An estimate: only the Plaid Dashboard
    knows the real count, and no Plaid API reports it."""
    if environment is None:
        return {"linked": 0, "active": 0, "unexchanged": 0}
    linked = session.scalar(
        select(func.count()).select_from(PlaidItem).where(PlaidItem.environment == environment)
    )
    active = session.scalar(
        select(func.count())
        .select_from(PlaidItem)
        .where(PlaidItem.environment == environment, PlaidItem.removed_at.is_(None))
    )
    unexchanged = session.scalar(
        select(func.count())
        .select_from(PlaidLinkSession)
        .where(
            PlaidLinkSession.environment == environment,
            PlaidLinkSession.purpose == NEW,
            PlaidLinkSession.state.in_((EXITED, DUPLICATE, FAILED, EXPIRED)),
            PlaidLinkSession.institution_id.is_not(None),
        )
    )
    return {
        "linked": int(linked or 0),
        "active": int(active or 0),
        "unexchanged": int(unexchanged or 0),
    }


def status(session: Session) -> dict[str, Any]:
    """What the Plaid card shows: whether keys are set (never the keys), the
    environment, the counts, the links Purser holds and the latest sessions."""
    values = appsettings.overrides()
    environment = values.get(KEY_ENVIRONMENT)
    environment = environment if environment in plaid.ENVIRONMENTS else None
    sessions = session.execute(
        select(PlaidLinkSession).order_by(PlaidLinkSession.created_at.desc()).limit(10)
    ).scalars()
    return {
        "configured": keys() is not None,
        "client_id_set": bool(values.get(KEY_CLIENT_ID)),
        "secret_set": bool(values.get(KEY_SECRET)),
        "environment": environment,
        "counts": item_counts(session, environment),
        "items": [item_view(session, item) for item in active_items(session)],
        "sessions": [session_view(s, None) for s in sessions],
    }


def item_view(session: Session, item: PlaidItem) -> dict[str, Any]:
    connection = session.get(Connection, item.connection_id)
    return {
        "connection_id": item.connection_id,
        "institution": item.institution_name,
        "environment": item.environment,
        "products": list(item.products or []),
        "billed_products": list(item.billed_products or []),
        "consent_expires_at": item.consent_expires_at,
        "linked_at": item.linked_at,
        "status": connection.status if connection else None,
    }


def session_view(
    link_session: PlaidLinkSession, viewer_token_id: uuid.UUID | None
) -> dict[str, Any]:
    """A session as the admin page reads it. The hosted URL is a short-lived
    bearer value: it goes only to an administrator's own browser sign-in
    (``viewer_token_id``; the routes admit no other), only while the session
    waits, and is never stored after it ends."""
    out: dict[str, Any] = {
        "id": link_session.id,
        "purpose": link_session.purpose,
        "connection_id": link_session.connection_id,
        "environment": link_session.environment,
        "state": link_session.state,
        "institution": link_session.institution_name,
        "accounts": link_session.accounts,
        "outcome": link_session.outcome,
        "expires_at": link_session.expires_at,
        "created_at": link_session.created_at,
        "finished_at": link_session.finished_at,
        "url": None,
    }
    if link_session.state == WAITING and viewer_token_id is not None:
        # Any administrator's own sign-in (the only callers) may continue a
        # waiting link, so it never waits out its expiry because the person
        # who started it signed out.
        out["url"] = link_session.hosted_url
    return out


# ---------------------------------------------------------------------------
# Link sessions
# ---------------------------------------------------------------------------


def _client_user_id() -> str:
    """Plaid's required end-user id: stable for the installation and opaque
    (an HMAC under the instance's own key), never a person's name or email."""
    return "purser-" + crypto.blind_index("plaid-client-user")[:32]


def _expiry(raw: Any, fallback: datetime) -> datetime:
    if isinstance(raw, str):
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
        except ValueError:
            pass
    return fallback


def start_link(
    session: Session,
    *,
    purpose: str,
    connection_id: uuid.UUID | None,
    confirm: bool,
    actor_token_id: uuid.UUID | None,
    client: httpx.Client | None = None,
) -> tuple[PlaidLinkSession, str]:
    """Create a Hosted Link session; returns it and its URL (the only time the
    URL leaves the server besides the creator's own reads)."""
    found = _require_keys()
    if purpose not in (NEW, REPAIR):
        raise PlaidLinkError("purpose must be new or repair")
    body: dict[str, Any] = {
        "client_name": CLIENT_NAME,
        "language": "en",
        "country_codes": COUNTRY_CODES,
        "user": {"client_user_id": _client_user_id()},
        "hosted_link": {"url_lifetime_seconds": URL_LIFETIME_SECONDS},
    }
    connection: Connection | None = None
    if purpose == NEW:
        if connection_id is not None:
            raise PlaidLinkError("a new link names no connection; repair one instead")
        if not confirm:
            raise PlaidLinkError(
                "confirm first: a link started can use one of your Plaid Items for good"
            )
        # One new link at a time: the transaction-scoped lock makes a second
        # request (a double click, a second tab) wait for the first one's
        # commit and then see its session, before it asks Plaid for
        # anything. The unique partial index backs it up.
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext('purser.plaid.new_link'))"))
        open_new = session.scalar(
            select(func.count())
            .select_from(PlaidLinkSession)
            .where(PlaidLinkSession.purpose == NEW, PlaidLinkSession.state == WAITING)
        )
        if open_new:
            raise PlaidLinkError(
                "a new Plaid link is already waiting; finish it or let it expire first",
                conflict=True,
            )
        body.update(
            products=PRODUCTS,
            additional_consented_products=ADDITIONAL_PRODUCTS,
            transactions={"days_requested": TRANSACTIONS_DAYS_REQUESTED},
        )
    else:
        if connection_id is None:
            raise PlaidLinkError("a repair names the Plaid link to repair")
        connection = session.get(Connection, connection_id)
        item = session.get(PlaidItem, connection_id)
        if connection is None or connection.provider != plaid_provider.NAME or item is None:
            raise PlaidLinkError("that connection is not a Plaid link")
        if item.removed_at is not None or connection.credential_enc is None:
            raise PlaidLinkError("that Plaid link was removed; it cannot be repaired")
        if item.environment != found.environment:
            raise PlaidLinkError("that Plaid link belongs to another environment")
        body["access_token"] = plaid_provider.PROVIDER.credential(connection)
    try:
        created = plaid.call(found, "/link/token/create", body, client=client)
    except plaid.PlaidError as exc:
        raise PlaidLinkError(f"Plaid did not start the link: {exc}") from None
    url = created.get("hosted_link_url") if isinstance(created, dict) else None
    token = created.get("link_token") if isinstance(created, dict) else None
    if not (isinstance(url, str) and url.startswith("https://") and isinstance(token, str)):
        raise PlaidLinkError("Plaid's answer carried no Hosted Link address")
    now = datetime.now(UTC)
    link_session = PlaidLinkSession(
        purpose=purpose,
        connection_id=connection.id if connection is not None else None,
        environment=found.environment,
        state=WAITING,
        link_token=token,
        hosted_url=url,
        expires_at=_expiry(
            created.get("expiration"), now + timedelta(seconds=URL_LIFETIME_SECONDS)
        ),
        created_by=actor_token_id,
    )
    session.add(link_session)
    try:
        with session.begin_nested():
            session.flush()
    except IntegrityError:
        raise PlaidLinkError(
            "a new Plaid link is already waiting; finish it or let it expire first",
            conflict=True,
        ) from None
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="plaid.link_start",
        entity_type="plaid_link_session",
        entity_id=link_session.id,
        after={
            "purpose": purpose,
            "environment": found.environment,
            **({"connection_id": str(connection.id)} if connection is not None else {}),
        },
    )
    return link_session, url


def _finished(link_sessions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The session to act on: the first finished one that added an Item, else
    the newest finished one."""
    done = [s for s in link_sessions if isinstance(s, dict) and s.get("finished_at")]
    for candidate in done:
        results = _dict(candidate.get("results"))
        if results.get("item_add_results"):
            return candidate
    return done[-1] if done else None


def _institution_of(found: dict[str, Any]) -> tuple[str | None, str | None]:
    results = _dict(found.get("results"))
    for added in results.get("item_add_results") or []:
        institution = added.get("institution") if isinstance(added, dict) else None
        if isinstance(institution, dict):
            return institution.get("institution_id"), institution.get("name")
    exit_ = _dict(found.get("exit"))
    meta = _dict(exit_.get("metadata"))
    institution = meta.get("institution") if isinstance(meta.get("institution"), dict) else None
    if institution:
        return institution.get("institution_id"), institution.get("name")
    for event in found.get("events") or []:
        event_meta = _dict(_dict(event).get("event_metadata"))
        if event_meta.get("institution_id"):
            return event_meta.get("institution_id"), event_meta.get("institution_name")
    return None, None


def _end(
    session: Session,
    link_session: PlaidLinkSession,
    state: str,
    *,
    outcome: str | None = None,
    finished_at: datetime | None = None,
) -> None:
    link_session.state = state
    link_session.outcome = outcome
    link_session.finished_at = finished_at or datetime.now(UTC)
    link_session.link_token = None  # bearer values end with the session
    link_session.hosted_url = None
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="plaid.link_end",
        entity_type="plaid_link_session",
        entity_id=link_session.id,
        after={
            "purpose": link_session.purpose,
            "state": state,
            "outcome": outcome,
            "institution": link_session.institution_name,
            **(
                {"connection_id": str(link_session.connection_id)}
                if link_session.connection_id
                else {}
            ),
        },
    )


def _account_key(account: dict[str, Any]) -> tuple[str, str, str, str] | None:
    """What identifies an account across two links of one login, as Plaid's
    duplicate-Item guidance compares them: name, last digits, type and
    subtype. None when the name or the digits are unknown."""
    name, mask = account.get("name"), account.get("mask")
    if not name or not mask:
        return None
    return (str(name), str(mask), str(account.get("type") or ""), str(account.get("subtype") or ""))


def _same_login(
    session: Session, institution_id: str | None, added: dict[str, Any]
) -> uuid.UUID | None:
    """The connection of a link Purser holds that this new one duplicates:
    the same institution and an account both list (name, last digits, type
    and subtype). Each link's accounts are stored with it at the exchange and
    on every sync that lists them, so a held link whose latest sync got no
    account list (a login error, an outage) still compares by what it had.
    Nothing known about either side is never a match: an unknown login is
    linked, not refused."""
    if not institution_id:
        return None
    new_keys = {
        key
        for key in (_account_key(a) for a in added.get("accounts") or [] if isinstance(a, dict))
        if key is not None
    }
    if not new_keys:
        return None
    for item in active_items(session):
        if item.institution_id != institution_id:
            continue
        held = {
            key
            for key in (_account_key(a) for a in item.accounts or [] if isinstance(a, dict))
            if key is not None
        }
        if new_keys & held:
            return item.connection_id
    return None


def advance(
    session: Session,
    link_session_id: uuid.UUID,
    *,
    client: httpx.Client | None = None,
    force: bool = False,
) -> PlaidLinkSession:
    """Ask Plaid how a waiting session stands and act on it. Locked, so the
    admin page and the scheduler never exchange one session twice."""
    link_session = session.execute(
        select(PlaidLinkSession).where(PlaidLinkSession.id == link_session_id).with_for_update()
    ).scalar_one_or_none()
    if link_session is None:
        raise PlaidLinkError("no such Plaid link session")
    if link_session.state != WAITING:
        return link_session
    if not force and time.monotonic() - _last_polled.get(link_session.id, 0.0) < MIN_POLL_SECONDS:
        return link_session
    _last_polled[link_session.id] = time.monotonic()
    found_keys = keys()
    if found_keys is None or found_keys.environment != link_session.environment:
        _end(session, link_session, FAILED, outcome="keys_changed")
        return link_session
    assert link_session.link_token is not None  # CHECK: a waiting session holds its token
    try:
        answer = plaid.call(
            found_keys, "/link/token/get", {"link_token": link_session.link_token}, client=client
        )
    except plaid.PlaidError as exc:
        if retryable(exc):
            return link_session  # ask again on the next poll
        _end(session, link_session, FAILED, outcome=exc.error_code or exc.error_type)
        return link_session
    found = _finished(list(answer.get("link_sessions") or []))
    now = datetime.now(UTC)
    if found is None:
        if now > link_session.expires_at + EXPIRY_GRACE:
            _end(session, link_session, EXPIRED, outcome="url_expired")
        return link_session
    institution_id, institution_name = _institution_of(found)
    link_session.institution_id = institution_id
    link_session.institution_name = institution_name
    finished_at = _expiry(found.get("finished_at"), now)
    results = _dict(found.get("results"))
    added = [a for a in results.get("item_add_results") or [] if isinstance(a, dict)]
    if added:
        link_session.accounts = len(added[0].get("accounts") or [])
    if link_session.purpose == REPAIR:
        # Never an exchange on a repair (amendment 2): the finished update
        # session may still carry a public token; it is ignored.
        if added:
            _end(session, link_session, REPAIRED, finished_at=finished_at)
            _after_repair(session, link_session)
        else:
            _end(
                session, link_session, EXITED, outcome=_exit_status(found), finished_at=finished_at
            )
        return link_session
    if not added:
        _end(session, link_session, EXITED, outcome=_exit_status(found), finished_at=finished_at)
        return link_session
    duplicate = _same_login(session, institution_id, added[0])
    if duplicate is not None:
        link_session.connection_id = duplicate
        _end(session, link_session, DUPLICATE, outcome="already_linked", finished_at=finished_at)
        return link_session
    public_token = added[0].get("public_token")
    if not isinstance(public_token, str):
        _end(session, link_session, FAILED, outcome="no_public_token", finished_at=finished_at)
        return link_session
    if now > finished_at + PUBLIC_TOKEN_LIFETIME:
        _end(session, link_session, FAILED, outcome="public_token_expired", finished_at=finished_at)
        return link_session
    try:
        exchanged = plaid.call(
            found_keys, "/item/public_token/exchange", {"public_token": public_token}, client=client
        )
    except plaid.PlaidError as exc:
        if retryable(exc):
            return link_session  # the public token is good for 30 minutes: next poll
        _end(
            session,
            link_session,
            FAILED,
            outcome=exc.error_code or exc.error_type,
            finished_at=finished_at,
        )
        return link_session
    access_token = exchanged.get("access_token")
    item_id = exchanged.get("item_id")
    if not (isinstance(access_token, str) and isinstance(item_id, str)):
        _end(session, link_session, FAILED, outcome="bad_exchange", finished_at=finished_at)
        return link_session
    held = session.execute(
        select(PlaidItem).where(PlaidItem.item_id == item_id)
    ).scalar_one_or_none()
    if held is not None:
        link_session.connection_id = held.connection_id
        _end(session, link_session, DUPLICATE, outcome="same_item", finished_at=finished_at)
        return link_session
    # The access token exists only here until it is committed: store the link
    # and commit it at once, in its own transaction, before anything else can
    # fail (the first sync runs afterwards, in another one).
    link_session_id = link_session.id
    try:
        connection = _create_connection(
            session,
            access_token=access_token,
            item_id=item_id,
            institution_id=institution_id,
            institution_name=institution_name,
            environment=found_keys.environment,
            actor_token_id=link_session.created_by,
            accounts=_link_accounts(added[0]),
        )
        link_session.connection_id = connection.id
        _end(session, link_session, LINKED, finished_at=finished_at)
        session.commit()
    except Exception:
        session.rollback()
        return _not_stored(session, link_session_id, item_id, institution_name, finished_at)
    _first_sync(session, connection, client=client)
    refreshed = session.get(PlaidLinkSession, link_session_id)
    assert refreshed is not None
    return refreshed


def retryable(exc: plaid.PlaidError) -> bool:
    """A failure worth asking again: no answer (transport), a rate limit, or
    Plaid's own 5xx. Anything else is a definite refusal."""
    return (
        exc.rate_limited
        or exc.error_type in ("TRANSPORT", "INVALID_RESPONSE")
        or (exc.status is not None and exc.status >= 500)
    )


def _link_accounts(added: dict[str, Any]) -> list[dict[str, Any]]:
    """The accounts a finished Link session lists, as ``plaid_items.accounts``
    keeps them (no balance date until the first sync)."""
    return [
        {
            "account_id": a.get("id"),
            "name": a.get("name"),
            "mask": a.get("mask"),
            "type": a.get("type"),
            "subtype": a.get("subtype"),
            "currency": None,
            "balance_date": None,
        }
        for a in added.get("accounts") or []
        if isinstance(a, dict)
    ]


def _not_stored(
    session: Session,
    link_session_id: uuid.UUID,
    item_id: str,
    institution_name: str | None,
    finished_at: datetime,
) -> PlaidLinkSession:
    """Plaid exchanged the public token but Purser could not store the link.
    It never exchanges again (a second exchange could orphan the Item); it
    says which Item an operator removes in the Plaid Dashboard, in the log
    (never the token) and on the session the admin page shows.

    The rollback released the row's lock while it still read ``waiting``, so
    another poll (the minute job, another administrator) may have taken it in
    that gap, exchanged and stored the link: re-locked, a session that no
    longer waits is left as that poll ended it, with no log line."""
    link_session = session.execute(
        select(PlaidLinkSession).where(PlaidLinkSession.id == link_session_id).with_for_update()
    ).scalar_one()
    if link_session.state != WAITING:
        session.commit()
        return link_session
    log.error(
        "plaid link exchanged but not stored",
        item_id=item_id,
        institution=institution_name,
        what_to_do="remove this Item in the Plaid Dashboard, then link the institution again",
    )
    _end(
        session,
        link_session,
        FAILED,
        outcome=f"not_stored: remove Item {item_id} in the Plaid Dashboard",
        finished_at=finished_at,
    )
    session.commit()
    return link_session


def _exit_status(found: dict[str, Any]) -> str:
    exit_ = _dict(found.get("exit"))
    error = exit_.get("error") if isinstance(exit_.get("error"), dict) else None
    if error and error.get("error_code"):
        return str(error["error_code"])
    meta = _dict(exit_.get("metadata"))
    return str(meta.get("status") or "exited")


def _create_connection(
    session: Session,
    *,
    access_token: str,
    item_id: str,
    institution_id: str | None,
    institution_name: str | None,
    environment: str,
    actor_token_id: uuid.UUID | None,
    accounts: list[dict[str, Any]] | None = None,
) -> Connection:
    connection = Connection(
        provider=plaid_provider.NAME, credential_enc=crypto.encrypt(access_token)
    )
    session.add(connection)
    session.flush()
    session.add(
        PlaidItem(
            connection_id=connection.id,
            item_id=item_id,
            institution_id=institution_id,
            institution_name=institution_name,
            environment=environment,
            products=list(PRODUCTS),
            accounts=list(accounts or []),
        )
    )
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="connection.create",
        entity_type="connection",
        entity_id=connection.id,
        after={"provider": plaid_provider.NAME, "institution": institution_name},
    )
    return connection


def _first_sync(session: Session, connection: Connection, *, client: httpx.Client | None) -> None:
    """The link's first sync (after a new link or a repair), in its own
    transaction after what came before is committed: a failed or crashed
    sync leaves the link stored, and the scheduled sync picks it up. A sync
    that fails cleanly keeps its ``sync.failed`` event and status, as for
    any sync."""
    from purser.feed import service

    connection_id = connection.id
    session.commit()
    try:
        service.sync_connection(
            session, connection_id=connection_id, actor_token_id=None, client=client
        )
        session.commit()
    except service.FeedError:
        session.commit()
        log.warning(
            "first Plaid sync failed; the next sync retries", connection_id=str(connection_id)
        )
    except Exception:
        session.rollback()
        log.exception(
            "first Plaid sync crashed; the next sync retries", connection_id=str(connection_id)
        )


def _after_repair(session: Session, link_session: PlaidLinkSession) -> None:
    assert link_session.connection_id is not None
    audit.record(
        session,
        actor_token_id=link_session.created_by,
        action="connection.repair",
        entity_type="connection",
        entity_id=link_session.connection_id,
        after={"provider": plaid_provider.NAME, "institution": link_session.institution_name},
    )
    connection = session.get(Connection, link_session.connection_id)
    if connection is not None:
        _first_sync(session, connection, client=None)


def advance_open(*, client: httpx.Client | None = None) -> None:
    """The scheduler's minute job: move every waiting session on, so a
    finished link is exchanged inside the public token's 30 minutes even when
    the admin page was closed."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        ids = list(
            session.execute(
                select(PlaidLinkSession.id).where(PlaidLinkSession.state == WAITING)
            ).scalars()
        )
        for link_session_id in ids:
            try:
                advance(session, link_session_id, client=client, force=True)
                session.commit()
            except Exception:
                session.rollback()
                log.exception("Plaid link poll failed", link_session_id=str(link_session_id))


# ---------------------------------------------------------------------------
# Removal and token rotation
# ---------------------------------------------------------------------------


def _plaid_connection(session: Session, connection_id: uuid.UUID) -> tuple[Connection, PlaidItem]:
    connection = session.get(Connection, connection_id)
    item = session.get(PlaidItem, connection_id)
    if connection is None or connection.provider != plaid_provider.NAME or item is None:
        raise PlaidLinkError("that connection is not a Plaid link")
    return connection, item


def remove_item(
    session: Session,
    *,
    connection_id: uuid.UUID,
    confirm: bool,
    actor_token_id: uuid.UUID | None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """``/item/remove``, then clear the token, unmap the Item's accounts and
    keep the connection (``disabled``) and its ``plaid_items`` row (removed),
    so Purser's count stays true. An Item Plaid no longer has
    (``ITEM_NOT_FOUND``) is removed in Purser too."""
    from purser.holdings import service as holdings_service

    if not confirm:
        raise PlaidLinkError(
            "confirm first: removing stops this link for good; on a Trial plan it does not "
            "give the Item back"
        )
    connection, item = _plaid_connection(session, connection_id)
    if item.removed_at is not None:
        raise PlaidLinkError("that Plaid link is already removed", conflict=True)
    found_keys = _require_keys()
    plaid_answer = "removed"
    if connection.credential_enc is not None:
        try:
            plaid.call(
                found_keys,
                "/item/remove",
                {"access_token": plaid_provider.PROVIDER.credential(connection)},
                client=client,
            )
        except plaid.PlaidError as exc:
            if exc.error_code != "ITEM_NOT_FOUND":
                raise PlaidLinkError(f"Plaid did not remove the link: {exc}") from None
            plaid_answer = "already_gone"
    unmapped = []
    for account in session.execute(
        select(Account).where(Account.connection_id == connection.id).order_by(Account.id)
    ).scalars():
        holdings_service.end_period_unmapped(session, account, actor_token_id=actor_token_id)
        before = {"external_id": account.external_id, "connection_id": str(connection.id)}
        account.external_id = None
        account.connection_id = None
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="account.unmap",
            entity_type="account",
            entity_id=account.id,
            before=before,
            after={"external_id": None, "connection_id": None, "reason": "plaid_link_removed"},
        )
        unmapped.append(account.path)
    connection.credential_enc = None
    connection.status = "disabled"
    item.removed_at = datetime.now(UTC)
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="connection.remove",
        entity_type="connection",
        entity_id=connection.id,
        after={
            "provider": plaid_provider.NAME,
            "institution": item.institution_name,
            "plaid": plaid_answer,
            "unmapped_accounts": unmapped,
        },
    )
    return {"connection_id": connection.id, "plaid": plaid_answer, "unmapped_accounts": unmapped}


def rotate_token(
    session: Session,
    *,
    connection_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
    client: httpx.Client | None = None,
) -> None:
    """``/item/access_token/invalidate``: Plaid issues a new access token and
    the old one stops working at once (after a suspected database leak)."""
    connection, item = _plaid_connection(session, connection_id)
    if item.removed_at is not None or connection.credential_enc is None:
        raise PlaidLinkError("that Plaid link was removed")
    found_keys = _require_keys()
    try:
        answer = plaid.call(
            found_keys,
            "/item/access_token/invalidate",
            {"access_token": plaid_provider.PROVIDER.credential(connection)},
            client=client,
        )
    except plaid.PlaidError as exc:
        raise PlaidLinkError(f"Plaid did not rotate the token: {exc}") from None
    new_token = answer.get("new_access_token")
    item_id, institution = item.item_id, item.institution_name
    if not isinstance(new_token, str) or not new_token:
        log.error(
            "plaid token rotation answered without a token",
            item_id=item_id,
            institution=institution,
            what_to_do="the old token may no longer work: sync the link; if it fails, remove "
            "this Item in the Plaid Dashboard and link the institution again",
        )
        raise PlaidLinkError("Plaid's answer carried no new access token")
    # The old token is dead from here: store the new one and commit at once.
    try:
        connection.credential_enc = crypto.encrypt(new_token)
        session.flush()
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="connection.rotate_token",
            entity_type="connection",
            entity_id=connection.id,
            after={"provider": plaid_provider.NAME, "institution": institution},
        )
        session.commit()
    except Exception:
        session.rollback()
        log.error(
            "plaid token rotated but not stored",
            item_id=item_id,
            institution=institution,
            what_to_do="Purser's stored token no longer works and Repair needs it: remove this "
            "Item in the Plaid Dashboard, then link the institution again",
        )
        raise PlaidLinkError(
            f"Plaid rotated the token but Purser could not store it: remove Item {item_id} "
            "in the Plaid Dashboard and link the institution again"
        ) from None


def record_item_facts(session: Session, connection: Connection, bundle: dict[str, Any]) -> None:
    """Keep what a sync learned about the Item on its row: the accounts Plaid
    listed (for the duplicate check and for a later sync that gets no list),
    what Plaid bills and the consent expiry (read by the Plaid card)."""
    item = session.get(PlaidItem, connection.id)
    listed = plaid_provider.known_accounts(bundle)
    if item is not None and listed is not None:
        item.accounts = listed
    call = plaid_provider._call(bundle, plaid_provider.ITEM_GET)
    body = plaid_provider._body(call)
    facts = body.get("item") if isinstance(body.get("item"), dict) else None
    if item is None or facts is None:
        return
    billed = facts.get("billed_products")
    if isinstance(billed, list):
        item.billed_products = [str(p) for p in billed]
    item.consent_expires_at = plaid_provider._instant(facts.get("consent_expiration_time"))
    if facts.get("institution_name") and not item.institution_name:
        item.institution_name = str(facts["institution_name"])
    history = plaid_provider.history_info(bundle)
    fetched = plaid_provider._instant(bundle.get("fetched_at"))
    if history is not None and history.get("status") == plaid_provider.LISTED:
        # A whole answer to the investment-transactions call: later syncs ask
        # for the overlap behind it once the full-window period ends.
        if fetched is not None:
            item.transactions_through = fetched
        item.history_partial_count = 0
        item.history_retry_after = None
    elif history is not None and history.get("status") in (
        plaid_provider.PARTIAL,
        plaid_provider.FAILED,
    ):
        # Not whole (more rows than one sync reads, a rate limit part way, a
        # refusal): the next attempt waits, doubling from an hour to a week,
        # so a window that never completes is not pulled on every sync.
        back_off_history(item, fetched)


def back_off_history(item: PlaidItem, fetched: datetime | None) -> None:
    """Count an investment-transactions answer that was not whole, or that
    Purser could not import (``service._sync_plaid``), and make the next
    attempt wait: an hour, doubling, at most ``HISTORY_RETRY_MAX_DAYS``."""
    item.history_partial_count = (item.history_partial_count or 0) + 1
    if fetched is not None:
        item.history_retry_after = fetched + min(
            timedelta(hours=2 ** (item.history_partial_count - 1)),
            timedelta(days=HISTORY_RETRY_MAX_DAYS),
        )


def history_pending(item: PlaidItem | None, history: dict[str, Any] | None) -> bool:
    """Whether a Plaid link's investment history may still be arriving (#688
    slice 2): its latest answer was not whole (PRODUCT_NOT_READY, a paging
    that stopped early, a refusal), an answer since the last whole one was
    not whole or could not be imported (the back-off is counting, #1013), or
    Purser is still in the period it asks for the whole window. Never the
    opposite claim: no answer from Plaid says a history is complete without
    a webhook."""
    if item is None:
        return False
    if history is not None and history.get("status") != plaid_provider.LISTED:
        return True
    if (item.history_partial_count or 0) > 0:
        return True
    return datetime.now(UTC) < item.history_pull_until


def extend_history_pull(session: Session, connection_id: uuid.UUID) -> None:
    """An account of a Plaid link was mapped: the next seven days' syncs ask
    for the whole 24-month window again, so the account's history reaches it
    even when the link's full-window period is over (#688 slice 2)."""
    item = session.get(PlaidItem, connection_id)
    if item is None:
        return
    until = datetime.now(UTC) + timedelta(days=HISTORY_PULL_DAYS)
    if item.history_pull_until < until:
        item.history_pull_until = until
        session.flush()


def ask_whole_window_once(session: Session, connection_id: uuid.UUID) -> None:
    """The next sync asks for the whole 24-month window once (#688 slice 2):
    an account's history just landed, and the next answer is the first since
    then. Purser forgets its last whole answer, which is what makes the next
    window whole; the answer sets it again."""
    item = session.get(PlaidItem, connection_id)
    if item is not None:
        item.transactions_through = None
        item.history_retry_after = None
        session.flush()
