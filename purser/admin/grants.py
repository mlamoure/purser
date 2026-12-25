"""Signed-in devices: OAuth grants (#1330, DESIGN §9, decisions 313-316).

Purser is an OAuth 2.1 authorization server for its own API. Every signed-in
device is a grant (``oauth_grants``): a browser's sign-in is a ``purser-web``
grant that owns its cookie session, and a native client's is a grant reached
through ``/oauth/authorize`` and ``/oauth/token`` (``purser.admin.oauth``).
A grant's access tokens are ordinary ``api_tokens`` rows of kind ``session``,
so origin attribution stays HUMAN and audit is unchanged.

Revoking a grant expires its tokens in the same transaction and publishes an
``access_revoked`` notice on the live channel (``purser.agent_ui
.live_listener``), delivered on commit to every serve process, so a socket
authenticated by one of those tokens can close at once (``REVOKED_NOTICE``).
"""

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, exists, or_, select, update
from sqlalchemy.orm import Session

from purser import appsettings, audit
from purser.admin import security
from purser.models import ApiToken, OAuthGrant, User

# The first-party clients, pre-registered and public (no secret). A client
# whose ``redirect_paths`` is empty cannot use /oauth/authorize: the web app
# gets its grant from its own sign-in.
WEB = "purser-web"
LINUX = "purser-linux"
MAC = "purser-mac"


@dataclass(frozen=True)
class Client:
    client_id: str
    name: str
    # Loopback redirect paths (RFC 8252 section 7.3): the client listens on
    # http://127.0.0.1:<any port><path> or http://[::1]:<any port><path>.
    redirect_paths: tuple[str, ...] = ()


CLIENTS: dict[str, Client] = {
    WEB: Client(WEB, "Purser web app"),
    LINUX: Client(LINUX, "Purser for Linux", redirect_paths=("/callback",)),
    MAC: Client(MAC, "Purser for Mac", redirect_paths=("/callback",)),
}

ACCESS_TOKEN_TTL = timedelta(minutes=15)
# An authorization code is exchanged by the client a moment after the browser
# redirects to it; a short life bounds an intercepted one (OAuth 2.1 4.1.2).
CODE_TTL = timedelta(seconds=60)
# A refresh token is ``purser_rt_<family>.<secret>`` (decision 313). The
# family is random, fixed for the grant's life and never shown apart from
# inside its refresh tokens; the grant keeps only the current secret's hash.
# A known family with any other secret is an earlier token presented again,
# however long ago: reuse, which revokes the grant.
REFRESH_PREFIX = "purser_rt_"
DEVICE_NAME_MAX = 100
DEFAULT_DEVICE_NAME = "Unnamed device"
WEB_DEVICE_NAME = "Web browser"
# The live-channel notice a revocation publishes: {"type": REVOKED_NOTICE,
# "grant_ids": [...], "token_ids": [...]}. A socket whose token is listed
# closes; the browser socket already re-checks its token on every notice.
REVOKED_NOTICE = "access_revoked"
# Published by every refresh: {"type": ROTATED_NOTICE, "token_ids": [row id]}.
# The row now holds a new access token; a socket opened with the replaced one
# closes (4401) and the client opens it again with its new token.
ROTATED_NOTICE = "access_rotated"

_VERIFIER = re.compile(r"[A-Za-z0-9\-._~]{43,128}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")


class OAuthError(Exception):
    """An RFC 6749 section 5.2 error answer: ``error`` is the code,
    ``description`` a fixed human sentence that never echoes a token."""

    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


@dataclass(frozen=True)
class Issued:
    access_token: str
    access_token_id: uuid.UUID
    refresh_token: str
    expires_in: int
    scope: str


def _now() -> datetime:
    return datetime.now(UTC)


def grant_ttl() -> timedelta:
    """A native grant's sliding lifetime (``PURSER_GRANT_TTL_DAYS``)."""
    return timedelta(days=appsettings.effective().grant_ttl_days)


def session_scopes(user: User) -> list[str]:
    """What a person's sign-in carries: their own authority (decision 122)."""
    scopes = [security.SCOPE_READ, security.SCOPE_WRITE]
    return [*scopes, security.SCOPE_ADMIN] if user.role == "admin" else scopes


def from_browser(session: Session, token: ApiToken) -> bool:
    """Recognize web grants and independently scoped API credentials."""
    if token.kind == "api":
        return True
    if token.kind != "session":
        return False  # a kind added later fails closed until it is decided
    grant = session.get(OAuthGrant, token.grant_id) if token.grant_id is not None else None
    return grant is not None and grant.client_id == WEB


def has_role_access(session: Session, token: ApiToken) -> bool:
    """Only a signed-in person's explicit approval extends a device grant.
    API tokens still depend on their own scopes. Unknown clients fail closed.
    """
    if from_browser(session, token):
        return True
    if token.kind != "session" or token.grant_id is None:
        return False
    grant = session.get(OAuthGrant, token.grant_id)
    return (
        grant is not None
        and grant.client_id in CLIENTS
        and grant.user_id == token.user_id
        and grant.role_access
        and is_live(session, grant)
    )


def acts_as_admin(session: Session, token: ApiToken) -> bool:
    """The admin scope on a credential allowed to administer (decision 420):
    what a route or tool that lets an admin do more than others asks."""
    return security.is_admin(token.scopes) and has_role_access(session, token)


def clean_device_name(name: str | None, default: str = DEFAULT_DEVICE_NAME) -> str:
    """A device name as stored: control characters dropped, whitespace
    collapsed, at most ``DEVICE_NAME_MAX`` characters, never empty."""
    text = "".join(ch if ch.isprintable() else " " for ch in (name or ""))
    text = " ".join(text.split())[:DEVICE_NAME_MAX].strip()
    return text or default


_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"))
_SYSTEMS = (
    ("Windows", "Windows"),
    ("Android", "Android"),
    ("iPhone", "iOS"),
    ("iPad", "iPadOS"),
    ("Mac OS X", "macOS"),
    ("CrOS", "ChromeOS"),
    ("Linux", "Linux"),
)


def device_from_user_agent(user_agent: str | None) -> str:
    """A browser sign-in's device name, read from its User-Agent: "Firefox
    on Linux". Only a label for the person to recognise; editable later."""
    ua = user_agent or ""
    browser = next((name for mark, name in _BROWSERS if mark in ua), None)
    if browser is None:
        if "Chrome/" in ua or "CriOS/" in ua:
            browser = "Chrome"
        elif "Safari/" in ua:
            browser = "Safari"
    system = next((name for mark, name in _SYSTEMS if mark in ua), None)
    if browser and system:
        return f"{browser} on {system}"
    return browser or (f"Browser on {system}" if system else WEB_DEVICE_NAME)


def create_web(
    session: Session,
    *,
    user: User,
    scopes: list[str],
    device_name: str | None,
    expires_at: datetime,
) -> OAuthGrant:
    """The ``purser-web`` grant a browser sign-in creates; its session token
    is minted by the caller with ``grant_id`` set. Audited with the session's
    ``token.create`` and ``auth.login`` rows, which name the grant."""
    now = _now()
    grant = OAuthGrant(
        user_id=user.id,
        client_id=WEB,
        device_name=clean_device_name(device_name, WEB_DEVICE_NAME),
        scopes=scopes,
        activated_at=now,
        last_used_at=now,
        expires_at=expires_at,
    )
    session.add(grant)
    session.flush()
    return grant


def is_live(session: Session, grant: OAuthGrant, now: datetime | None = None) -> bool:
    """A grant is signed in: activated, not revoked, not expired, and for a
    browser grant its session still authenticates (idle window included)."""
    from purser.admin import service

    now = now or _now()
    if grant.activated_at is None or grant.revoked_at is not None or grant.expires_at <= now:
        return False
    if grant.client_id != WEB:
        return True
    tokens = session.execute(select(ApiToken).where(ApiToken.grant_id == grant.id)).scalars()
    return any(service.token_is_live(t, now) for t in tokens)


# --------------------------------------------------------------------------
# Revocation
# --------------------------------------------------------------------------


def _end(session: Session, grant_ids: list[uuid.UUID], now: datetime) -> list[uuid.UUID]:
    """Mark grants revoked, expire every live token of theirs, and publish the
    live notice (sent on commit). The grant rows are updated first: a refresh
    or code exchange holds its grant ``FOR UPDATE`` while it mints, so a
    token it adds is either visible to the token update below or minted
    after it saw the grant revoked and refused."""
    from purser.agent_ui.live_listener import publish

    if not grant_ids:
        return []
    session.execute(
        update(OAuthGrant)
        .where(OAuthGrant.id.in_(grant_ids), OAuthGrant.revoked_at.is_(None))
        .values(revoked_at=now)
        .execution_options(synchronize_session="fetch")
    )
    token_ids = list(
        session.execute(
            update(ApiToken)
            .where(
                ApiToken.grant_id.in_(grant_ids),
                or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now),
            )
            .values(expires_at=now)
            .returning(ApiToken.id)
            .execution_options(synchronize_session="fetch")
        ).scalars()
    )
    publish(
        session,
        {
            "type": REVOKED_NOTICE,
            "grant_ids": [str(g) for g in grant_ids],
            "token_ids": [str(t) for t in token_ids],
        },
    )
    return token_ids


def revoke(
    session: Session, grant: OAuthGrant, *, actor_token_id: uuid.UUID | None, reason: str
) -> None:
    """Revoke one grant: its refresh token stops working, its access tokens
    expire now, and its live sockets close. Audited ``oauth.grant_revoke``.
    A grant already revoked is left as it is."""
    if grant.revoked_at is not None:
        return
    now = _now()
    ended = _end(session, [grant.id], now)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="oauth.grant_revoke",
        entity_type="oauth_grant",
        entity_id=grant.id,
        before={"revoked_at": None},
        after={
            "revoked_at": now.isoformat(),
            "reason": reason,
            "client_id": grant.client_id,
            "device_name": grant.device_name,
            "user_id": str(grant.user_id),
            "tokens_ended": len(ended),
        },
    )


def end_for_user(
    session: Session, user_id: uuid.UUID, *, keep_grant_id: uuid.UUID | None = None
) -> int:
    """Revoke every live grant of a user but ``keep_grant_id`` (a password
    change or reset, decision 314), an authorization code not yet exchanged
    included. Unaudited here: the caller's own row
    (``user.password_change``, ``user.password_reset``, ``user.password_reset_issue``)
    records how many ended. Returns that number."""
    now = _now()
    stmt = select(OAuthGrant).where(
        OAuthGrant.user_id == user_id,
        OAuthGrant.revoked_at.is_(None),
        OAuthGrant.expires_at > now,
    )
    if keep_grant_id is not None:
        stmt = stmt.where(OAuthGrant.id != keep_grant_id)
    candidates = session.execute(stmt.with_for_update()).scalars().all()
    live = sum(1 for g in candidates if is_live(session, g, now))
    # A browser grant whose session already idled out is ended too, without
    # counting: the person saw it gone already.
    _end(session, [g.id for g in candidates], now)
    return live


# --------------------------------------------------------------------------
# Authorization code + PKCE (RFC 6749 4.1, RFC 7636, OAuth 2.1)
# --------------------------------------------------------------------------


def _hash(raw: str) -> str:
    return security.hash_token(raw)


def pkce_matches(verifier: str, challenge: str) -> bool:
    """RFC 7636 4.6 with S256, the only method Purser accepts."""
    if not _VERIFIER.fullmatch(verifier):
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed.encode(), challenge.encode())


def valid_challenge(challenge: str) -> bool:
    """An S256 challenge is a base64url SHA-256 digest: 43 characters."""
    return _CHALLENGE.fullmatch(challenge) is not None


def issue_code(
    session: Session,
    *,
    user: User,
    client: Client,
    device_name: str,
    redirect_uri: str,
    code_challenge: str,
    actor_token_id: uuid.UUID,
    role_access: bool = False,
) -> str:
    """The person consented: create the grant, waiting for its code to be
    exchanged, and return the code (shown only in the redirect). Audited
    ``oauth.grant_create`` under the browser session that consented."""
    raw = secrets.token_urlsafe(32)
    grant = OAuthGrant(
        user_id=user.id,
        client_id=client.client_id,
        device_name=clean_device_name(device_name),
        scopes=session_scopes(user),
        role_access=role_access,
        expires_at=_now() + CODE_TTL,
        code_hash=_hash(raw),
        code_challenge=code_challenge,
        redirect_uri=redirect_uri,
    )
    session.add(grant)
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="oauth.grant_create",
        entity_type="oauth_grant",
        entity_id=grant.id,
        after={
            "client_id": client.client_id,
            "role_access": role_access,
            "device_name": grant.device_name,
            "user_id": str(user.id),
        },
    )
    return raw


def _mint(session: Session, grant: OAuthGrant, now: datetime) -> Issued:
    """A fresh access token and refresh token for a live grant, which the
    caller holds ``FOR UPDATE``. The grant's lifetime slides from now.

    A grant has ONE access-token row (decision 313): the code exchange
    creates it (``token.create``, then the caller's ``auth.login``) and every
    refresh replaces its token and pushes its expiry in place, writing no
    audit row and no new row, so a device is one actor in the audit log for
    its whole life and a refresh is upkeep like ``last_used_at``. The
    previous access token stops working at once, and anything bound to it
    (a live socket, an MCP event subscription) ends: a refresh publishes
    ``ROTATED_NOTICE`` and the client re-authenticates with the new token. If
    the hourly cleanup removed the row (unused and idle), a refresh creates
    it again."""
    from purser.admin import service
    from purser.agent_ui.live_listener import publish

    user = session.get_one(User, grant.user_id)
    grant.scopes = session_scopes(user)
    grant.last_used_at = now
    grant.expires_at = now + grant_ttl()
    row = session.execute(
        select(ApiToken)
        .where(ApiToken.grant_id == grant.id)
        .order_by(ApiToken.created_at.desc())
        .limit(1)
        .with_for_update()
    ).scalar_one_or_none()
    if row is None:
        row, access = service.create_token(
            session,
            user=user,
            name=f"session:{grant.client_id}:{user.email}",
            scopes=list(grant.scopes),
            expires_at=now + ACCESS_TOKEN_TTL,
            kind="session",
            actor_token_id=None,
            grant_id=grant.id,
        )
        row.last_used_at = now
    else:
        access, row.token_hash = security.generate_token()
        row.scopes = list(grant.scopes)
        row.expires_at = now + ACCESS_TOKEN_TTL
        row.last_used_at = now
        publish(session, {"type": ROTATED_NOTICE, "token_ids": [str(row.id)]})
    if grant.refresh_family is None:
        grant.refresh_family = secrets.token_urlsafe(16)
    secret = secrets.token_urlsafe(32)
    grant.refresh_hash = _hash(secret)
    session.flush()
    return Issued(
        access_token=access,
        access_token_id=row.id,
        refresh_token=f"{REFRESH_PREFIX}{grant.refresh_family}.{secret}",
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
        scope=" ".join(grant.scopes),
    )


def _family(refresh_token: str) -> tuple[str, str] | None:
    """(family, secret) of a refresh token, or None when it is not one."""
    if not refresh_token.startswith(REFRESH_PREFIX):
        return None
    family, dot, secret = refresh_token.removeprefix(REFRESH_PREFIX).partition(".")
    if not dot or not family or not secret:
        return None
    return family, secret


_BAD_CODE = "the authorization code is invalid, expired or already used"
_BAD_REFRESH = "the refresh token is invalid, expired or revoked"


def exchange_code(
    session: Session, *, code: str, client_id: str, redirect_uri: str, code_verifier: str
) -> Issued:
    """``grant_type=authorization_code``. The code is single use: presenting
    it again revokes the grant it made and every token of it (RFC 6749
    4.1.2). A wrong client, redirect URI or verifier is ``invalid_grant`` and
    leaves the code alone. The caller commits even on ``OAuthError``: a
    revocation must stand."""
    grant = session.execute(
        select(OAuthGrant).where(OAuthGrant.code_hash == _hash(code)).with_for_update()
    ).scalar_one_or_none()
    if grant is None:
        raise OAuthError("invalid_grant", _BAD_CODE)
    if grant.activated_at is not None:
        if grant.revoked_at is None:
            audit.record(
                session,
                actor_token_id=None,
                action="oauth.code_reuse",
                entity_type="oauth_grant",
                entity_id=grant.id,
                after={"client_id": grant.client_id},
            )
            revoke(session, grant, actor_token_id=None, reason="code_reuse")
        raise OAuthError("invalid_grant", _BAD_CODE)
    now = _now()
    if grant.revoked_at is not None or grant.expires_at <= now:
        raise OAuthError("invalid_grant", _BAD_CODE)
    if grant.client_id != client_id or grant.redirect_uri != redirect_uri:
        raise OAuthError("invalid_grant", _BAD_CODE)
    assert grant.code_challenge is not None  # a code row carries its challenge (CHECK)
    if not pkce_matches(code_verifier, grant.code_challenge):
        raise OAuthError("invalid_grant", "the code_verifier does not match the code_challenge")
    grant.activated_at = now
    issued = _mint(session, grant, now)
    audit.record(
        session,
        actor_token_id=issued.access_token_id,
        action="auth.login",
        entity_type="user",
        entity_id=grant.user_id,
        after={"method": "oauth", "client_id": grant.client_id, "grant_id": str(grant.id)},
    )
    return issued


def refresh(session: Session, *, refresh_token: str, client_id: str) -> Issued:
    """``grant_type=refresh_token`` with rotation: the token presented is
    replaced by a new one. A token of a known family whose secret is not the
    current one is an earlier token presented again (one copy was stolen, or
    the client lost track), however long ago it was replaced: the whole grant
    is revoked (RFC 9700 4.14.2). The caller commits even on ``OAuthError``."""
    parts = _family(refresh_token)
    if parts is None:
        raise OAuthError("invalid_grant", _BAD_REFRESH)
    family, secret = parts
    grant = session.execute(
        select(OAuthGrant).where(OAuthGrant.refresh_family == family).with_for_update()
    ).scalar_one_or_none()
    if grant is None or grant.refresh_hash is None:
        raise OAuthError("invalid_grant", _BAD_REFRESH)
    if not hmac.compare_digest(_hash(secret).encode(), grant.refresh_hash.encode()):
        if grant.revoked_at is None:
            audit.record(
                session,
                actor_token_id=None,
                action="oauth.refresh_reuse",
                entity_type="oauth_grant",
                entity_id=grant.id,
                after={"client_id": grant.client_id},
            )
            revoke(session, grant, actor_token_id=None, reason="refresh_reuse")
        raise OAuthError("invalid_grant", _BAD_REFRESH)
    now = _now()
    if grant.client_id != client_id:
        raise OAuthError("invalid_grant", _BAD_REFRESH)
    if grant.revoked_at is not None or grant.activated_at is None or grant.expires_at <= now:
        raise OAuthError("invalid_grant", _BAD_REFRESH)
    return _mint(session, grant, now)


def revoke_by_token(session: Session, *, token: str, client_id: str) -> None:
    """RFC 7009: a refresh token (of the grant's family) or an access token of
    a grant issued to ``client_id`` revokes that whole grant (signing the
    device out). Any other token, or one of another client's grants, changes
    nothing: the endpoint answers 200 either way (RFC 7009 2.2)."""
    parts = _family(token)
    grant: OAuthGrant | None = None
    if parts is not None:
        grant = session.execute(
            select(OAuthGrant).where(OAuthGrant.refresh_family == parts[0]).with_for_update()
        ).scalar_one_or_none()
    else:
        grant_id = session.execute(
            select(ApiToken.grant_id).where(
                ApiToken.token_hash == _hash(token), ApiToken.grant_id.is_not(None)
            )
        ).scalar_one_or_none()
        if grant_id is not None:
            grant = session.execute(
                select(OAuthGrant).where(OAuthGrant.id == grant_id).with_for_update()
            ).scalar_one()
    if grant is not None and grant.client_id == client_id:
        revoke(session, grant, actor_token_id=None, reason="client_revoke")


def dead_unreferenced() -> ColumnElement[bool]:
    """The grants the hourly cleanup deletes: no token refers to them and they
    are over (revoked, expired, or a browser grant whose session is gone)."""
    return ~exists().where(ApiToken.grant_id == OAuthGrant.id) & or_(
        OAuthGrant.revoked_at.is_not(None),
        OAuthGrant.expires_at <= _now(),
        OAuthGrant.client_id == WEB,
    )
