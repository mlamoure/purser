"""Identity & access routes: bootstrap, login/logout, OIDC, users, tokens."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Self

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, or_, select, text

import purser
from purser import appsettings, audit, crypto, network
from purser.admin import disabling, grants, oauth, password, security, service, setup_code
from purser.admin.auth import (
    SESSION_COOKIE,
    AdminSessionToken,
    AdminToken,
    CurrentToken,
    PersonSessionToken,
)
from purser.admin.oidc import STATE_TTL_SECONDS, LoginAttempt, OidcClient, state_cookie
from purser.admin.throttle import LoginThrottle, LoginThrottled
from purser.config import get_settings
from purser.db import DbSession
from purser.live.topics import SETTINGS, TOKENS, WRITES, live, not_live
from purser.models import ApiToken, EncryptionCanary, User

auth_router = APIRouter(prefix="/auth", tags=["auth"])
users_router = APIRouter(prefix="/users", tags=["users"])
tokens_router = APIRouter(prefix="/tokens", tags=["tokens"])


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------


class SetupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=password.MIN_LENGTH)
    display_name: str | None = None
    setup_code: str = Field(
        min_length=1,
        max_length=64,
        description=(
            "The one-time setup code Purser prints to its log when it starts while no "
            "user exists (`docker compose logs purser | grep setup_code`). Case, spaces "
            "and hyphens are ignored."
        ),
    )


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str | None
    role: str
    has_password: bool
    has_oidc: bool
    # The provider the SSO link belongs to; null when unlinked, or for a
    # legacy link whose next sign-in records it (#429).
    oidc_issuer: str | None = None
    created_at: datetime
    # When the user's unused one-time code lapses, or lapsed (#785, #1556);
    # null when they have none, and always on the caller's own row (#870).
    # Filled by GET /users only.
    password_reset_expires_at: datetime | None = None
    # When an administrator disabled the person (#1711); null while enabled.
    disabled_at: datetime | None = None
    # The names of the person's live API tokens, which disabling them would
    # end. Filled by GET /users only.
    api_tokens: list[str] | None = None

    @classmethod
    def from_model(cls, u: User) -> Self:
        return cls(
            id=u.id,
            email=u.email,
            display_name=u.display_name,
            role=u.role,
            has_password=u.password_hash is not None,
            has_oidc=u.oidc_subject is not None,
            oidc_issuer=u.oidc_issuer,
            created_at=u.created_at,
            disabled_at=u.disabled_at,
        )


class SessionOut(BaseModel):
    user: UserOut
    token_name: str
    scopes: list[str]
    role_access: bool
    redacted_reads: bool
    inert: bool
    purser_version: str


class UserCreate(BaseModel):
    # No password: the person chooses it with the code (#1556). A request that
    # still sends one is refused, never answered as if it had been set.
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    display_name: str | None = None
    role: str = "member"
    sso_only: bool = Field(
        default=False,
        description="Create an account with no Purser password and no code, for someone who "
        "signs in only through SSO.",
    )


class UserCreated(UserOut):
    reset_code: str | None = Field(
        default=None,
        description="The one-time code the new person sets their password with, shown only in "
        "this response. Give it to them with `reset_url`; Purser keeps only a digest of it. "
        "Null with `sso_only`.",
    )
    expires_at: datetime | None = Field(
        default=None, description="When the code lapses. Null with `sso_only`."
    )
    reset_url: str | None = Field(
        default=None,
        description="Where the person enters their email, the code and a password of their "
        "choice. Null with `sso_only`.",
    )


class UserEnabled(UserOut):
    reset_code: str | None = Field(
        default=None,
        description="The one-time code the person chooses a new password with, shown only in "
        "this response. Give it to them with `reset_url`; Purser keeps only a digest of it. "
        "Null for someone who signs in only through SSO.",
    )
    expires_at: datetime | None = Field(
        default=None, description="When the code lapses. Null when there is no code."
    )
    reset_url: str | None = Field(
        default=None,
        description="Where the person enters their email, the code and a password of their "
        "choice. Null when there is no code.",
    )


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(min_length=password.MIN_LENGTH, max_length=1024)


class PasswordChanged(BaseModel):
    # The user's other browser sign-ins this ended; API tokens are untouched.
    sessions_ended: int


class PasswordResetRedeem(BaseModel):
    email: EmailStr
    code: str = Field(
        min_length=1,
        max_length=64,
        description="The one-time reset code an administrator or `purser reset-password` "
        "gave. Case, spaces and hyphens are ignored.",
    )
    new_password: str = Field(min_length=password.MIN_LENGTH, max_length=1024)


class PasswordResetIssued(BaseModel):
    reset_code: str = Field(
        description="The one-time code, shown only in this response. Give it to the person "
        "with `reset_url`; Purser keeps only a digest of it."
    )
    expires_at: datetime
    reset_url: str
    sessions_ended: int


class AuthMethods(BaseModel):
    password: bool
    oidc: bool
    # The docs page for a forgotten password (#785), on the configured docs site.
    forgot_password_url: str


class TokenOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str  # api | session — server-controlled (see service.create_token)
    scopes: list[str]
    expires_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime
    is_current: bool = False  # the token making this request (its own session)
    integration_id: uuid.UUID | None = None

    @classmethod
    def from_model(cls, t: ApiToken, *, current_id: uuid.UUID | None = None) -> "TokenOut":
        return cls(
            id=t.id,
            name=t.name,
            kind=t.kind,
            scopes=t.scopes,
            expires_at=t.expires_at,
            last_used_at=t.last_used_at,
            created_at=t.created_at,
            is_current=t.id == current_id,
            integration_id=t.integration_id,
        )


class TokenCreate(BaseModel):
    name: str
    # Read + write unless the caller chooses otherwise (DESIGN §9.1, #436).
    scopes: list[str] = Field(default=[security.SCOPE_READ, security.SCOPE_WRITE])
    expires_at: datetime | None = None
    replaces_token_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Keep this user's integration identity across credential replacement. "
            "The old token stays valid until explicitly revoked."
        ),
    )


class TokenCreated(TokenOut):
    token: str  # the raw secret, returned exactly once


# --------------------------------------------------------------------------
# Bootstrap & sessions
# --------------------------------------------------------------------------


def _device(request: Request) -> str:
    """This browser's name as a signed-in device (#1330), e.g. "Firefox on Linux"."""
    return grants.device_from_user_agent(request.headers.get("user-agent"))


def _set_session_cookie(response: Response, raw: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        raw,
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
        max_age=int(service.session_ttl().total_seconds()),
    )


@auth_router.get("/setup/status")
@live(TOKENS)
def setup_status(session: DbSession) -> dict[str, bool]:
    """Public probe: does this instance still need first-run setup? The SPA
    routes to the wizard when true. Exposes nothing but the boolean."""
    return {"setup_needed": service.user_count(session) == 0}


@auth_router.get("/methods")
@live(SETTINGS, TOKENS)
def auth_methods() -> AuthMethods:
    """Public probe: which sign-in methods the login page should offer.
    Password auth is always available; SSO reflects the effective OIDC state
    (env defaults + runtime Config overrides). Exposes nothing but these
    booleans and the docs link for a forgotten password, the same for every
    caller."""
    return AuthMethods(
        password=True,
        oidc=appsettings.effective().oidc_enabled,
        forgot_password_url=network.forgot_password_url(get_settings().docs_url),
    )


_SETUP_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_403_FORBIDDEN: {
        "description": "The setup code is wrong, or none has been issued (Purser prints "
        "one to its log when `purser serve` starts while no user exists)."
    },
    status.HTTP_409_CONFLICT: {"description": "Setup was already completed."},
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": "Too many wrong setup codes from this client address. Refused "
        "without comparing the code; retry after `Retry-After` seconds.",
        "headers": {
            "Retry-After": {
                "description": "Seconds until a setup attempt is admitted again.",
                "schema": {"type": "integer"},
            }
        },
    },
}


@auth_router.post("/setup", status_code=status.HTTP_201_CREATED, responses=_SETUP_RESPONSES)
def setup_first_admin(
    body: SetupRequest, request: Request, session: DbSession, response: Response
) -> UserOut:
    """Create the first admin. Only available while no users exist (wizard step 1).

    The one write that needs no credential, so it needs the setup code
    instead (DESIGN decision 157): the code Purser prints to its log at start
    while no user exists. A wrong code gets 403 and, after repeated failures
    from one client address, 429 with a `Retry-After` header. Each wrong code
    and the first refusal of each lockout are audited (`auth.setup_failed` /
    `auth.setup_throttled`), without the code. The code stops working when
    the admin is created."""
    # Serialize bootstrap across requests and API processes. A count-before-insert
    # alone lets two concurrent callers both become the first administrator.
    # The transaction lock is released by commit/rollback, including failures.
    session.execute(text(setup_code.BOOTSTRAP_LOCK))
    if service.user_count(session) > 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "setup already completed")
    throttle: LoginThrottle = request.app.state.setup_throttle
    # The throttle key is the client address. The routes read no forwarding
    # header; api.middleware.ForwardedHeaders applies X-Forwarded-For only
    # from the proxies FORWARDED_ALLOW_IPS names, from none while it is unset
    # (#784, decision 164): a caller on loopback no longer names its own key.
    # A trusted proxy can name any key, which is why only the proxy belongs
    # on that list. Either way the code's 80 bits, not the throttle, are what
    # keep a guesser out.
    ip = request.client.host if request.client else None
    try:
        attempt = throttle.begin("", ip or "unknown")
    except LoginThrottled as exc:
        # Only the first refusal of a lockout is audited: every later one
        # would be a row an unauthenticated caller writes at will.
        if exc.first_refusal:
            setup_code.record_refused(
                session, ip=ip, reason="throttled", retry_after=exc.retry_after
            )
            session.commit()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"too many wrong setup codes; try again in {exc.retry_after} seconds",
            headers={"Retry-After": str(exc.retry_after)},
        ) from None
    # Nothing below runs, and nothing about the request is revealed, until
    # the code matches: the comparison is the only place its value matters.
    matched = setup_code.matches(session, body.setup_code)
    if not matched:
        issued = matched is not None
        setup_code.record_refused(
            session, ip=ip, reason="wrong_code" if issued else "no_code_issued"
        )
        session.commit()
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            setup_code.WRONG_CODE if issued else setup_code.NO_CODE_ISSUED,
        )
    user = service.create_user(
        session,
        email=body.email,
        password=body.password,
        display_name=body.display_name,
        role="admin",
        actor_token_id=None,
    )
    # create_user deleted the setup code with the user it created: the code
    # is spent in this transaction.
    audit.record(
        session,
        actor_token_id=None,
        action="auth.setup",
        entity_type="user",
        entity_id=user.id,
        after={"email": body.email, "ip": ip},
    )
    login = service.login_with_password(
        session, email=body.email, password=body.password, device_name=_device(request)
    )
    assert login is not None  # freshly created with this password
    session.commit()
    throttle.succeeded(attempt)
    _set_session_cookie(response, login[1])
    return UserOut.from_model(user)


_LOGIN_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": "Too many failed sign-ins for this email or client address. "
        "Refused without checking the password; retry after `Retry-After` seconds.",
        "headers": {
            "Retry-After": {
                "description": "Seconds until a sign-in attempt is admitted again.",
                "schema": {"type": "integer"},
            }
        },
    }
}


@auth_router.post("/login", responses=_LOGIN_RESPONSES)
def login(body: LoginRequest, request: Request, session: DbSession, response: Response) -> UserOut:
    """Password sign-in; sets the session cookie.

    Throttled per email and per client address (DESIGN decision 59): after
    repeated failures an attempt gets 429 with a `Retry-After` header (whole
    seconds) and the password is not checked. Failed and throttled attempts are
    audited as `auth.login_failed` / `auth.login_throttled`."""
    throttle: LoginThrottle = request.app.state.login_throttle
    # The client address: rewritten from X-Forwarded-For only for the
    # proxies FORWARDED_ALLOW_IPS lists, for none while it is unset
    # (api.middleware.ForwardedHeaders, #784).
    ip = request.client.host if request.client else None
    try:
        attempt = throttle.begin(body.email, ip)
    except LoginThrottled as exc:
        service.record_refused_login(
            session,
            email=body.email,
            ip=ip,
            retry_after=exc.retry_after,
            limited_by=exc.limited_by,
        )
        session.commit()
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"too many failed sign-in attempts; try again in {exc.retry_after} seconds",
            headers={"Retry-After": str(exc.retry_after)},
        ) from None
    result = service.login_with_password(
        session, email=body.email, password=body.password, device_name=_device(request)
    )
    if result is None:
        service.record_refused_login(session, email=body.email, ip=ip)
        session.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid email or password")
    user, raw = result
    session.commit()
    throttle.succeeded(attempt)
    _set_session_cookie(response, raw)
    return UserOut.from_model(user)


@auth_router.post("/logout")
def logout(token: CurrentToken, session: DbSession, response: Response) -> dict[str, str]:
    """Sign out: the calling token is revoked, and with it the signed-in
    device it belongs to (#1330)."""
    db_token = session.get(ApiToken, token.id)
    assert db_token is not None
    service.revoke_token(session, token=db_token, actor_token_id=token.id)
    session.commit()
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "logged out"}


def _too_many(what: str, retry_after: int) -> HTTPException:
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"too many {what}; try again in {retry_after} seconds",
        headers={"Retry-After": str(retry_after)},
    )


_PASSWORD_CHANGE_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_401_UNAUTHORIZED: {
        "description": "Not signed in, or this sign-in ended while the current password was "
        "being checked (the password was changed or reset elsewhere, or a reset code was "
        "issued). Nothing was changed."
    },
    status.HTTP_403_FORBIDDEN: {
        "description": "The current password is wrong, or the caller is an API token "
        "(only a person's own sign-in may change a password)."
    },
    status.HTTP_409_CONFLICT: {"description": "The account signs in only through SSO."},
    status.HTTP_429_TOO_MANY_REQUESTS: _LOGIN_RESPONSES[status.HTTP_429_TOO_MANY_REQUESTS],
}


@auth_router.post("/password", responses=_PASSWORD_CHANGE_RESPONSES)
def change_password(
    body: PasswordChange,
    request: Request,
    token: PersonSessionToken,
    session: DbSession,
    response: Response,
) -> PasswordChanged:
    """Change your own password from a signed-in device with role access.
    A native device signs in again after a successful change.

    Needs the current password, checked under sign-in's throttle for your
    email and address (decision 59: 429 + `Retry-After` before any check). A
    wrong one is 403 (`auth.password_change_failed`). On success every
    sign-in ends. A browser receives a fresh cookie. API tokens keep working.
    Audited as `user.password_change`, without either password. An API token
    gets 403 whatever its scopes; an SSO-only account gets 409.

    A change, a reset or an issued code that lands while the current password
    is being checked wins: this request then changes nothing, with 401 when it
    ended this sign-in and otherwise 403 as for a wrong current password."""
    user = session.get(User, token.user_id)
    assert user is not None
    if not user.password_hash:
        raise HTTPException(status.HTTP_409_CONFLICT, password.NO_PASSWORD)
    throttle: LoginThrottle = request.app.state.login_throttle
    ip = request.client.host if request.client else None
    try:
        # "unknown" for a request with no client address (a unix socket,
        # another ASGI server), as the setup route does: one shared key, not
        # no key.
        attempt = throttle.begin(user.email, ip or "unknown")
    except LoginThrottled as exc:
        password.record_change_refused(
            session, token=token, user=user, ip=ip, retry_after=exc.retry_after
        )
        session.commit()
        raise _too_many("wrong passwords", exc.retry_after) from None
    verified = password.check_current(session, user, body.current_password)
    if verified is None:
        password.record_change_refused(session, token=token, user=user, ip=ip)
        session.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, password.WRONG_CURRENT)
    try:
        ended, raw = password.change(
            session,
            token=token,
            user=user,
            verified_hash=verified,
            new_password=body.new_password,
        )
    except password.SessionEnded as exc:
        # This sign-in was ended under the lock by whatever got there first;
        # like any request from an ended session, 401 and nothing written.
        session.rollback()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from None
    except password.PasswordSuperseded as exc:
        # The password verified is no longer the account's: refused and
        # audited like a wrong one, and the throttle's charge stands.
        session.rollback()
        password.record_change_refused(session, token=token, user=user, ip=ip)
        session.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
    session.commit()
    throttle.succeeded(attempt)
    if raw is not None:
        _set_session_cookie(response, raw)
    return PasswordChanged(sessions_ended=ended)


_PASSWORD_RESET_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_403_FORBIDDEN: {
        "description": "The email and code do not match an outstanding, unexpired reset. "
        "The same answer whether the email, the code or both are wrong."
    },
    status.HTTP_429_TOO_MANY_REQUESTS: {
        "description": "Too many wrong codes from this client address. Refused "
        "without comparing the code; retry after `Retry-After` seconds.",
        "headers": _LOGIN_RESPONSES[status.HTTP_429_TOO_MANY_REQUESTS]["headers"],
    },
}


@auth_router.post("/password/reset", responses=_PASSWORD_RESET_RESPONSES)
def redeem_password_reset(
    body: PasswordResetRedeem, request: Request, session: DbSession, response: Response
) -> UserOut:
    """Choose a password with a one-time code (no credential; DESIGN decisions
    164 and 423). The code comes from an administrator, who added the person or
    reset their password (Settings, Users), or from `purser reset-password` on
    the host.

    Throttled per client address with sign-in's backoff, apart from
    sign-in's own counts: 429 + `Retry-After` before the code is compared.
    There is deliberately no per-email count: it would let anyone who knows
    an email block that person's recovery, and the code's 80 bits are what
    stop a guesser. Every refusal is the same 403, so the answer never says whether
    the email has an account, a code, or which part was wrong; each is audited
    as `auth.password_reset_failed` (the first refusal of each lockout as
    `auth.password_reset_throttled`), with the email as entered, never the
    code. The right code sets the password, ends every sign-in of the user,
    spends the code (`user.password_reset`) and signs this browser in. A
    session cookie the request carried ends too, whoever's it was
    (`token.revoke`): the browser is now this account's. API tokens keep
    working."""
    throttle: LoginThrottle = request.app.state.reset_throttle
    ip = request.client.host if request.client else None
    try:
        # Per address only, so a request with no client address (a unix
        # socket, another ASGI server) shares the key "unknown", as on the
        # setup route: without it such requests would not be limited at all.
        attempt = throttle.begin(body.email, ip or "unknown")
    except LoginThrottled as exc:
        # Only the first refusal of a lockout is audited: every later one
        # would be a row an unauthenticated caller writes at will.
        if exc.first_refusal:
            password.record_reset_refused(
                session, email=body.email, ip=ip, retry_after=exc.retry_after
            )
            session.commit()
        raise _too_many("wrong reset codes", exc.retry_after) from None
    user = password.redeem(
        session,
        email=body.email,
        code=body.code,
        new_password=body.new_password,
        browser_cookie=request.cookies.get(SESSION_COOKIE),
    )
    if user is None:
        session.rollback()
        password.record_reset_refused(session, email=body.email, ip=ip)
        session.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, password.REFUSED)
    raw = service._mint_session(session, user, "password", device_name=_device(request))
    session.commit()
    throttle.succeeded(attempt)
    _set_session_cookie(response, raw)
    return UserOut.from_model(user)


class EncryptionKeyOut(BaseModel):
    key: str
    fingerprint: str
    acknowledged: bool


@auth_router.get("/encryption-key")
@not_live("secret")
def encryption_key(token: AdminToken, session: DbSession) -> EncryptionKeyOut:
    """Reveal the encryption key ONCE, for the wizard's record-your-key step
    (the wizard holds an admin session right after POST /auth/setup). 410 Gone
    after acknowledgment bounds the exposure window — afterwards the key lives
    only in the operator's deployment (PURSER_ENCRYPTION_KEY or its key file)."""
    canary = session.execute(select(EncryptionCanary)).scalar_one_or_none()
    if canary is not None and canary.key_acknowledged_at is not None:
        raise HTTPException(status.HTTP_410_GONE, "encryption key already acknowledged")
    key = get_settings().encryption_key
    assert key is not None  # startup fails without it
    return EncryptionKeyOut(
        key=key.split(",")[0].strip(),  # the primary (encrypting) key
        fingerprint=crypto.key_fingerprint(),
        acknowledged=False,
    )


@auth_router.post("/encryption-key/ack")
def acknowledge_encryption_key(token: AdminToken, session: DbSession) -> dict[str, str]:
    """Record that the operator stored the key; the reveal endpoint goes 410."""
    canary = session.execute(select(EncryptionCanary)).scalar_one()
    if canary.key_acknowledged_at is None:
        canary.key_acknowledged_at = datetime.now(UTC)
        audit.record(
            session,
            actor_token_id=token.id,
            action="encryption_key.acknowledge",
            entity_type="system",
        )
        session.commit()
    return {"status": "acknowledged"}


@auth_router.get("/me")
@live(TOKENS, SETTINGS)
def me(token: CurrentToken, session: DbSession) -> SessionOut:
    """Who the credential belongs to and what it may do.

    `role_access` says whether this credential may use the person's role.
    It is `false` only for an app's sign-in that was made without that
    approval: every administrator route, and a password change, then answers
    `403` `browser_sign_in_required`, whatever `user.role` and `scopes` say, until
    the person signs in again on that device and allows it. It is `true` for a
    browser's sign-in and for an API token, which its `scopes` alone limit."""
    user = session.get(User, token.user_id)
    assert user is not None
    return SessionOut(
        user=UserOut.from_model(user),
        token_name=token.name,
        scopes=token.scopes,
        role_access=grants.has_role_access(session, token),
        redacted_reads=security.withholds_external_ids(token.kind, token.scopes),
        inert=get_settings().inert,
        purser_version=purser.__version__,
    )


# --------------------------------------------------------------------------
# OIDC (generic OP; Authentik config is a documented deployment step)
# --------------------------------------------------------------------------


def _oidc_resume(request: Request) -> str:
    # Keep a native client's pending consent request through a retry (#1330).
    return oauth.CONSENT_PAGE if oauth.pending_request(request) is not None else "/"


def _oidc_failure(request: Request, reason: str, error: HTTPException) -> RedirectResponse:
    # Direct API calls keep their status and JSON. Only fixed reason codes
    # travel back to the sign-in page, never the provider's text.
    if "text/html" not in request.headers.get("accept", ""):
        raise error
    return RedirectResponse(f"{_oidc_resume(request)}?sso={reason}", status_code=303)


@auth_router.get("/oidc/login")
@not_live("sign-in step, not a read")
def oidc_login(request: Request) -> RedirectResponse:
    """Start an SSO sign-in: redirect to the provider with a fresh state,
    nonce and PKCE challenge, kept for the callback in a short-lived cookie."""
    attempt = LoginAttempt.new()
    try:
        url = OidcClient(appsettings.effective()).authorize_url(attempt)
    except HTTPException as exc:
        return _oidc_failure(request, "provider", exc)
    response = RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    cookie = state_cookie(get_settings().cookie_secure)
    response.set_cookie(
        cookie.name,
        attempt.cookie_value(),
        path=cookie.path,
        httponly=True,
        secure=cookie.secure,
        samesite="lax",
        max_age=STATE_TTL_SECONDS,
    )
    return response


@auth_router.get("/oidc/callback")
@not_live("sign-in step, not a read")
def oidc_callback(
    request: Request,
    session: DbSession,
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """The provider's redirect back. The state must match the cookie set by
    `/auth/oidc/login`; the id_token is validated before any account lookup."""
    if error is not None:
        # The provider refused or the user cancelled. Its error text is not
        # echoed back: it is attacker-controllable in a crafted link.
        return _oidc_failure(
            request,
            "cancelled",
            HTTPException(400, "the identity provider did not complete the sign-in"),
        )
    cookie = state_cookie(get_settings().cookie_secure)
    attempt = LoginAttempt.from_cookie(request.cookies.get(cookie.name))
    if not code or not state or attempt is None or not attempt.state_matches(state):
        return _oidc_failure(request, "expired", HTTPException(400, "OIDC state mismatch"))
    eff = appsettings.effective()
    try:
        claims = OidcClient(eff).exchange_code(code, attempt)
    except HTTPException as exc:
        return _oidc_failure(request, "provider", exc)
    subject = claims["sub"]  # validated: a non-empty string
    email = claims.get("email")
    if not isinstance(email, str) or not email:
        return _oidc_failure(
            request, "provider", HTTPException(502, "OIDC id_token missing email claim")
        )
    name = claims.get("name")
    try:
        _user, raw = service.login_with_oidc(
            session,
            issuer=claims["iss"],  # validated: equal to the provider's issuer
            subject=subject,
            email=email,
            email_verified=claims.get("email_verified") is True,
            display_name=name if isinstance(name, str) else None,
            allow_provision=eff.oidc_auto_provision,
            device_name=_device(request),
        )
    except service.OidcLoginError as exc:
        disabled = isinstance(exc, service.OidcAccountDisabled)
        if disabled:
            ip = request.client.host if request.client else None
            service.record_refused_login(session, email=email, ip=ip, sso_disabled=True)
        session.commit()  # a refused relink leaves its audit row (#429, D2)
        return _oidc_failure(
            request, "disabled" if disabled else "account", HTTPException(403, str(exc))
        )
    session.commit()
    response = RedirectResponse(_oidc_resume(request), status_code=status.HTTP_303_SEE_OTHER)
    _set_session_cookie(response, raw)
    response.delete_cookie(
        cookie.name, path=cookie.path, secure=cookie.secure, httponly=True, samesite="lax"
    )
    return response


# --------------------------------------------------------------------------
# Users (admin scope)
# --------------------------------------------------------------------------


@users_router.get("")
@live(TOKENS)
def list_users(token: AdminToken, session: DbSession) -> list[UserOut]:
    """Every user (admin scope). `password_reset_expires_at` says when a
    user's unused one-time code lapses. In the past, the code expired unused:
    someone who cannot sign in needs a new one, while someone who uses SSO, or
    whose code was issued before #1556, may be signing in without it. It is
    null once they have used a code, and always null on the caller's own row
    (DESIGN decision 164): an administrator issues no code for themselves, so
    there is nothing for them to act on. `disabled_at` is set for a disabled
    person, and `api_tokens` names the API tokens each person has, which
    disabling them ends."""
    users = session.execute(select(User).order_by(User.created_at)).scalars()
    pending = password.unused_resets(session)
    tokens: dict[uuid.UUID, list[str]] = {}
    for t in disabling.live_api_tokens(session):
        tokens.setdefault(t.user_id, []).append(t.name)
    out = []
    for u in users:
        row = UserOut.from_model(u)
        if u.id != token.user_id:
            row.password_reset_expires_at = pending.get(u.id)
        row.api_tokens = tokens.get(u.id, [])
        out.append(row)
    return out


_CALLER_DISABLED: dict[int | str, dict[str, Any]] = {
    status.HTTP_401_UNAUTHORIZED: {
        "description": "Not signed in, or this sign-in ended while the request waited "
        "(another administrator disabled the caller). Nothing was changed."
    }
}

ADMIN_NEEDS_SESSION = (
    "making someone an administrator needs an administrator's own sign-in; "
    "an API token can create members only"
)


@users_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={
        **_CALLER_DISABLED,
        status.HTTP_403_FORBIDDEN: {
            "description": "Not admin scope, or an API token asked for `role: admin` "
            "(only an administrator's own sign-in makes someone an administrator)."
        },
        status.HTTP_409_CONFLICT: {"description": "A user has this email already."},
    },
)
def create_user(body: UserCreate, admin: AdminToken, session: DbSession) -> UserCreated:
    """Create a user (admin scope; audited as `user.create`).

    The person chooses their own password: the response carries a one-time
    code (`reset_code`, in this response only, audited without it as
    `user.password_reset_issued`) that works once, for 24 hours, at
    `reset_url`. Until then no password signs in to the account. An expired
    or lost code is replaced with `POST /users/{user_id}/password-reset`,
    which takes an administrator's own sign-in: an API token, which may add a
    member here, gets 403 there. A request with a `password` is refused
    (422). `sso_only: true` creates an account without a password, for
    someone who signs in only through SSO, and
    no code.

    Any admin-scoped credential may create a member. Making someone an
    administrator needs an administrator's own sign-in (DESIGN
    decision 164): an API token of any scope gets 403 for `role: admin`.
    Otherwise an admin token could create an administrator, use its code to
    sign in as that person and take over any account through a reset code."""
    if body.role not in ("member", "admin"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "role must be member|admin")
    if body.role == "admin" and admin.kind != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, ADMIN_NEEDS_SESSION)
    # Emails are unique regardless of case (#429, D4).
    if service.find_user_by_email(session, body.email) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "email already exists")
    if body.sso_only:
        service.lock_people(session, caller=admin)
        user = service.create_user(
            session,
            email=body.email,
            password=None,
            display_name=body.display_name,
            role=body.role,
            actor_token_id=admin.id,
        )
        session.commit()
        return UserCreated.from_model(user)
    user, issued = password.create_user(
        session,
        email=body.email,
        display_name=body.display_name,
        role=body.role,
        caller=admin,
    )
    session.commit()
    created = UserCreated.from_model(user)
    created.reset_code = issued.code
    created.expires_at = issued.expires_at
    created.reset_url = network.reset_page_url(get_settings().public_url)
    return created


@users_router.delete("/{user_id}/oidc", responses=_CALLER_DISABLED)
def unlink_user_oidc(user_id: uuid.UUID, admin: AdminToken, session: DbSession) -> UserOut:
    """Remove a user's SSO link (admin scope; audited as `user.unlink_oidc`).

    A linked account refuses a different subject from the same provider, so
    this is how an administrator lets someone sign in with a new identity at
    that provider. The account and its password, if any, are kept; the next
    SSO sign-in that asserts the account's verified email links it again.
    404 for an unknown user, 409 when the user has no SSO link."""
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    try:
        service.unlink_oidc(session, user=user, caller=admin)
    except service.IdentityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return UserOut.from_model(user)


_ISSUE_RESET_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_CALLER_DISABLED,
    status.HTTP_403_FORBIDDEN: {
        "description": "Not an administrator's own sign-in (an API token is refused "
        "whatever its scopes)."
    },
    status.HTTP_404_NOT_FOUND: {"description": "No such user."},
    status.HTTP_409_CONFLICT: {
        "description": "The user signs in only through SSO, or is the caller (who uses "
        "`POST /auth/password` instead), or is disabled (enabling them issues a code), or a "
        "code `purser reset-password` issued is outstanding for the user (only the host "
        "replaces it)."
    },
}


@users_router.post(
    "/{user_id}/password-reset",
    status_code=status.HTTP_201_CREATED,
    responses=_ISSUE_RESET_RESPONSES,
)
def issue_password_reset(
    user_id: uuid.UUID, admin: AdminSessionToken, session: DbSession
) -> PasswordResetIssued:
    """Reset another user's password: end it and issue a one-time code to
    choose a new one with (an administrator's own sign-in only; DESIGN
    decisions 164 and 423).

    The user's sign-ins and their old password end now, for good; a linked
    SSO sign-in and their API tokens keep working. The code is in this
    response only; give it to the person with `reset_url`, where they choose a
    new password that you never see. It works once, for 24 hours, and replaces
    any earlier code, except one that `purser reset-password` issued on the
    host and that is still outstanding (409: only the host replaces it).
    Audited as `user.password_reset_issued`, without the code."""
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    if user.id == admin.user_id:
        raise HTTPException(status.HTTP_409_CONFLICT, password.OWN_ACCOUNT)
    try:
        issued = password.issue_reset(session, user=user, caller=admin)
    except password.PasswordError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return PasswordResetIssued(
        reset_code=issued.code,
        expires_at=issued.expires_at,
        reset_url=network.reset_page_url(get_settings().public_url),
        sessions_ended=issued.sessions_ended,
    )


_NEEDS_ADMIN_SESSION: dict[int | str, dict[str, Any]] = {
    **_CALLER_DISABLED,
    status.HTTP_403_FORBIDDEN: _ISSUE_RESET_RESPONSES[status.HTTP_403_FORBIDDEN],
    status.HTTP_404_NOT_FOUND: _ISSUE_RESET_RESPONSES[status.HTTP_404_NOT_FOUND],
}


@users_router.post(
    "/{user_id}/disable",
    responses={
        **_NEEDS_ADMIN_SESSION,
        status.HTTP_409_CONFLICT: {"description": "The user is the caller."},
    },
)
def disable_user(user_id: uuid.UUID, admin: AdminSessionToken, session: DbSession) -> UserOut:
    """Disable another user (an administrator's own sign-in only; audited as
    `user.disable`, with one `token.revoke` per API token).

    They are signed out everywhere at once and cannot get in while they are
    disabled: not with a password, single sign-on, a one-time code or an API
    token. Their API tokens are revoked for good, so the agents and scripts
    that use them stop; `GET /users` names them. An agent that uses a token
    another administrator made keeps working, and so do admin webhooks.
    Everything the person entered stays, with their name on it. There is no
    delete.

    Disabling someone who is disabled already changes nothing and answers
    with them as they are."""
    if session.get(User, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    try:
        user = disabling.disable(session, user_id=user_id, caller=admin)
    except disabling.DisablingError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return UserOut.from_model(user)


@users_router.post(
    "/{user_id}/enable",
    responses={
        **_NEEDS_ADMIN_SESSION,
        status.HTTP_409_CONFLICT: {
            "description": "The user is not disabled, or a code `purser reset-password` issued "
            "is outstanding for them (only the host enables them until it lapses)."
        },
    },
)
def enable_user(user_id: uuid.UUID, admin: AdminSessionToken, session: DbSession) -> UserEnabled:
    """Let a disabled user sign in again (an administrator's own sign-in only;
    audited as `user.enable`).

    Nothing they had comes back: not their password, their sign-ins or their
    API tokens. For an account with a password the response carries a one-time
    code (`reset_code`, in this response only) that works once, for 24 hours,
    at `reset_url`, where they choose a new one. Someone who signs in only
    through SSO needs no code and gets none."""
    if session.get(User, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    try:
        user, issued = disabling.enable(session, user_id=user_id, caller=admin)
    except disabling.DisablingError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    enabled = UserEnabled.from_model(user)
    if issued is not None:
        enabled.reset_code = issued.code
        enabled.expires_at = issued.expires_at
        enabled.reset_url = network.reset_page_url(get_settings().public_url)
    return enabled


# --------------------------------------------------------------------------
# API tokens (self-service; who sees and revokes which token: decision 75)
# --------------------------------------------------------------------------


@tokens_router.get("")
@live(TOKENS)
def list_tokens(
    token: CurrentToken,
    session: DbSession,
    include_expired: Annotated[bool, Query()] = False,
) -> list[TokenOut]:
    """List the tokens the caller may manage (DESIGN decision 75).

    A session (a signed-in person) or an admin-scoped token sees every token of
    its own user; any other token — an agent's — sees only itself. Dead tokens
    (expired, revoked, idle-timed-out sessions) are hidden by default;
    include_expired reveals the rows retained as audit/attribution anchors
    (DESIGN §9)."""
    if service.manages_user_tokens(token):
        stmt = select(ApiToken).where(ApiToken.user_id == token.user_id)
    else:
        stmt = select(ApiToken).where(ApiToken.id == token.id)
    stmt = stmt.order_by(ApiToken.created_at)
    if not include_expired:
        now = datetime.now(UTC)
        stmt = stmt.where(
            or_(ApiToken.expires_at.is_(None), ApiToken.expires_at > now),
            or_(
                ApiToken.kind != "session",
                func.coalesce(ApiToken.last_used_at, ApiToken.created_at)
                > now - service.session_idle(),
            ),
        )
    rows = session.execute(stmt).scalars()
    return [TokenOut.from_model(t, current_id=token.id) for t in rows]


@tokens_router.post("", status_code=status.HTTP_201_CREATED)
def create_token(body: TokenCreate, token: AdminToken, session: DbSession) -> TokenCreated:
    """Create an API token for the caller's user. The secret appears once.
    Requires an administrator with role access or an admin API token."""
    # Structural guarantee (DESIGN §9, issue #207): only an admin principal
    # mints tokens. A scope-subset rule alone let any leaked token mint
    # non-expiring clones of itself that survive the parent's revocation.
    user = session.get(User, token.user_id)
    assert user is not None
    try:
        row, raw = service.create_token(
            session,
            user=user,
            name=body.name,
            scopes=body.scopes,
            expires_at=body.expires_at,
            replaces_token_id=body.replaces_token_id,
            actor_token_id=token.id,
        )
    except service.IdentityError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    session.commit()
    out = TokenOut.from_model(row)
    return TokenCreated(**out.model_dump(), token=raw)


@tokens_router.delete("/{token_id}")
def revoke_token(token_id: uuid.UUID, token: CurrentToken, session: DbSession) -> dict[str, str]:
    """Revoke a token (audited as `token.revoke`; DESIGN decision 75).

    Any token may revoke itself. A session (a signed-in person) may revoke
    every token of its own user, and an admin-scoped token any token. An agent
    token without admin scope can revoke only itself: any other id gets the
    same 404 as an unknown one, so the answer reveals nothing."""
    row = session.get(ApiToken, token_id)
    if row is None or not service.may_manage_token(session, token, row):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "token not found")
    if row.user_id != token.user_id:
        service.lock_people(session, caller=token)
    service.revoke_token(session, token=row, actor_token_id=token.id)
    session.commit()
    return {"status": "revoked"}


# --------------------------------------------------------------------------
# Audit (admin scope) — the activity trail: change rows (mutations) plus
# read/write call rows (issue #122), grouped into virtual sessions.
# --------------------------------------------------------------------------

audit_router = APIRouter(prefix="/audit", tags=["audit"])


class AuditOut(BaseModel):
    id: uuid.UUID
    at: datetime
    actor_token_id: uuid.UUID | None
    action: str
    entity_type: str
    entity_id: uuid.UUID | None
    before_after: dict[str, object] | None
    kind: str  # read | write (call rows) | change (per-entity before/after)
    request_id: uuid.UUID | None  # groups a call row with its change rows
    detail: dict[str, object] | None  # call rows only: method/tool, status, ms…
    # MCP call rows only: external identifiers the call asked for with include
    # and received (#437, #613); null when it disclosed nothing extra.
    disclosed: list[str] | None = None
    # Integration call rows (#613): fields the call asked to withhold, and the
    # payee/description/amount fields its answer returned with real values.
    privacy_requested: list[str] | None = None
    identifiable: list[str] | None = None


class AuditPage(BaseModel):
    items: list[AuditOut]
    next_cursor: str | None  # keyset (at, id) — stable under constant inserts


class AuditSessionOut(BaseModel):
    actor_token_id: uuid.UUID | None  # null = System (scheduler jobs)
    token_name: str | None
    token_kind: str | None  # api | session | system
    user_email: str | None
    started_at: datetime
    ended_at: datetime
    reads: int
    writes: int
    changes: int


class AuditSessionPage(BaseModel):
    items: list[AuditSessionOut]
    next_cursor: str | None  # opaque: sessions strictly older than this


@audit_router.get("")
@live(*WRITES)
def list_audit(
    _: AdminToken,
    session: DbSession,
    kind: Annotated[str | None, Query(pattern="^(read|write|change)$")] = None,
    actor_token_id: uuid.UUID | None = None,
    unattributed: bool = False,
    action: str | None = None,
    entity_type: str | None = None,
    entity_id: uuid.UUID | None = None,
    request_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    disclosed: Annotated[
        bool, Query(description="only calls that asked for external identifiers and got them")
    ] = False,
    privacy_requested: Annotated[
        bool, Query(description="only calls that asked to withhold fields (privacy used)")
    ] = False,
    identifiable: Annotated[
        bool, Query(description="only calls whose answer returned payees, descriptions or amounts")
    ] = False,
    order: Annotated[str, Query(pattern="^(asc|desc)$")] = "desc",
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> AuditPage:
    from purser.models import AuditLog

    stmt = audit.audit_query(
        kind=kind,
        actor_token_id=actor_token_id,
        unattributed=unattributed,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        request_id=request_id,
        since=since,
        until=until,
        disclosed=disclosed,
        privacy_requested=privacy_requested,
        identifiable=identifiable,
    )
    if cursor is not None:
        decoded = audit.decode_cursor(cursor)
        if decoded is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid cursor")
        cur_at, cur_id = decoded
        if order == "desc":
            stmt = stmt.where(
                or_(AuditLog.at < cur_at, (AuditLog.at == cur_at) & (AuditLog.id < cur_id))
            )
        else:
            stmt = stmt.where(
                or_(AuditLog.at > cur_at, (AuditLog.at == cur_at) & (AuditLog.id > cur_id))
            )
    if order == "desc":
        stmt = stmt.order_by(AuditLog.at.desc(), AuditLog.id.desc())
    else:
        stmt = stmt.order_by(AuditLog.at.asc(), AuditLog.id.asc())
    rows = list(session.execute(stmt.limit(limit + 1)).scalars())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = audit.encode_cursor(last.at, last.id)
    return AuditPage(
        items=[AuditOut.model_validate(r, from_attributes=True) for r in rows],
        next_cursor=next_cursor,
    )


@audit_router.get("/sessions")
@live(*WRITES)
def list_audit_sessions(
    _: AdminToken,
    session: DbSession,
    since: datetime | None = None,
    until: datetime | None = None,
    actor_token_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> AuditSessionPage:
    """Virtual sessions: per actor, split after 30 minutes of silence.
    Web session tokens naturally span their lifetime; long-lived API/MCP
    tokens split into conversation-shaped bursts; System = scheduler jobs."""
    before = None
    if cursor is not None:
        decoded = audit.decode_cursor(cursor)
        if decoded is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid cursor")
        before = decoded[0]
    if since is None:
        since = datetime.now(UTC) - timedelta(days=7)
    items = audit.list_sessions(
        session,
        since=since,
        until=until,
        actor_token_id=actor_token_id,
        before=before,
        limit=limit,
    )
    next_cursor = None
    if len(items) == limit and items:
        next_cursor = audit.encode_cursor(items[-1]["ended_at"], uuid.uuid4())
    return AuditSessionPage(
        items=[AuditSessionOut(**item) for item in items],
        next_cursor=next_cursor,
    )
