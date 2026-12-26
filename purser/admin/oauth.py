"""Purser as an OAuth 2.1 authorization server for its own API (#1330).

- ``GET /.well-known/oauth-authorization-server`` — RFC 8414 metadata, plus
  ``purser_version`` and ``purser_oldest_client_version``.
- ``GET /oauth/authorize`` — authorization code + PKCE S256 + ``state``, all
  required; loopback redirects per RFC 8252 7.3 (any port). It keeps the
  request in a short-lived encrypted cookie and sends the browser to the web
  app's ``/authorize`` page: Purser's sign-in (password or SSO, which resumes
  the request), then one consent line, posted back here.
- ``POST /oauth/token`` — ``authorization_code`` and ``refresh_token``
  (rotation, reuse revokes the grant). ``POST /oauth/revoke`` — RFC 7009.
- ``/oauth/grants`` — Settings -> Signed-in devices.

Grants, codes and tokens live in ``purser.admin.grants``.
"""

import hashlib
import html
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import purser
from purser import audit, crypto, network
from purser.admin import grants
from purser.admin.auth import SESSION_COOKIE, CurrentToken, require_browser_grant
from purser.config import get_settings
from purser.db import DbSession
from purser.live.topics import TOKENS, live, not_live
from purser.models import ApiToken, OAuthGrant, User

# The oldest client release this server accepts (#1329 section 4): each
# client release supports the current server release, and the server also
# accepts the previous release's clients. The release bump sets it to the
# newest earlier release that had a client (2026.12.7 had none; 2026.12.9
# changes nothing on the server, so it keeps 2026.12.8's window). A client
# reads it from discovery and says plainly which side needs an update; the
# server does not enforce it.
OLDEST_CLIENT_VERSION = "2026.12.6"

discovery_router = APIRouter(tags=["oauth"])
oauth_router = APIRouter(prefix="/oauth", tags=["oauth"])

REQUEST_COOKIE = "purser_oauth_request"
SECURE_REQUEST_COOKIE = f"__Host-{REQUEST_COOKIE}"
REQUEST_TTL_SECONDS = 600
_REQUEST_CONTEXT = "purser_oauth_request:"
# The web app's page that signs the person in and asks for consent.
CONSENT_PAGE = "/authorize"
_AUTHORIZE_PARAMS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "state",
    "code_challenge",
    "code_challenge_method",
    "scope",
    "device_name",
)
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def issuer(request: Request) -> str:
    """The issuer identifier: the origin this request reached (after the
    trusted proxies' forwarded headers). RFC 8414 3.3 requires the metadata's
    ``issuer`` to equal the URL the client used, so a client that connects by
    any of the machine's addresses gets a consistent answer (decision 313)."""
    return network.normalize_origin(str(request.base_url))


# --------------------------------------------------------------------------
# Discovery (RFC 8414)
# --------------------------------------------------------------------------


class ServerMetadata(BaseModel):
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str
    response_types_supported: list[str]
    response_modes_supported: list[str]
    grant_types_supported: list[str]
    code_challenge_methods_supported: list[str]
    token_endpoint_auth_methods_supported: list[str]
    revocation_endpoint_auth_methods_supported: list[str]
    authorization_response_iss_parameter_supported: bool
    service_documentation: str
    purser_version: str = Field(description="This server's release (CalVer).")
    purser_oldest_client_version: str = Field(
        description="The oldest client release this server accepts: the previous release's. "
        "A client older than this, or newer than `purser_version`, tells the person which "
        "side needs an update."
    )


@discovery_router.get("/.well-known/oauth-authorization-server")
@not_live("depends on the request")
def authorization_server_metadata(request: Request) -> ServerMetadata:
    """OAuth 2.0 Authorization Server Metadata (RFC 8414), public. Native
    Purser clients read it first: where to sign in, and whether this server
    accepts their version."""
    base = issuer(request)
    return ServerMetadata(
        issuer=base,
        authorization_endpoint=f"{base}/oauth/authorize",
        token_endpoint=f"{base}/oauth/token",
        revocation_endpoint=f"{base}/oauth/revoke",
        response_types_supported=["code"],
        response_modes_supported=["query"],
        grant_types_supported=["authorization_code", "refresh_token"],
        code_challenge_methods_supported=["S256"],
        token_endpoint_auth_methods_supported=["none"],
        revocation_endpoint_auth_methods_supported=["none"],
        authorization_response_iss_parameter_supported=True,
        service_documentation=network.guide_url(get_settings().docs_url),
        purser_version=purser.__version__,
        purser_oldest_client_version=OLDEST_CLIENT_VERSION,
    )


# --------------------------------------------------------------------------
# Authorization endpoint
# --------------------------------------------------------------------------


def request_cookie_name() -> str:
    return SECURE_REQUEST_COOKIE if get_settings().cookie_secure else REQUEST_COOKIE


def loopback_redirect_ok(client: grants.Client, redirect_uri: str) -> bool:
    """RFC 8252 7.3: ``http`` on a loopback IP literal (127.0.0.1 or [::1]),
    any port, one of the client's registered paths, nothing else (no user
    information, query or fragment). ``localhost`` is refused (8.3)."""
    if "#" in redirect_uri:
        return False
    try:
        parts = urlsplit(redirect_uri)
        parts.port  # noqa: B018 - raises on a malformed port
    except ValueError:
        return False
    return (
        parts.scheme == "http"
        and parts.hostname in ("127.0.0.1", "::1")
        and not parts.username
        and not parts.password
        and not parts.query
        and parts.path in client.redirect_paths
    )


def _error_page(message: str) -> HTMLResponse:
    """RFC 6749 4.1.2.1: with an unknown client or a redirect URI it may not
    use, the error is shown to the person, never sent to that URI."""
    body = (
        "<!doctype html><meta charset=utf-8><title>Purser sign-in</title>"
        "<body style='font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto'>"
        f"<h1>This sign-in link does not work</h1><p>{html.escape(message)}</p>"
        "<p>Start again from the app.</p></body>"
    )
    return HTMLResponse(body, status_code=status.HTTP_400_BAD_REQUEST, headers=_NO_STORE)


def _redirect(redirect_uri: str, params: dict[str, str]) -> RedirectResponse:
    return RedirectResponse(
        f"{redirect_uri}?{urlencode(params)}",
        status_code=status.HTTP_303_SEE_OTHER,
        headers=_NO_STORE,
    )


@oauth_router.get("/authorize", response_class=HTMLResponse, status_code=303)
@not_live("sign-in step, not a read")
def authorize(
    request: Request,
    response_type: Annotated[str | None, Query()] = None,
    client_id: Annotated[str | None, Query()] = None,
    redirect_uri: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query(max_length=1024)] = None,
    code_challenge: Annotated[str | None, Query()] = None,
    code_challenge_method: Annotated[str | None, Query()] = None,
    scope: Annotated[
        str | None, Query(description="Ignored: a grant carries the person's own authority.")
    ] = None,
    device_name: Annotated[
        str | None,
        Query(
            description="The device's name, shown on the consent line and in Signed-in "
            "devices (editable there)."
        ),
    ] = None,
) -> Response:
    """Start a native client's sign-in (OAuth 2.1 authorization code flow).

    Requires `response_type=code`, a pre-registered `client_id`, a loopback
    `redirect_uri` (`http://127.0.0.1:<any port>/callback` or `[::1]`),
    `state`, and PKCE with `code_challenge_method=S256`. An unknown client or
    a redirect URI it may not use gets an error page; any other mistake is
    sent back to the redirect URI as `error` with `state` and `iss`. A valid
    request goes on to Purser's sign-in and consent page, which ends by
    redirecting to the client with `code`, `state` and `iss`."""
    query = request.query_params
    repeated = {k for k in _AUTHORIZE_PARAMS if len(query.getlist(k)) > 1}
    client = grants.CLIENTS.get(client_id or "")
    if "client_id" in repeated or client is None or not client.redirect_paths:
        return _error_page("The app that sent you here is not one Purser knows.")
    if (
        "redirect_uri" in repeated
        or not redirect_uri
        or not loopback_redirect_ok(client, redirect_uri)
    ):
        return _error_page(f"The return address is not one {client.name} may use.")
    back: dict[str, str] = {"iss": issuer(request)}
    if state and "state" not in repeated:
        back["state"] = state

    def fail(error: str, description: str) -> RedirectResponse:
        return _redirect(redirect_uri, {"error": error, "error_description": description, **back})

    if repeated:
        return fail("invalid_request", f"repeated parameter: {sorted(repeated)[0]}")
    if response_type != "code":
        return fail("unsupported_response_type", "response_type must be code")
    if not state:
        return fail("invalid_request", "state is required")
    if code_challenge_method != "S256":
        return fail("invalid_request", "PKCE with code_challenge_method=S256 is required")
    if not code_challenge or not grants.valid_challenge(code_challenge):
        return fail("invalid_request", "code_challenge must be a base64url SHA-256 digest")
    pending = {
        "request_id": str(uuid.uuid4()),
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "device_name": grants.clean_device_name(device_name),
        "iss": back["iss"],
        "exp": int(time.time()) + REQUEST_TTL_SECONDS,
    }
    sealed = crypto.encrypt(_REQUEST_CONTEXT + json.dumps(pending, separators=(",", ":")))
    out = RedirectResponse(CONSENT_PAGE, status_code=status.HTTP_303_SEE_OTHER, headers=_NO_STORE)
    out.set_cookie(
        request_cookie_name(),
        sealed.decode("ascii"),
        path="/",
        httponly=True,
        secure=get_settings().cookie_secure,
        samesite="lax",
        max_age=REQUEST_TTL_SECONDS,
    )
    return out


def pending_request(request: Request) -> dict[str, Any] | None:
    """The authorize request this browser is in the middle of, or None (no
    cookie, not Purser's, or older than ten minutes)."""
    raw = request.cookies.get(request_cookie_name())
    if not raw:
        return None
    try:
        opened = crypto.decrypt(raw.encode("ascii"))
        if not opened.startswith(_REQUEST_CONTEXT):
            return None
        pending = json.loads(opened.removeprefix(_REQUEST_CONTEXT))
    except (InvalidToken, ValueError):
        return None
    if not isinstance(pending, dict) or int(pending.get("exp", 0)) <= time.time():
        return None
    return pending


def require_browser_session(request: Request, token: CurrentToken, session: DbSession) -> ApiToken:
    """A person signed in to the web app with this browser's cookie, never a
    bearer token: only the browser that went through /oauth/authorize can
    answer its consent question. The cookie must hold the web app's own
    session (decision 378): another device's access token presented as the
    cookie would otherwise sign in a further device of its own."""
    if (
        token.kind != "session"
        or request.headers.get("authorization")
        or SESSION_COOKIE not in request.cookies
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "this needs a person signed in to Purser in this browser"
        )
    return require_browser_grant(token, session)


BrowserSession = Annotated[ApiToken, Depends(require_browser_session)]

_NO_REQUEST = "no sign-in request is waiting in this browser; start again from the app"


def _consent_id(pending: dict[str, Any], token: ApiToken) -> str | None:
    """Bind the displayed request to this sign-in, even across a switch in another tab."""
    if not (request_id := pending.get("request_id")):
        return None
    return hashlib.sha256(f"{request_id}:{token.id}".encode()).hexdigest()


class AuthorizeRequestOut(BaseModel):
    request_id: str | None = None
    client_id: str
    client_name: str
    device_name: str
    user_email: str


class ConsentIn(BaseModel):
    allow: bool
    # Legacy web clients omit this field and keep the original limited grant.
    approve_role_for: str | None = None


class ConsentOut(BaseModel):
    redirect_to: str = Field(
        description="Where the browser goes next: the client's loopback "
        "address with `code` (or `error=access_denied`), `state` and `iss`."
    )


@oauth_router.get("/authorize/request")
@not_live("sign-in step, not a read")
def authorize_request(
    request: Request, token: BrowserSession, session: DbSession
) -> AuthorizeRequestOut:
    """The sign-in request waiting in this browser, for the consent line
    ("<client> on <device> will act as you"). 404 when none is waiting."""
    pending = pending_request(request)
    if pending is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NO_REQUEST)
    user = session.get_one(User, token.user_id)
    return AuthorizeRequestOut(
        request_id=_consent_id(pending, token),
        client_id=pending["client_id"],
        client_name=grants.CLIENTS[pending["client_id"]].name,
        device_name=pending["device_name"],
        user_email=user.email,
    )


@oauth_router.post("/authorize/request", response_model=ConsentOut)
def answer_authorize_request(
    body: ConsentIn, request: Request, token: BrowserSession, session: DbSession
) -> Response:
    """Allow or refuse the waiting sign-in request. Allowing creates the
    device's grant (audited `oauth.grant_create`) and an authorization code
    good for 60 seconds; either way the answer names the redirect. Only the
    web app's own session, in its cookie, answers: a bearer token, or a
    signed-in app's token in the cookie, gets `403` (`detail.code`
    `browser_sign_in_required` for the latter, decision 378)."""
    pending = pending_request(request)
    if pending is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NO_REQUEST)
    back = {"state": pending["state"], "iss": pending["iss"]}
    if body.allow:
        if body.approve_role_for is not None and body.approve_role_for != _consent_id(
            pending, token
        ):
            raise HTTPException(409, "The sign-in request changed. Review the new request.")
        user = session.get_one(User, token.user_id)
        code = grants.issue_code(
            session,
            user=user,
            client=grants.CLIENTS[pending["client_id"]],
            device_name=pending["device_name"],
            redirect_uri=pending["redirect_uri"],
            code_challenge=pending["code_challenge"],
            role_access=body.approve_role_for is not None,
            actor_token_id=token.id,
        )
        session.commit()
        params = {"code": code, **back}
    else:
        params = {
            "error": "access_denied",
            "error_description": "the person refused the sign-in",
            **back,
        }
    out = JSONResponse(
        ConsentOut(redirect_to=f"{pending['redirect_uri']}?{urlencode(params)}").model_dump(),
        headers=_NO_STORE,
    )
    out.delete_cookie(
        request_cookie_name(), path="/", secure=get_settings().cookie_secure, httponly=True
    )
    return out


# --------------------------------------------------------------------------
# Token and revocation endpoints (form-encoded, public clients)
# --------------------------------------------------------------------------


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    refresh_token: str
    scope: str


class OAuthErrorOut(BaseModel):
    error: str
    error_description: str


def _form_schema(fields: dict[str, str], required: list[str]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/x-www-form-urlencoded": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            name: {"type": "string", "description": text}
                            for name, text in fields.items()
                        },
                        "required": required,
                    }
                }
            },
        }
    }


async def oauth_form(request: Request) -> dict[str, str] | grants.OAuthError:
    """The form body, each parameter once (RFC 6749 3.2: none may repeat),
    or the error to answer with."""
    if not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        return grants.OAuthError(
            "invalid_request", "send application/x-www-form-urlencoded parameters"
        )
    form = await request.form()
    values: dict[str, str] = {}
    for key, value in form.multi_items():
        if key in values or not isinstance(value, str):
            return grants.OAuthError("invalid_request", f"repeated parameter: {key}")
        values[key] = value
    return values


OAuthForm = Annotated[dict[str, str] | grants.OAuthError, Depends(oauth_form)]


def _oauth_error(exc: grants.OAuthError) -> JSONResponse:
    return JSONResponse(
        {"error": exc.error, "error_description": exc.description},
        status_code=exc.status,
        headers=_NO_STORE,
    )


def _client(form: dict[str, str]) -> grants.Client:
    client = grants.CLIENTS.get(form.get("client_id", ""))
    if client is None:
        raise grants.OAuthError("invalid_client", "unknown client_id", status=401)
    return client


def _required(form: dict[str, str], *names: str) -> list[str]:
    missing = [n for n in names if not form.get(n)]
    if missing:
        raise grants.OAuthError("invalid_request", f"missing parameter: {missing[0]}")
    return [form[n] for n in names]


@oauth_router.post(
    "/token",
    response_model=TokenResponse,
    responses={400: {"model": OAuthErrorOut}, 401: {"model": OAuthErrorOut}},
    openapi_extra=_form_schema(
        {
            "grant_type": "`authorization_code` or `refresh_token`.",
            "client_id": "The pre-registered client, e.g. `purser-linux`.",
            "code": "authorization_code: the code from the redirect.",
            "redirect_uri": "authorization_code: the redirect_uri of the authorize request.",
            "code_verifier": "authorization_code: the PKCE verifier.",
            "refresh_token": "refresh_token: the newest refresh token.",
        },
        ["grant_type", "client_id"],
    ),
)
def token_endpoint(form: OAuthForm, session: DbSession) -> Response:
    """Exchange an authorization code, or a refresh token, for an access token
    (15 minutes, a person's session: writes made with it are the person's)
    and a new refresh token. Refresh tokens rotate on every use; presenting a
    spent one revokes the whole grant. Errors follow RFC 6749 5.2."""
    try:
        if isinstance(form, grants.OAuthError):
            raise form
        client = _client(form)
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            code, redirect_uri, verifier = _required(form, "code", "redirect_uri", "code_verifier")
            issued = grants.exchange_code(
                session,
                code=code,
                client_id=client.client_id,
                redirect_uri=redirect_uri,
                code_verifier=verifier,
            )
        elif grant_type == "refresh_token":
            (refresh,) = _required(form, "refresh_token")
            issued = grants.refresh(session, refresh_token=refresh, client_id=client.client_id)
        elif not grant_type:
            raise grants.OAuthError("invalid_request", "missing parameter: grant_type")
        else:
            raise grants.OAuthError("unsupported_grant_type", "unsupported grant_type")
    except grants.OAuthError as exc:
        # A refused reuse revoked a grant: that, and its audit rows, stand.
        session.commit()
        return _oauth_error(exc)
    session.commit()
    return JSONResponse(
        TokenResponse(
            access_token=issued.access_token,
            expires_in=issued.expires_in,
            refresh_token=issued.refresh_token,
            scope=issued.scope,
        ).model_dump(),
        headers=_NO_STORE,
    )


@oauth_router.post(
    "/revoke",
    responses={400: {"model": OAuthErrorOut}, 401: {"model": OAuthErrorOut}},
    openapi_extra=_form_schema(
        {
            "token": "A refresh token or an access token of the grant.",
            "token_type_hint": "Optional: `refresh_token` or `access_token`.",
            "client_id": "The client the grant was issued to.",
        },
        ["token", "client_id"],
    ),
)
def revoke_endpoint(form: OAuthForm, session: DbSession) -> Response:
    """Sign a device out (RFC 7009): the grant the token belongs to is
    revoked, with every token of it. 200 whether or not the token was valid."""
    try:
        if isinstance(form, grants.OAuthError):
            raise form
        client = _client(form)
        (token,) = _required(form, "token")
    except grants.OAuthError as exc:
        return _oauth_error(exc)
    grants.revoke_by_token(session, token=token, client_id=client.client_id)
    session.commit()
    return Response(status_code=status.HTTP_200_OK, headers=_NO_STORE)


# --------------------------------------------------------------------------
# Settings -> Signed-in devices
# --------------------------------------------------------------------------


class GrantOut(BaseModel):
    id: uuid.UUID
    client_id: str
    client_name: str
    device_name: str
    user_id: uuid.UUID
    user_email: str
    created_at: datetime
    last_used_at: datetime | None
    is_current: bool = Field(description="The device making this request.")


class GrantRename(BaseModel):
    device_name: str = Field(min_length=1, max_length=grants.DEVICE_NAME_MAX)


_NOT_FOUND = "signed-in device not found"


def _sees_everyone(session: Session, token: ApiToken) -> bool:
    """An approved administrator or an admin API token sees every device."""
    return grants.acts_as_admin(session, token)


def _manageable(session: Session, token: ApiToken, grant_id: uuid.UUID) -> OAuthGrant:
    grant = session.get(OAuthGrant, grant_id)
    if (
        grant is None
        or not grants.is_live(session, grant)
        or not (
            _sees_everyone(session, token)
            or (token.kind == "session" and grant.user_id == token.user_id)
        )
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, _NOT_FOUND)
    return grant


def _grant_out(
    grant: OAuthGrant, email: str, last_used: datetime | None, current: uuid.UUID | None
) -> GrantOut:
    client = grants.CLIENTS.get(grant.client_id)
    return GrantOut(
        id=grant.id,
        client_id=grant.client_id,
        client_name=client.name if client else grant.client_id,
        device_name=grant.device_name,
        user_id=grant.user_id,
        user_email=email,
        created_at=grant.created_at,
        last_used_at=last_used,
        is_current=grant.id == current,
    )


@oauth_router.get("/grants")
@live(TOKENS)
def list_grants(token: CurrentToken, session: DbSession) -> list[GrantOut]:
    """The signed-in devices: every browser and app signed in as you, or, with
    the admin scope, as anyone. Newest first. A person's own sign-in or an
    admin-scoped token; an agent's token gets 403."""
    if not (token.kind == "session" or _sees_everyone(session, token)):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "requires a person's sign-in or the admin scope"
        )
    now = datetime.now(UTC)
    stmt = (
        select(OAuthGrant, User.email)
        .join(User, User.id == OAuthGrant.user_id)
        .where(
            OAuthGrant.activated_at.is_not(None),
            OAuthGrant.revoked_at.is_(None),
            OAuthGrant.expires_at > now,
        )
        .order_by(OAuthGrant.created_at.desc())
    )
    if not _sees_everyone(session, token):
        stmt = stmt.where(OAuthGrant.user_id == token.user_id)
    rows = session.execute(stmt).all()
    used = dict(
        session.execute(
            select(ApiToken.grant_id, func.max(ApiToken.last_used_at))
            .where(ApiToken.grant_id.in_([g.id for g, _ in rows]))
            .group_by(ApiToken.grant_id)
        ).all()
    )
    out = []
    for grant, email in rows:
        if not grants.is_live(session, grant, now):
            continue
        seen = [t for t in (grant.last_used_at, used.get(grant.id)) if t is not None]
        out.append(_grant_out(grant, email, max(seen, default=None), token.grant_id))
    return out


@oauth_router.patch("/grants/{grant_id}")
def rename_grant(
    grant_id: uuid.UUID, body: GrantRename, token: CurrentToken, session: DbSession
) -> GrantOut:
    """Rename a signed-in device (audited `oauth.grant_rename`)."""
    grant = _manageable(session, token, grant_id)
    before = grant.device_name
    grant.device_name = grants.clean_device_name(body.device_name, before)
    audit.record(
        session,
        actor_token_id=token.id,
        action="oauth.grant_rename",
        entity_type="oauth_grant",
        entity_id=grant.id,
        before={"device_name": before},
        after={"device_name": grant.device_name},
    )
    session.commit()
    email = session.get_one(User, grant.user_id).email
    return _grant_out(grant, email, grant.last_used_at, token.grant_id)


@oauth_router.delete("/grants/{grant_id}")
def revoke_grant(grant_id: uuid.UUID, token: CurrentToken, session: DbSession) -> dict[str, str]:
    """Sign a device out: its refresh token and access tokens stop working and
    its live connection closes. Revoking your own current device signs this
    browser out. Audited `oauth.grant_revoke`."""
    grant = _manageable(session, token, grant_id)
    grants.revoke(session, grant, actor_token_id=token.id, reason="revoked")
    session.commit()
    return {"status": "revoked"}
