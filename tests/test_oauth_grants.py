"""Purser as an OAuth 2.1 authorization server, a grant per device (#1330).

The native client's path through ``/oauth/*`` (RFC 8414 discovery, the
authorization code with PKCE S256 and ``state``, RFC 8252 loopback redirects,
refresh rotation with reuse detection, RFC 7009 revocation), the web sign-in's
``purser-web`` grant, Settings -> Signed-in devices, HUMAN attribution of a
grant's writes, and revocation closing the live socket.
"""

import base64
import hashlib
import secrets
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from starlette.websockets import WebSocketDisconnect

import purser
from purser import db
from purser.admin import grants, oauth, security, service
from purser.admin.auth import SESSION_COOKIE
from purser.api.app import create_app
from purser.live import hub as live_hub
from purser.models import ApiToken, AuditLog, OAuthGrant, User
from tests import mock_oidc
from tests.conftest import ADMIN_CREDENTIALS, today
from tests.people import add_person
from tests.test_oidc import _oidc_env, _through_op

REDIRECT = "http://127.0.0.1:53682/callback"
NATIVE_CLIENTS = {grants.LINUX: "Purser for Linux", grants.MAC: "Purser for Mac"}
FIREFOX = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _authorize_params(challenge: str, **over: str | None) -> dict[str, str]:
    params: dict[str, str | None] = {
        "response_type": "code",
        "client_id": grants.LINUX,
        "redirect_uri": REDIRECT,
        "state": "client-state-1",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "device_name": "Example laptop",
        **over,
    }
    return {k: v for k, v in params.items() if v is not None}


def _query(location: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


def _code(
    browser: TestClient,
    challenge: str,
    redirect_uri: str = REDIRECT,
    client_id: str = grants.LINUX,
) -> str:
    """A signed-in browser goes through /oauth/authorize and allows it."""
    params = _authorize_params(challenge, redirect_uri=redirect_uri, client_id=client_id)
    started = browser.get("/oauth/authorize", params=params, follow_redirects=False)
    assert started.status_code == 303, started.text
    assert started.headers["location"] == oauth.CONSENT_PAGE
    pending = browser.get("/oauth/authorize/request")
    assert pending.status_code == 200, pending.text
    assert pending.json()["client_name"] == NATIVE_CLIENTS[client_id]
    assert pending.json()["device_name"] == "Example laptop"
    answer = browser.post("/oauth/authorize/request", json={"allow": True})
    assert answer.status_code == 200, answer.text
    target = answer.json()["redirect_to"]
    assert target.startswith(redirect_uri + "?")
    back = _query(target)
    assert back["state"] == "client-state-1"
    assert back["iss"] == "http://testserver"
    return back["code"]


def _exchange(
    client: TestClient, code: str, verifier: str, redirect_uri: str = REDIRECT, **over: str
) -> Any:
    form = {
        "grant_type": "authorization_code",
        "client_id": grants.LINUX,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        **over,
    }
    return client.post("/oauth/token", data=form)


def _refresh(client: TestClient, refresh_token: str, client_id: str = grants.LINUX) -> Any:
    return client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
        },
    )


def _signed_in(browser: TestClient, client_id: str = grants.LINUX) -> dict[str, Any]:
    """A native client's grant for the browser's user: the token response."""
    verifier, challenge = _pkce()
    code = _code(browser, challenge, client_id=client_id)
    tokens = _exchange(browser, code, verifier, client_id=client_id)
    assert tokens.status_code == 200, tokens.text
    assert tokens.headers["cache-control"] == "no-store"
    body: dict[str, Any] = tokens.json()
    return body


def _bearer(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


def _works(client: TestClient, raw: str) -> bool:
    return client.get("/auth/me", headers=_bearer(raw)).status_code == 200


@pytest.fixture
def anonymous(admin_client: TestClient) -> TestClient:
    """A client that is not signed in (the native app's own HTTP client)."""
    client = TestClient(admin_client.app)
    return client


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------


def test_discovery_names_the_endpoints_and_versions(client: TestClient) -> None:
    meta = client.get("/.well-known/oauth-authorization-server")
    assert meta.status_code == 200
    body = meta.json()
    assert body["issuer"] == "http://testserver"
    assert body["authorization_endpoint"] == "http://testserver/oauth/authorize"
    assert body["token_endpoint"] == "http://testserver/oauth/token"
    assert body["revocation_endpoint"] == "http://testserver/oauth/revoke"
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert body["token_endpoint_auth_methods_supported"] == ["none"]
    assert body["authorization_response_iss_parameter_supported"] is True
    assert body["purser_version"] == purser.__version__
    assert body["purser_oldest_client_version"] == oauth.OLDEST_CLIENT_VERSION


def test_behind_a_trusted_tls_proxy_the_issuer_is_https(
    migrated_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RFC 8414 3.3: the issuer is the URL the client used. Behind a proxy
    that terminates TLS, that is https only when the proxy is trusted
    (FORWARDED_ALLOW_IPS); otherwise its X-Forwarded-Proto is a client's own
    header and is ignored."""
    proto = {"X-Forwarded-Proto": "https"}
    with TestClient(create_app()) as untrusted:
        meta = untrusted.get("/.well-known/oauth-authorization-server", headers=proto).json()
        assert meta["issuer"] == "http://testserver"
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    with TestClient(create_app()) as behind_proxy:
        meta = behind_proxy.get("/.well-known/oauth-authorization-server", headers=proto).json()
    assert meta["issuer"] == "https://testserver"
    assert meta["token_endpoint"] == "https://testserver/oauth/token"
    assert meta["authorization_endpoint"] == "https://testserver/oauth/authorize"


def test_the_oldest_client_version_is_a_release_not_newer_than_this_one() -> None:
    def parts(v: str) -> tuple[int, ...]:
        return tuple(int(x) for x in v.split("."))

    assert parts(oauth.OLDEST_CLIENT_VERSION) <= parts(purser.__version__)


# --------------------------------------------------------------------------
# The code flow, password and SSO
# --------------------------------------------------------------------------


@pytest.mark.parametrize("client_id", NATIVE_CLIENTS)
def test_password_sign_in_produces_a_grant_and_tokens(
    admin_client: TestClient, anonymous: TestClient, client_id: str
) -> None:
    tokens = _signed_in(admin_client, client_id)
    assert tokens["token_type"] == "Bearer"
    assert tokens["expires_in"] == 900
    assert tokens["scope"] == "read write admin"
    assert tokens["refresh_token"].startswith(grants.REFRESH_PREFIX)
    assert _works(anonymous, tokens["access_token"])
    with db.get_sessionmaker()() as session:
        token = session.execute(
            select(ApiToken).where(ApiToken.name.like(f"session:{client_id}:%"))
        ).scalar_one()
        assert token.kind == "session"
        grant = session.get_one(OAuthGrant, token.grant_id)
        assert grant.client_id == client_id
        assert grant.device_name == "Example laptop"
        assert grant.activated_at is not None
        # The sliding refresh lifetime starts now.
        assert grant.expires_at > datetime.now(UTC) + timedelta(days=89)


def test_sso_sign_in_resumes_the_pending_request(clean_db: None, migrated_engine: Any) -> None:
    op = mock_oidc.MockOP()
    op.start()
    try:
        with _oidc_env(op, auto_provision=True), TestClient(create_app()) as browser:
            verifier, challenge = _pkce()
            started = browser.get(
                "/oauth/authorize", params=_authorize_params(challenge), follow_redirects=False
            )
            assert started.status_code == 303
            # Not signed in yet: the consent page needs a session.
            cancelled = browser.get(
                "/auth/oidc/callback?error=access_denied",
                headers={"Accept": "text/html"},
                follow_redirects=False,
            )
            assert cancelled.status_code == 303
            assert cancelled.headers["location"] == "/authorize?sso=cancelled"
            assert browser.get("/oauth/authorize/request").status_code == 401
            login = browser.get("/auth/oidc/login", follow_redirects=False)
            back = browser.get(_through_op(login.headers["location"]), follow_redirects=False)
            assert back.status_code == 303, back.text
            assert back.headers["location"] == oauth.CONSENT_PAGE
            answer = browser.post("/oauth/authorize/request", json={"allow": True})
            code = _query(answer.json()["redirect_to"])["code"]
            tokens = _exchange(browser, code, verifier)
            assert tokens.status_code == 200, tokens.text
            me = browser.get("/auth/me", headers=_bearer(tokens.json()["access_token"]))
            assert me.json()["user"]["email"] == mock_oidc.EMAIL
    finally:
        op.stop()


def test_an_sso_sign_in_without_a_pending_request_goes_home(
    clean_db: None, migrated_engine: Any
) -> None:
    op = mock_oidc.MockOP()
    op.start()
    try:
        with _oidc_env(op, auto_provision=True), TestClient(create_app()) as browser:
            login = browser.get("/auth/oidc/login", follow_redirects=False)
            back = browser.get(_through_op(login.headers["location"]), follow_redirects=False)
            assert back.headers["location"] == "/"
    finally:
        op.stop()


def test_any_loopback_port_and_ipv6_are_accepted(admin_client: TestClient) -> None:
    for uri in ("http://127.0.0.1:1/callback", "http://[::1]:65535/callback"):
        verifier, challenge = _pkce()
        code = _code(admin_client, challenge, redirect_uri=uri)
        assert _exchange(admin_client, code, verifier, redirect_uri=uri).status_code == 200


def test_refusing_consent_sends_access_denied(admin_client: TestClient) -> None:
    _, challenge = _pkce()
    admin_client.get("/oauth/authorize", params=_authorize_params(challenge))
    answer = admin_client.post("/oauth/authorize/request", json={"allow": False})
    back = _query(answer.json()["redirect_to"])
    assert back["error"] == "access_denied"
    assert back["state"] == "client-state-1"
    assert "code" not in back
    # The request is spent either way.
    assert admin_client.get("/oauth/authorize/request").status_code == 404


def test_only_the_browser_session_answers_consent(admin_client: TestClient) -> None:
    tokens = _signed_in(admin_client)
    _, challenge = _pkce()
    admin_client.get("/oauth/authorize", params=_authorize_params(challenge))
    refused = admin_client.post(
        "/oauth/authorize/request",
        json={"allow": True},
        headers=_bearer(tokens["access_token"]),
    )
    assert refused.status_code == 403
    agent = admin_client.post("/tokens", json={"name": "agent"}).json()["token"]
    assert (
        admin_client.post(
            "/oauth/authorize/request", json={"allow": True}, headers=_bearer(agent)
        ).status_code
        == 403
    )


# --------------------------------------------------------------------------
# Validation: redirect URI, state, PKCE, code reuse
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "http://localhost:53682/callback",  # RFC 8252 8.3: an IP literal, not localhost
        "https://127.0.0.1:53682/callback",
        "http://127.0.0.1:53682/other",
        "http://127.0.0.1:53682/callback?x=1",
        "http://127.0.0.1:53682/callback#frag",
        "http://user@127.0.0.1:53682/callback",
        "http://192.0.2.10:53682/callback",
        "http://127.0.0.1:notaport/callback",
    ],
)
def test_a_redirect_uri_the_client_may_not_use_is_never_redirected_to(
    client: TestClient, redirect_uri: str
) -> None:
    _, challenge = _pkce()
    resp = client.get(
        "/oauth/authorize",
        params=_authorize_params(challenge, redirect_uri=redirect_uri),
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert "location" not in resp.headers
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.parametrize("client_id", ["unknown-app", grants.WEB, None])
def test_an_unknown_client_gets_an_error_page(client: TestClient, client_id: str | None) -> None:
    _, challenge = _pkce()
    resp = client.get(
        "/oauth/authorize",
        params=_authorize_params(challenge, client_id=client_id),
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert "location" not in resp.headers


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge": "too-short"}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
    ],
)
def test_other_mistakes_go_back_to_the_client_with_state(
    client: TestClient, over: dict[str, str | None], error: str
) -> None:
    _, challenge = _pkce()
    resp = client.get(
        "/oauth/authorize", params=_authorize_params(challenge, **over), follow_redirects=False
    )
    assert resp.status_code == 303
    back = _query(resp.headers["location"])
    assert resp.headers["location"].startswith(REDIRECT + "?")
    assert back["error"] == error
    assert back["state"] == "client-state-1"
    assert back["iss"] == "http://testserver"
    assert oauth.request_cookie_name() not in resp.cookies


def test_state_is_required(client: TestClient) -> None:
    _, challenge = _pkce()
    resp = client.get(
        "/oauth/authorize", params=_authorize_params(challenge, state=None), follow_redirects=False
    )
    back = _query(resp.headers["location"])
    assert back["error"] == "invalid_request"
    assert "state" not in back


def test_a_repeated_parameter_is_refused(client: TestClient) -> None:
    _, challenge = _pkce()
    params = [*_authorize_params(challenge).items(), ("state", "second")]
    resp = client.get("/oauth/authorize", params=params, follow_redirects=False)
    back = _query(resp.headers["location"])
    assert back["error"] == "invalid_request"
    assert "state" not in back


def test_a_wrong_verifier_fails_and_leaves_the_code_usable(admin_client: TestClient) -> None:
    verifier, challenge = _pkce()
    code = _code(admin_client, challenge)
    other, _ = _pkce()
    for bad in (other, "short"):
        resp = _exchange(admin_client, code, bad)
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_grant"
    assert _exchange(admin_client, code, verifier).status_code == 200


def test_the_redirect_uri_must_match_exactly_at_the_token_endpoint(
    admin_client: TestClient,
) -> None:
    verifier, challenge = _pkce()
    code = _code(admin_client, challenge)
    wrong = _exchange(admin_client, code, verifier, redirect_uri="http://127.0.0.1:1/callback")
    assert wrong.json()["error"] == "invalid_grant"
    missing = admin_client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": grants.LINUX,
            "code": code,
            "code_verifier": verifier,
        },
    )
    assert missing.json() == {
        "error": "invalid_request",
        "error_description": "missing parameter: redirect_uri",
    }
    assert _exchange(admin_client, code, verifier).status_code == 200


def test_a_reused_code_revokes_the_grant(admin_client: TestClient, anonymous: TestClient) -> None:
    verifier, challenge = _pkce()
    code = _code(admin_client, challenge)
    first = _exchange(admin_client, code, verifier).json()
    assert _works(anonymous, first["access_token"])
    again = _exchange(admin_client, code, verifier)
    assert again.status_code == 400
    assert again.json()["error"] == "invalid_grant"
    assert not _works(anonymous, first["access_token"])
    assert _refresh(anonymous, first["refresh_token"]).json()["error"] == "invalid_grant"
    with db.get_sessionmaker()() as session:
        actions = set(session.execute(select(AuditLog.action)).scalars())
    assert {"oauth.code_reuse", "oauth.grant_revoke"} <= actions


def test_an_expired_code_is_refused(admin_client: TestClient) -> None:
    verifier, challenge = _pkce()
    code = _code(admin_client, challenge)
    with db.get_sessionmaker()() as session:
        session.execute(update(OAuthGrant).values(expires_at=datetime.now(UTC)))
        session.commit()
    assert _exchange(admin_client, code, verifier).json()["error"] == "invalid_grant"


def test_token_endpoint_errors(anonymous: TestClient) -> None:
    unknown = anonymous.post("/oauth/token", data={"grant_type": "refresh_token"})
    assert unknown.status_code == 401
    assert unknown.json()["error"] == "invalid_client"
    grant_type = anonymous.post(
        "/oauth/token", data={"grant_type": "password", "client_id": grants.LINUX}
    )
    assert grant_type.json()["error"] == "unsupported_grant_type"
    as_json = anonymous.post("/oauth/token", json={"grant_type": "refresh_token"})
    assert as_json.json()["error"] == "invalid_request"
    repeated = anonymous.post(
        "/oauth/token",
        content="grant_type=refresh_token&grant_type=refresh_token&client_id=purser-linux",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert repeated.json()["error"] == "invalid_request"


# --------------------------------------------------------------------------
# Refresh rotation and reuse
# --------------------------------------------------------------------------


def test_refresh_rotates_and_reuse_revokes_the_whole_grant(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    first = _signed_in(admin_client)
    second = _refresh(anonymous, first["refresh_token"])
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["refresh_token"] != first["refresh_token"]
    assert _works(anonymous, second_body["access_token"])
    # The spent refresh token presented again: someone else has a copy.
    reused = _refresh(anonymous, first["refresh_token"])
    assert reused.json()["error"] == "invalid_grant"
    assert not _works(anonymous, first["access_token"])
    assert not _works(anonymous, second_body["access_token"])
    assert _refresh(anonymous, second_body["refresh_token"]).json()["error"] == "invalid_grant"
    with db.get_sessionmaker()() as session:
        reasons = [
            row.before_after["after"]["reason"]
            for row in session.execute(
                select(AuditLog).where(AuditLog.action == "oauth.grant_revoke")
            ).scalars()
        ]
    assert reasons == ["refresh_reuse"]


def _audit_count() -> int:
    with db.get_sessionmaker()() as session:
        return len(session.execute(select(AuditLog.id)).all())


def _grant_tokens() -> list[ApiToken]:
    with db.get_sessionmaker()() as session:
        return list(
            session.execute(select(ApiToken).where(ApiToken.grant_id.is_not(None))).scalars()
        )


def test_a_refresh_is_upkeep_one_access_row_and_no_audit_row(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    first = _signed_in(admin_client)
    (row,) = [t for t in _grant_tokens() if t.name.startswith("session:purser-linux:")]
    audited = _audit_count()
    tokens = first
    for _ in range(3):
        refreshed = _refresh(anonymous, tokens["refresh_token"])
        assert refreshed.status_code == 200, refreshed.text
        tokens = refreshed.json()
    # No token.create, no new row: the device stays one actor.
    assert _audit_count() == audited
    (same,) = [t for t in _grant_tokens() if t.name.startswith("session:purser-linux:")]
    assert same.id == row.id
    # The newest access token works; the replaced ones stop at once.
    assert _works(anonymous, tokens["access_token"])
    assert not _works(anonymous, first["access_token"])


def test_a_refresh_after_cleanup_removed_the_idle_access_row_makes_a_new_one(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    first = _signed_in(admin_client)
    with db.get_sessionmaker()() as session:
        session.execute(
            update(ApiToken)
            .where(ApiToken.name.like("session:purser-linux:%"))
            .values(
                expires_at=datetime.now(UTC) - timedelta(days=1),
                last_used_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        session.commit()
        service.cleanup_sessions(session)
        session.commit()
    assert not [t for t in _grant_tokens() if t.name.startswith("session:purser-linux:")]
    again = _refresh(anonymous, first["refresh_token"])
    assert again.status_code == 200, again.text
    assert _works(anonymous, again.json()["access_token"])


def test_reuse_is_caught_however_long_the_device_was_offline(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    """A copy of the device's refresh token is used while the device is away
    for weeks; when the device comes back, its own (now replaced) token is
    still recognised as reuse and the attacker's tokens die with the grant."""
    device = _signed_in(admin_client)
    stolen = _refresh(anonymous, device["refresh_token"]).json()
    for _ in range(3):
        stolen = _refresh(anonymous, stolen["refresh_token"]).json()
    # Weeks pass: the hourly cleanup runs; nothing about reuse expires.
    with db.get_sessionmaker()() as session:
        session.execute(
            update(OAuthGrant)
            .where(OAuthGrant.client_id == grants.LINUX)
            .values(last_used_at=datetime.now(UTC) - timedelta(days=30))
        )
        session.commit()
        service.cleanup_sessions(session)
        session.commit()
    back = _refresh(anonymous, device["refresh_token"])
    assert back.json()["error"] == "invalid_grant"
    assert not _works(anonymous, stolen["access_token"])
    assert _refresh(anonymous, stolen["refresh_token"]).json()["error"] == "invalid_grant"


def test_a_refresh_token_is_a_family_and_a_secret(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    tokens = _signed_in(admin_client)
    family, _, secret = tokens["refresh_token"].removeprefix(grants.REFRESH_PREFIX).partition(".")
    assert family and secret
    with db.get_sessionmaker()() as session:
        grant = session.execute(
            select(OAuthGrant).where(OAuthGrant.client_id == grants.LINUX)
        ).scalar_one()
        # Only the current secret's digest is stored, never a token.
        assert grant.refresh_family == family
        assert grant.refresh_hash == security.hash_token(secret)
    # Malformed and unknown tokens are refused and revoke nothing.
    for bad in ("purser_rt_", "purser_rt_nodot", "not-a-token", "purser_rt_unknown.secret"):
        assert _refresh(anonymous, bad).json()["error"] == "invalid_grant"
    assert _works(anonymous, tokens["access_token"])
    # The family with any other secret is reuse.
    forged = f"{grants.REFRESH_PREFIX}{family}.another-secret"
    assert _refresh(anonymous, forged).json()["error"] == "invalid_grant"
    assert not _works(anonymous, tokens["access_token"])


def test_an_mcp_event_subscription_stops_when_its_token_is_replaced(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    from types import SimpleNamespace

    from purser import event_subscriptions
    from purser.mcp import mount

    tokens = _signed_in(admin_client)
    # The MCP principal carries the digest of the credential it presented,
    # which a subscription is bound to.
    principal = mount._authenticate(tokens["access_token"])
    assert principal is not None
    assert principal.token_hash == security.hash_token(tokens["access_token"])
    sub: Any = SimpleNamespace(
        token_id=principal.token_id,
        token_hash=principal.token_hash,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        origin="https://agent.example.com",
    )
    allowed = {"https://agent.example.com"}
    with db.get_sessionmaker()() as session:
        assert event_subscriptions._token_reason(session, sub, datetime.now(UTC)) is None
    assert _refresh(anonymous, tokens["refresh_token"]).status_code == 200
    with db.get_sessionmaker()() as session:
        ending = event_subscriptions._ending(session, sub, datetime.now(UTC), allowed)
    assert ending is not None
    assert ending[0] == "token_rotated"


def test_refresh_slides_the_grant_lifetime_from_the_setting(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    assert admin_client.put("/config", json={"grant_ttl_days": 30}).status_code == 200
    first = _signed_in(admin_client)
    with db.get_sessionmaker()() as session:
        session.execute(
            update(OAuthGrant)
            .where(OAuthGrant.client_id == grants.LINUX)
            .values(expires_at=datetime.now(UTC) + timedelta(days=1))
        )
        session.commit()
    assert _refresh(anonymous, first["refresh_token"]).status_code == 200
    with db.get_sessionmaker()() as session:
        grant = session.execute(
            select(OAuthGrant).where(OAuthGrant.client_id == grants.LINUX)
        ).scalar_one()
        assert grant.expires_at > datetime.now(UTC) + timedelta(days=29)
        assert grant.expires_at < datetime.now(UTC) + timedelta(days=31)


def test_an_expired_grant_cannot_refresh(admin_client: TestClient, anonymous: TestClient) -> None:
    first = _signed_in(admin_client)
    with db.get_sessionmaker()() as session:
        session.execute(
            update(OAuthGrant)
            .where(OAuthGrant.client_id == grants.LINUX)
            .values(expires_at=datetime.now(UTC))
        )
        session.commit()
    assert _refresh(anonymous, first["refresh_token"]).json()["error"] == "invalid_grant"


def test_another_client_cannot_refresh_and_does_not_spend_the_token(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    first = _signed_in(admin_client)
    other = anonymous.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": grants.WEB,
            "refresh_token": first["refresh_token"],
        },
    )
    assert other.json()["error"] == "invalid_grant"
    assert _refresh(anonymous, first["refresh_token"]).status_code == 200


# --------------------------------------------------------------------------
# Attribution
# --------------------------------------------------------------------------


def test_writes_made_with_a_grant_token_are_the_persons(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    assert (
        admin_client.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        ).status_code
        == 201
    )
    assert (
        admin_client.post(
            "/categories",
            json={"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
        ).status_code
        == 201
    )
    tokens = _signed_in(admin_client)
    created = anonymous.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.dining",
            "amount": "-12.50",
            "date": today().isoformat(),
        },
        headers=_bearer(tokens["access_token"]),
    )
    assert created.status_code == 201, created.text
    detail = admin_client.get(f"/transactions/{created.json()['id']}").json()
    assert detail["origin"] == "human"


# --------------------------------------------------------------------------
# Revocation
# --------------------------------------------------------------------------


def test_rfc7009_revocation_signs_the_device_out(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    tokens = _signed_in(admin_client)
    # Another client's id changes nothing; neither does an unknown token.
    for form in (
        {"token": tokens["refresh_token"], "client_id": grants.WEB},
        {"token": "purser_rt_unknown", "client_id": grants.LINUX},
    ):
        assert anonymous.post("/oauth/revoke", data=form).status_code == 200
    assert _works(anonymous, tokens["access_token"])
    assert anonymous.post("/oauth/revoke", data={"token": "x"}).status_code == 401
    done = anonymous.post(
        "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": grants.LINUX}
    )
    assert done.status_code == 200
    assert not _works(anonymous, tokens["access_token"])
    assert _refresh(anonymous, tokens["refresh_token"]).json()["error"] == "invalid_grant"


def test_revoking_with_an_access_token_ends_the_grant(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    tokens = _signed_in(admin_client)
    anonymous.post(
        "/oauth/revoke",
        data={
            "token": tokens["access_token"],
            "token_type_hint": "access_token",
            "client_id": grants.LINUX,
        },
    )
    assert _refresh(anonymous, tokens["refresh_token"]).json()["error"] == "invalid_grant"


# --------------------------------------------------------------------------
# The web app's grant and Settings -> Signed-in devices
# --------------------------------------------------------------------------


def _browser_sign_in(app: Any, email: str, password: str) -> TestClient:
    browser = TestClient(app, headers={"User-Agent": FIREFOX})
    assert browser.post("/auth/login", json={"email": email, "password": password}).is_success
    return browser


def test_web_sign_in_creates_a_purser_web_grant_that_owns_the_cookie(
    admin_client: TestClient,
) -> None:
    browser = _browser_sign_in(admin_client.app, **ADMIN_CREDENTIALS)
    devices = browser.get("/oauth/grants").json()
    mine = [d for d in devices if d["is_current"]]
    assert len(mine) == 1
    assert mine[0]["client_id"] == grants.WEB
    assert mine[0]["device_name"] == "Firefox on Linux"
    # The setup sign-in is a device too.
    assert len(devices) == 2
    with db.get_sessionmaker()() as session:
        raw = browser.cookies[SESSION_COOKIE]
        token = service.authenticate_token(session, raw)
        assert token is not None
        assert str(token.grant_id) == mine[0]["id"]
    # Signing out revokes that device.
    assert browser.post("/auth/logout").is_success
    ids = {d["id"] for d in admin_client.get("/oauth/grants").json()}
    assert mine[0]["id"] not in ids


@pytest.mark.parametrize("client_id", NATIVE_CLIENTS)
def test_devices_list_last_use_rename_and_revoke(
    admin_client: TestClient, anonymous: TestClient, client_id: str
) -> None:
    tokens = _signed_in(admin_client, client_id)
    assert _works(anonymous, tokens["access_token"])
    (app,) = [d for d in admin_client.get("/oauth/grants").json() if d["client_id"] == client_id]
    assert app["client_name"] == NATIVE_CLIENTS[client_id]
    assert app["last_used_at"] is not None
    renamed = admin_client.patch(
        f"/oauth/grants/{app['id']}", json={"device_name": "  Work\tlaptop "}
    )
    assert renamed.status_code == 200
    assert renamed.json()["device_name"] == "Work laptop"
    assert admin_client.delete(f"/oauth/grants/{app['id']}").json() == {"status": "revoked"}
    assert not _works(anonymous, tokens["access_token"])
    refused = _refresh(anonymous, tokens["refresh_token"], client_id)
    assert refused.json()["error"] == "invalid_grant"
    assert admin_client.delete(f"/oauth/grants/{app['id']}").status_code == 404


def test_a_member_sees_only_their_devices_and_the_admin_sees_all(
    admin_client: TestClient,
) -> None:
    member = {"email": "member@example.com", "password": "member-password-1"}
    add_person(**member)
    browser = _browser_sign_in(admin_client.app, **member)
    theirs = browser.get("/oauth/grants").json()
    assert [d["user_email"] for d in theirs] == ["member@example.com"]
    everyone = admin_client.get("/oauth/grants").json()
    assert {d["user_email"] for d in everyone} == {"member@example.com", "admin@example.com"}
    admins = next(d for d in everyone if d["user_email"] == "admin@example.com")
    assert browser.delete(f"/oauth/grants/{admins['id']}").status_code == 404
    assert (
        browser.patch(f"/oauth/grants/{admins['id']}", json={"device_name": "x"}).status_code == 404
    )
    # The admin signs the member's browser out.
    assert admin_client.delete(f"/oauth/grants/{theirs[0]['id']}").status_code == 200
    assert browser.get("/auth/me").status_code == 401
    # An agent's token sees no devices.
    agent = admin_client.post("/tokens", json={"name": "agent"}).json()["token"]
    assert admin_client.get("/oauth/grants", headers=_bearer(agent)).status_code == 403


def test_a_password_change_signs_out_other_devices_native_included(
    admin_client: TestClient, anonymous: TestClient
) -> None:
    tokens = _signed_in(admin_client)
    changed = admin_client.post(
        "/auth/password",
        json={
            "current_password": ADMIN_CREDENTIALS["password"],
            "new_password": "a-brand-new-password",
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["sessions_ended"] == 1
    assert _refresh(anonymous, tokens["refresh_token"]).json()["error"] == "invalid_grant"
    # This browser stays signed in, as a new session of a device.
    assert admin_client.get("/auth/me").status_code == 200
    assert len(admin_client.get("/oauth/grants").json()) == 1


def test_a_password_change_ends_a_code_not_yet_exchanged(admin_client: TestClient) -> None:
    verifier, challenge = _pkce()
    code = _code(admin_client, challenge)
    changed = admin_client.post(
        "/auth/password",
        json={
            "current_password": ADMIN_CREDENTIALS["password"],
            "new_password": "a-brand-new-password",
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["sessions_ended"] == 0
    assert _exchange(admin_client, code, verifier).json()["error"] == "invalid_grant"


def test_revoking_a_session_token_revokes_its_device(admin_client: TestClient) -> None:
    browser = _browser_sign_in(admin_client.app, **ADMIN_CREDENTIALS)
    session_id = next(t["id"] for t in browser.get("/tokens").json() if t["is_current"])
    assert admin_client.delete(f"/tokens/{session_id}").is_success
    assert browser.get("/auth/me").status_code == 401
    assert len(admin_client.get("/oauth/grants").json()) == 1


def test_cleanup_deletes_devices_that_are_over(admin_client: TestClient) -> None:
    _, challenge = _pkce()
    _code(admin_client, challenge)  # a code never exchanged
    with db.get_sessionmaker()() as session:
        session.execute(
            update(OAuthGrant)
            .where(OAuthGrant.activated_at.is_(None))
            .values(expires_at=datetime.now(UTC))
        )
        # A browser signed in and out with no other request: nothing anchors
        # its session, so the cleanup deletes it, and its grant after it.
        user = session.execute(select(User)).scalar_one()
        raw = service._mint_session(session, user, "password", device_name="Firefox on Linux")
        token = service.authenticate_token(session, raw)
        assert token is not None and token.grant_id is not None
        service.revoke_token(session, token=token, actor_token_id=token.id)
        session.commit()
        assert len(session.execute(select(OAuthGrant.id)).all()) == 3
        service.cleanup_sessions(session)
        session.commit()
        left = session.execute(select(OAuthGrant)).scalars().all()
        assert [g.client_id for g in left] == [grants.WEB]  # the setup sign-in's
        assert left[0].revoked_at is None


# --------------------------------------------------------------------------
# Revocation closes the live socket
# --------------------------------------------------------------------------


def test_revoking_a_device_closes_its_live_socket_at_once(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No periodic re-check: only the revocation notice can close the socket.
    monkeypatch.setattr(live_hub, "CLOCK_SECONDS", 3600)
    browser = _browser_sign_in(admin_client.app, **ADMIN_CREDENTIALS)
    device = next(d for d in browser.get("/oauth/grants").json() if d["is_current"])
    headers = {
        "Origin": "http://testserver",
        "Cookie": f"{SESSION_COOKIE}={browser.cookies[SESSION_COOKIE]}",
    }
    closed: list[int] = []
    with (
        TestClient(create_app()) as live,
        live.websocket_connect("/live", headers=headers) as ws,
    ):
        assert ws.receive_json()["type"] == "ready"

        def wait() -> None:
            try:
                while True:
                    ws.receive_json()
            except WebSocketDisconnect as exc:
                closed.append(exc.code)

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        assert admin_client.delete(f"/oauth/grants/{device['id']}").is_success
        waiter.join(timeout=20)
        assert closed == [4401]


def test_a_refresh_closes_a_socket_opened_with_the_replaced_token(
    admin_client: TestClient, anonymous: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The access row outlives each token: a socket is bound to the token it
    opened with, and the client opens it again with its new one."""
    monkeypatch.setattr(live_hub, "CLOCK_SECONDS", 3600)
    tokens = _signed_in(admin_client)
    headers = {
        "Origin": "http://testserver",
        "Cookie": f"{SESSION_COOKIE}={tokens['access_token']}",
    }
    closed: list[int] = []
    with (
        TestClient(create_app()) as live,
        live.websocket_connect("/live", headers=headers) as ws,
    ):
        assert ws.receive_json()["type"] == "ready"

        def wait() -> None:
            try:
                while True:
                    ws.receive_json()
            except WebSocketDisconnect as exc:
                closed.append(exc.code)

        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        renewed = _refresh(anonymous, tokens["refresh_token"]).json()
        waiter.join(timeout=20)
        assert closed == [4401]
        fresh = {**headers, "Cookie": f"{SESSION_COOKIE}={renewed['access_token']}"}
        with live.websocket_connect("/live", headers=fresh) as again:
            assert again.receive_json()["type"] == "ready"
