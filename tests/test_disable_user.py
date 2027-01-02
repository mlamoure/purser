"""Disabling and enabling a person (issue #1711, decision 465).

An administrator disables someone who should no longer have access: every way
in ends for good, nothing gets in while they are disabled, and enabling gives
nothing back. ``TestEveryWayIn`` walks each path a credential takes, three
times: with the person enabled (the path works), with only ``disabled_at``
set and nothing revoked (the check alone refuses), and disabled through the
route. ``test_every_place_that_loads_a_token_row_is_reviewed`` is what makes
a path added later ask the same question.
"""

import ast
import collections
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

import purser.db
from purser import event_subscriptions
from purser.admin import disabling, grants, password, security, service, setup_code
from purser.admin.auth import SESSION_COOKIE
from purser.api.app import create_app
from purser.live import hub as live_hub
from purser.models import (
    ApiToken,
    AuditLog,
    EventCallbackRequest,
    OAuthGrant,
    PasswordReset,
    User,
)
from tests import mock_oidc
from tests.conftest import ADMIN_CREDENTIALS, ADMIN_SETUP
from tests.people import add_person
from tests.plaid_fake import plaid_enabled  # noqa: F401 (fixture)
from tests.test_event_subscriptions import (  # noqa: F401 (fixtures)
    Receiver,
    _deliver,
    _spend,
    subscribed,
    world,
)
from tests.test_oauth_grants import (
    _authorize_params,
    _bearer,
    _browser_sign_in,
    _code,
    _exchange,
    _pkce,
    _refresh,
    _signed_in,
)
from tests.test_oidc import _callback, _oidc_env, _start
from tests.test_password_reset import (  # noqa: F401 (fixtures)
    MEMBER,
    NEW_PASSWORD,
    _audit,
    _blocked_on_a_lock_or_done,
    _HeldVerification,
    _host_code,
    _in_thread,
    _login,
    _racing,
    _redeem,
    _run_cli,
    _sso_session,
    _user,
    app,
    clock,
    no_migrate,
)

ROOT = Path(__file__).resolve().parents[1]
LEAVER = {"email": "leaver@example.com", "password": "leaver-horse-battery"}
ISSUER = "https://idp.example.com"
SUBJECT = "sub-leaver"


@pytest.fixture
def admin(app: FastAPI) -> Iterator[TestClient]:  # noqa: F811
    """The first-run admin, signed in; a member; and a second administrator,
    who is the one disabled."""
    with TestClient(app) as c:
        assert c.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
        add_person(**MEMBER)
        add_person(**LEAVER, role="admin")
        yield c


def _disable(client: TestClient, user_id: uuid.UUID) -> Any:
    return client.post(f"/users/{user_id}/disable")


def _enable(client: TestClient, user_id: uuid.UUID) -> Any:
    return client.post(f"/users/{user_id}/enable")


def _after(row: Any) -> dict[str, Any]:
    return dict(row.before_after["after"])


def _new_session() -> Session:
    return purser.db.get_sessionmaker()()


def _set_flag(user_id: uuid.UUID) -> None:
    """``disabled_at`` alone: nothing revoked, no password ended."""
    with _new_session() as session:
        session.execute(update(User).where(User.id == user_id).values(disabled_at=func.now()))
        live_hub.notify_revoked(session)
        session.commit()


# --------------------------------------------------------------------------
# Every way in
# --------------------------------------------------------------------------


@dataclass
class Person:
    """One of everything a person can get in with."""

    app: FastAPI
    id: uuid.UUID
    browser: TestClient
    api_token: str
    api_token_id: uuid.UUID
    native: dict[str, Any]
    exchange: tuple[str, str]  # an authorization code and its verifier
    reset_code: str
    anonymous: TestClient = field(init=False)

    def __post_init__(self) -> None:
        self.anonymous = TestClient(self.app)

    def cookie(self) -> dict[str, str]:
        return {
            "Origin": "http://testserver",
            "Cookie": f"{SESSION_COOKIE}={self.browser.cookies[SESSION_COOKIE]}",
        }


def _person(app: FastAPI) -> Person:  # noqa: F811
    browser = _browser_sign_in(app, **LEAVER)
    minted = browser.post(
        "/tokens", json={"name": "my-agent", "scopes": ["read", "write", "admin"]}
    ).json()
    native = _signed_in(browser)
    verifier, challenge = _pkce()
    code = _code(browser, challenge)
    # A sign-in request left waiting for consent in the browser.
    started = browser.get(
        "/oauth/authorize", params=_authorize_params(_pkce()[1]), follow_redirects=False
    )
    assert started.status_code == 303
    reset_code = setup_code.generate()
    with _new_session() as session:
        user = session.execute(select(User).where(User.email == LEAVER["email"])).scalar_one()
        user.oidc_issuer, user.oidc_subject = ISSUER, SUBJECT
        # Written beside the password, which issuing one would have ended.
        session.add(
            PasswordReset(
                user_id=user.id,
                code_hash=password.code_hash(reset_code),
                issued_via="admin",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        session.commit()
        user_id = user.id
    return Person(
        app=app,
        id=user_id,
        browser=browser,
        api_token=minted["token"],
        api_token_id=uuid.UUID(minted["id"]),
        native=native,
        exchange=(code, verifier),
        reset_code=reset_code,
    )


def _me(client: TestClient, raw: str) -> int:
    return int(client.get("/auth/me", headers=_bearer(raw)).status_code)


def _mcp(raw: str, path: str = "/mcp") -> int:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "example", "version": "1"},
        },
    }
    headers = {**_bearer(raw), "Accept": "application/json, text/event-stream"}
    with TestClient(create_app(), base_url="http://localhost") as running:
        return int(
            running.post(path, json=body, headers=headers, follow_redirects=False).status_code
        )


def _socket(path: str, headers: dict[str, str]) -> str | int:
    """The first frame's type, or the code the socket closed with."""
    with TestClient(create_app()) as running:
        try:
            with running.websocket_connect(path, headers=headers) as ws:
                return str(ws.receive_json()["type"])
        except WebSocketDisconnect as exc:
            return exc.code


def _subscription(p: Person) -> str | None:
    """Why a subscription made with their API token ends, asked on every
    delivery pass and again just before each request goes out."""
    sub: Any = SimpleNamespace(token_id=p.api_token_id, token_hash=security.hash_token(p.api_token))
    with _new_session() as session:
        return event_subscriptions._token_reason(session, sub, datetime.now(UTC))


def _sso(p: Person, **link: str | None) -> str:
    """A sign-in the provider vouches for, with the account's link as given.
    A refusal changes nothing, though its transaction is committed."""
    with _new_session() as session:
        session.execute(update(User).where(User.id == p.id).values(**link))
        session.commit()
        try:
            service.login_with_oidc(
                session,
                issuer=ISSUER,
                subject=SUBJECT,
                email=LEAVER["email"],
                email_verified=True,
                display_name=None,
                allow_provision=True,
            )
        except service.OidcAccountDisabled as exc:
            session.commit()
            stored = session.execute(
                select(User.oidc_issuer, User.oidc_subject).where(User.id == p.id)
            ).one()
            assert stored == (link["oidc_issuer"], link["oidc_subject"])
            return str(exc)
        session.commit()
        return "signed in"


def _token_endpoint(response: Any) -> str:
    return "tokens" if response.status_code == 200 else str(response.json()["error"])


def _use_code(p: Person) -> str:
    code, verifier = p.exchange
    answer = _token_endpoint(_exchange(p.anonymous, code, verifier))
    with _new_session() as session:
        activated = session.execute(
            select(OAuthGrant.activated_at).where(OAuthGrant.code_hash == grants._hash(code))
        ).scalar_one()
    assert (activated is not None) == (answer == "tokens")  # a refusal marks nothing used
    return answer


# path -> (what is tried, the answer while enabled, the answer while disabled)
WAYS: dict[str, tuple[Callable[[Person], Any], Any, Any]] = {
    # Using a credential.
    "REST, cookie": (lambda p: p.browser.get("/auth/me").status_code, 200, 401),
    "REST, API token": (lambda p: _me(p.anonymous, p.api_token), 200, 401),
    "REST, app": (lambda p: _me(p.anonymous, p.native["access_token"]), 200, 401),
    "MCP, API token": (lambda p: _mcp(p.api_token), 200, 401),
    "MCP, API token, trailing slash": (lambda p: _mcp(p.api_token, "/mcp/"), 200, 401),
    "MCP, app": (lambda p: _mcp(p.native["access_token"]), 200, 401),
    "/live, cookie": (lambda p: _socket("/live", p.cookie()), "ready", 4401),
    "/live, API token": (lambda p: _socket("/live", _bearer(p.api_token)), "ready", 4401),
    "/live, app": (lambda p: _socket("/live", _bearer(p.native["access_token"])), "ready", 4401),
    "agent socket": (lambda p: _socket("/agent-ui/socket", _bearer(p.api_token)), "hello", 4401),
    "event subscription": (_subscription, None, "revoked"),
    # Getting a credential.
    "password": (lambda p: _login(p.anonymous, **_pw()).status_code, 200, 401),
    "SSO, linked": (
        lambda p: _sso(p, oidc_issuer=ISSUER, oidc_subject=SUBJECT),
        "signed in",
        service.ACCOUNT_DISABLED,
    ),
    "SSO, linked before issuers were recorded": (
        lambda p: _sso(p, oidc_issuer=None, oidc_subject=SUBJECT),
        "signed in",
        service.ACCOUNT_DISABLED,
    ),
    "SSO, by email": (
        lambda p: _sso(p, oidc_issuer=None, oidc_subject=None),
        "signed in",
        service.ACCOUNT_DISABLED,
    ),
    "SSO, by email from another provider": (
        lambda p: _sso(p, oidc_issuer="https://old.example.com", oidc_subject="sub-old"),
        "signed in",
        service.ACCOUNT_DISABLED,
    ),
    "one-time code": (
        lambda p: _redeem(p.anonymous, LEAVER["email"], p.reset_code).status_code,
        200,
        403,
    ),
    "app consent": (
        lambda p: p.browser.post("/oauth/authorize/request", json={"allow": True}).status_code,
        200,
        401,
    ),
    "app code exchange": (_use_code, "tokens", "invalid_grant"),
    "app refresh": (
        lambda p: _token_endpoint(_refresh(p.anonymous, p.native["refresh_token"])),
        "tokens",
        "invalid_grant",
    ),
    "new API token, cookie": (
        lambda p: p.browser.post("/tokens", json={"name": "second"}).status_code,
        201,
        401,
    ),
    "new API token, API token": (
        lambda p: (
            p.anonymous.post(
                "/tokens", json={"name": "second"}, headers=_bearer(p.api_token)
            ).status_code
        ),
        201,
        401,
    ),
}


def _pw() -> dict[str, str]:
    return {"email": LEAVER["email"], "pw": LEAVER["password"]}


class TestEveryWayIn:
    @pytest.mark.parametrize("state", ["enabled", "only the flag", "disabled"])
    @pytest.mark.parametrize("way", WAYS)
    def test_a_disabled_person_is_refused(
        self,
        way: str,
        state: str,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
    ) -> None:
        person = _person(app)
        if state == "only the flag":
            _set_flag(person.id)
        elif state == "disabled":
            assert _disable(admin, person.id).status_code == 200
        attempt, works, refused = WAYS[way]
        assert attempt(person) == (works if state == "enabled" else refused)

    def test_the_first_code_of_a_new_person_is_refused(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        for email, off in [
            ("new-1@example.com", _set_flag),
            ("new-2@example.com", lambda user_id: _disable(admin, user_id)),
        ]:
            made = admin.post("/users", json={"email": email}).json()
            off(uuid.UUID(made["id"]))
            with TestClient(app) as person:
                refused = _redeem(person, email, made["reset_code"])
            assert refused.status_code == 403
            assert refused.json()["detail"] == password.REFUSED  # the one answer it gives
        # First-run setup counts disabled people, so it never opens again.
        for user_id in db_session.execute(select(User.id)).scalars():
            _set_flag(user_id)
        assert admin.get("/auth/setup/status").json() == {"setup_needed": False}
        assert admin.post("/auth/setup", json=ADMIN_SETUP).status_code == 409

    @pytest.mark.parametrize("state", ["only the flag", "disabled"])
    @pytest.mark.parametrize(
        ("credential", "path"),
        [("cookie", "/live"), ("API token", "/live"), ("API token", "/agent-ui/socket")],
    )
    def test_an_open_socket_closes_without_another_request(
        self,
        credential: str,
        path: str,
        state: str,
        admin: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With an API token, that token is the person's only credential: there
        is no signed-in device whose end would send the notice."""
        # No periodic re-check: only the commit's notice can close the socket.
        monkeypatch.setattr(live_hub, "CLOCK_SECONDS", 3600)
        person = _user(db_session, LEAVER["email"])
        if credential == "cookie":
            raw = service._mint_session(db_session, person, "password")
            headers = {
                "Origin": "http://testserver",
                "Cookie": f"{SESSION_COOKIE}={raw}",
            }
        else:
            _, raw = service.create_token(
                db_session, user=person, name="my-agent", scopes=["read"], actor_token_id=None
            )
            headers = _bearer(raw)
        db_session.commit()
        with (
            TestClient(create_app()) as elsewhere,
            elsewhere.websocket_connect(path, headers=headers) as ws,
        ):
            assert ws.receive_json()["type"] in ("ready", "hello")

            def until_closed() -> int:
                try:
                    while True:
                        ws.receive_json()
                except WebSocketDisconnect as exc:
                    return exc.code

            waiter, out = _in_thread(until_closed)
            if state == "disabled":
                assert _disable(admin, person.id).status_code == 200
            else:
                _set_flag(person.id)
            waiter.join(20)
            assert out.get("result") == 4401

    @pytest.mark.parametrize("state", ["only the flag", "disabled"])
    def test_a_subscription_delivers_nothing_more(
        self,
        state: str,
        world: TestClient,  # noqa: F811
        subscribed: tuple[Any, Receiver, dict[str, Any]],  # noqa: F811
        db_session: Session,
    ) -> None:
        """The first-run admin's agent subscribed; another administrator
        disables them."""
        _, receiver, _ = subscribed
        add_person(**LEAVER, role="admin")
        other = _browser_sign_in(world.app, **LEAVER)
        _spend(world, "-1.00")
        subscriber = _user(db_session, ADMIN_CREDENTIALS["email"]).id
        if state == "disabled":
            assert _disable(other, subscriber).status_code == 200
        else:
            _set_flag(subscriber)
        assert _deliver(other)["delivered"] == 0
        assert receiver.bodies() == []
        (terminated,) = receiver.bodies("terminated")
        assert terminated["error"]["code"] == event_subscriptions.FORBIDDEN

    def test_single_sign_on_says_so_and_is_audited(
        self, clean_db: None, migrated_engine: Any, db_session: Session
    ) -> None:
        op = mock_oidc.MockOP()
        op.start()
        try:
            with _oidc_env(op, auto_provision=True), TestClient(create_app()) as browser:
                user_id = add_person(mock_oidc.EMAIL, "sso-horse-battery")
                _set_flag(user_id)
                refused = _callback(browser)
                assert refused.status_code == 403
                assert refused.json()["detail"] == (
                    "this account is disabled; ask an administrator to enable it"
                )
                assert SESSION_COOKIE not in browser.cookies
                # An email the provider does not vouch for learns nothing.
                op.extra_claims = {"email_verified": False}
                assert "email_verified" in _callback(browser).json()["detail"]
        finally:
            op.stop()
        (row,) = _audit(db_session, "auth.login_failed")
        assert _after(row) == {
            "email": mock_oidc.EMAIL,
            "ip": "testclient",
            "method": "oidc",
            "reason": "disabled",
        }
        assert row.actor_token_id is None
        person = _user(db_session, mock_oidc.EMAIL)
        assert (person.oidc_issuer, person.oidc_subject) == (None, None)


# Every place in the package that loads an ``api_tokens`` row, counted per
# function, and why it is right for a disabled person's token. "asks" means
# the row is used to act or stay connected as the person, and the function
# itself asks ``service.token_is_live``. A new site, or one more in a listed
# function, fails until it is reviewed in here.
ASKS = "asks"
REVIEWED_TOKEN_LOADS: dict[tuple[str, str], tuple[int, str]] = {
    ("purser/admin/service.py", "authenticate_token"): (1, ASKS),
    ("purser/admin/grants.py", "is_live"): (1, ASKS),
    ("purser/agent_ui/live_presence.py", "_active_agent"): (1, ASKS),
    ("purser/event_subscriptions.py", "_token_reason"): (1, ASKS),
    ("purser/live/hub.py", "_principal_states"): (1, "principal_state asks"),
    ("purser/live/hub.py", "check_principal"): (1, "principal_state asks"),
    ("purser/agent_ui/live_routes.py", "_agent_token"): (1, "_require_live asks"),
    ("purser/admin/grants.py", "_mint"): (1, "exchange_code and refresh refused already"),
    # The row of a caller this request or socket has authenticated.
    ("purser/admin/routes.py", "logout"): (1, "the caller"),
    ("purser/admin/routes.py", "list_tokens"): (2, "what the caller may see"),
    ("purser/admin/routes.py", "revoke_token"): (1, "to end it"),
    ("purser/admin/service.py", "create_token"): (2, "the caller, and the token it replaces"),
    ("purser/agent_ui/live_presence.py", "renew"): (1, "the socket's, checked on this pong"),
    ("purser/event_subscriptions.py", "finish_subscribe"): (1, "the caller"),
    ("purser/mcp/_registry.py", "_token_row"): (1, "the caller"),
    # Ending tokens, or listing them.
    ("purser/admin/disabling.py", "live_api_tokens"): (1, "names, and what disabling ends"),
    ("purser/admin/grants.py", "revoke_by_token"): (1, "to end its grant"),
    ("purser/admin/oauth.py", "list_grants"): (1, "last use"),
    ("purser/admin/password.py", "end_sessions"): (1, "the one to keep"),
    ("purser/admin/service.py", "cleanup_sessions"): (3, "dead sessions"),
    ("purser/admin/audit_routes.py", "_query"): (2, "the audit log's names"),
    ("purser/admin/audit_routes.py", "options"): (1, "the audit log's names"),
    ("purser/agent_ui/settings.py", "_last_contact"): (1, "a name"),
    ("purser/event_callback_requests.py", "list_for_admin"): (1, "a name"),
    ("purser/event_subscriptions.py", "list_for_admin"): (1, "a name"),
    # Who did something: attribution, never authority.
    ("purser/agent_ui/live_changes.py", "browser_messages"): (1, "who wrote"),
    ("purser/audit.py", "_actor_values"): (1, "who wrote"),
    ("purser/audit.py", "add_call"): (1, "who called"),
    ("purser/audit.py", "list_sessions"): (1, "who called"),
    ("purser/hand_entries.py", "_author"): (1, "who wrote"),
    ("purser/hand_entries.py", "_entry_provenance"): (1, "who decided"),
    ("purser/history.py", "_Context"): (1, "who wrote"),
    ("purser/replacement.py", "_take_transfer"): (1, "who decided"),
    ("purser/replacement.py", "_give_back_transfer"): (1, "who wrote"),
    ("purser/replacement.py", "take"): (1, "who wrote"),
    ("purser/replacement.py", "undo"): (1, "who wrote"),
    ("purser/replacement.py", "_give_back_payee"): (1, "who wrote"),
    ("purser/replacement.py", "_give_back_category"): (1, "who wrote"),
    ("purser/schedule_lines.py", "give_back"): (1, "who wrote"),
}


def _names_token(node: ast.AST) -> bool:
    """``ApiToken``, ``ApiToken.id`` or ``models.ApiToken``."""
    if isinstance(node, ast.Attribute):
        return node.attr == "ApiToken" or _names_token(node.value)
    return isinstance(node, ast.Name) and node.id == "ApiToken"


def _token_loads() -> tuple[collections.Counter[tuple[str, str]], set[tuple[str, str]]]:
    """How often each function (or class) loads ``ApiToken`` rows, and which
    of them call ``token_is_live``."""
    loads: collections.Counter[tuple[str, str]] = collections.Counter()
    asks: set[tuple[str, str]] = set()

    def walk(node: ast.AST, rel: str, site: str) -> None:
        if site == "<module>" and isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        ):
            site = node.name
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if called in ("get", "get_one", "select", "query") and any(
                _names_token(arg) for arg in node.args
            ):
                loads[(rel, site)] += 1
            if called == "token_is_live":
                asks.add((rel, site))
        for child in ast.iter_child_nodes(node):
            walk(child, rel, site)

    for path in sorted((ROOT / "purser").rglob("*.py")):
        walk(ast.parse(path.read_text()), path.relative_to(ROOT).as_posix(), "<module>")
    return loads, asks


def test_every_place_that_loads_a_token_row_is_reviewed() -> None:
    loads, asks = _token_loads()
    expected = {site: count for site, (count, _) in REVIEWED_TOKEN_LOADS.items()}
    assert dict(loads) == expected, {
        "new or more": {k: v for k, v in loads.items() if expected.get(k) != v},
        "gone or fewer": {k: v for k, v in expected.items() if loads.get(k) != v},
    }
    must_ask = {site for site, (_, why) in REVIEWED_TOKEN_LOADS.items() if why == ASKS} | {
        ("purser/live/hub.py", "principal_state"),
        ("purser/agent_ui/live_routes.py", "_require_live"),
    }
    assert must_ask <= asks


# --------------------------------------------------------------------------
# Disabling
# --------------------------------------------------------------------------


class TestDisable:
    def test_it_ends_everything_and_says_what(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        person = _person(app)
        second = person.browser.post("/tokens", json={"name": "budget-script"}).json()
        gone = person.browser.post("/tokens", json={"name": "old"}).json()
        assert person.browser.delete(f"/tokens/{gone['id']}").status_code == 200
        listed = {u["email"]: u for u in admin.get("/users").json()}
        assert listed[LEAVER["email"]]["api_tokens"] == ["my-agent", "budget-script"]
        assert listed[MEMBER["email"]]["api_tokens"] == []
        assert listed[LEAVER["email"]]["disabled_at"] is None

        answer = _disable(admin, person.id)
        assert answer.status_code == 200, answer.text
        assert answer.json()["disabled_at"] is not None
        listed = {u["email"]: u for u in admin.get("/users").json()}
        row = listed[LEAVER["email"]]
        assert row["disabled_at"] == answer.json()["disabled_at"]
        assert row["api_tokens"] == [] and row["password_reset_expires_at"] is None
        assert row["has_password"] and row["has_oidc"]  # what Enable's question needs

        (disabled,) = _audit(db_session, "user.disable")
        me = _user(db_session, ADMIN_CREDENTIALS["email"])
        assert disabled.entity_id == person.id
        actor = db_session.get_one(ApiToken, disabled.actor_token_id)
        assert actor.user_id == me.id and actor.kind == "session"
        # The browser and the app; the app that had not used its code yet is
        # ended too, and was no sign-in.
        assert _after(disabled) == {
            "sessions_ended": 2,
            "tokens_revoked": 2,
            "code_ended": True,
        }
        revoked = [r for r in _audit(db_session, "token.revoke") if r.actor_token_id == actor.id]
        assert {r.entity_id for r in revoked} == {person.api_token_id, uuid.UUID(second["id"])}

    def test_nobody_else_is_touched(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        mine = admin.post("/tokens", json={"name": "household-agent"}).json()["token"]
        member = _browser_sign_in(app, **MEMBER)
        native = _signed_in(member)
        _, theirs = service.create_token(
            db_session,
            user=_user(db_session, MEMBER["email"]),
            name="agent",
            scopes=["read"],
            actor_token_id=None,
        )
        db_session.commit()
        assert _disable(admin, _user(db_session, LEAVER["email"]).id).status_code == 200
        assert admin.get("/auth/me").status_code == 200
        assert member.get("/auth/me").status_code == 200
        with TestClient(app) as anonymous:
            for raw in (mine, theirs, native["access_token"]):
                assert _me(anonymous, raw) == 200
            assert _token_endpoint(_refresh(anonymous, native["refresh_token"])) == "tokens"
            assert _login(anonymous, MEMBER["email"], MEMBER["password"]).status_code == 200

    def test_what_they_entered_stays_with_their_name(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        person = _browser_sign_in(app, **LEAVER)
        account = person.post(
            "/accounts", json={"name": "Cash", "type": "cash", "path": "assets.cash"}
        )
        assert account.status_code == 201
        hook = person.post(
            "/webhooks", json={"url": "https://hooks.example.com/x", "event_types": ["*"]}
        )
        assert hook.status_code == 201, hook.text
        assert _disable(admin, _user(db_session, LEAVER["email"]).id).status_code == 200
        assert "Cash" in {a["name"] for a in admin.get("/accounts").json()}
        (kept,) = admin.get("/webhooks").json()
        assert kept["active"] is True  # a webhook has no owner: it keeps sending
        (row,) = [s for s in _audit(db_session, "account.create") if s.entity_type == "account"]
        author = db_session.get_one(ApiToken, row.actor_token_id)
        assert db_session.get_one(User, author.user_id).email == LEAVER["email"]

    def test_disabling_twice_changes_nothing(self, admin: TestClient, db_session: Session) -> None:
        user_id = _user(db_session, LEAVER["email"]).id
        first = _disable(admin, user_id)
        again = _disable(admin, user_id)
        assert again.status_code == 200 and again.json() == first.json()
        assert len(_audit(db_session, "user.disable")) == 1

    def test_an_sso_only_person_keeps_having_no_password(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        sso = _sso_session(app, db_session)
        user_id = _user(db_session, "sso@example.com").id
        assert _disable(admin, user_id).json()["has_password"] is False
        assert sso.get("/auth/me").status_code == 401
        sso.close()
        enabled = _enable(admin, user_id)
        assert enabled.status_code == 200
        assert enabled.json()["reset_code"] is None and enabled.json()["reset_url"] is None
        assert _user(db_session, "sso@example.com").password_hash is None


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------


class TestGuards:
    def test_nobody_disables_themselves(self, admin: TestClient, db_session: Session) -> None:
        refused = _disable(admin, _user(db_session, ADMIN_CREDENTIALS["email"]).id)
        assert refused.status_code == 409
        assert refused.json()["detail"] == "You cannot disable your own account."
        assert admin.get("/auth/me").status_code == 200

    @pytest.mark.parametrize("act", ["disable", "enable"])
    def test_only_an_administrators_own_sign_in(
        self,
        act: str,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        """A member, an API token with every scope, and an administrator's app
        whose sign-in did not approve their role."""
        user_id = _user(db_session, LEAVER["email"]).id
        url = f"/users/{user_id}/{act}"
        token = admin.post(
            "/tokens", json={"name": "ops", "scopes": ["read", "write", "admin"]}
        ).json()["token"]
        native = _signed_in(admin)["access_token"]
        member = _browser_sign_in(app, **MEMBER)
        assert member.post(url).status_code == 403
        with TestClient(app) as anonymous:
            assert anonymous.post(url).status_code == 401
            for raw in (token, native):
                assert anonymous.post(url, headers=_bearer(raw)).status_code == 403
        assert _user(db_session, LEAVER["email"]).disabled_at is None

    def test_unknown_and_not_disabled(self, admin: TestClient, db_session: Session) -> None:
        for act in (_disable, _enable):
            assert act(admin, uuid.uuid4()).status_code == 404
        refused = _enable(admin, _user(db_session, LEAVER["email"]).id)
        assert refused.status_code == 409
        assert refused.json()["detail"] == "leaver@example.com is not disabled."

    def test_an_administrator_gets_no_code_for_a_disabled_person(
        self, admin: TestClient, db_session: Session
    ) -> None:
        user_id = _user(db_session, LEAVER["email"]).id
        assert _disable(admin, user_id).status_code == 200
        refused = admin.post(f"/users/{user_id}/password-reset")
        assert refused.status_code == 409
        assert refused.json()["detail"] == (
            "leaver@example.com is disabled. Enable them, and you get a code to give them."
        )
        assert not db_session.execute(select(PasswordReset)).first()

    def test_both_rows_are_locked_in_id_order(
        self, admin: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whoever disables whom, so two administrators disabling each other
        wait for each other instead of deadlocking."""
        locked: list[uuid.UUID] = []
        real = service.lock_user

        def spy(session: Session, user_id: uuid.UUID, *, for_write: bool) -> Any:
            locked.append(user_id)
            return real(session, user_id, for_write=for_write)

        me = _user(db_session, ADMIN_CREDENTIALS["email"]).id
        others = [_user(db_session, LEAVER["email"]).id]
        # Ids on both sides of the caller's.
        while len({other < me for other in others}) < 2:
            others.append(add_person(f"p{len(others)}@example.com", "some-horse-battery"))
        monkeypatch.setattr(service, "lock_user", spy)
        for other in others:
            locked.clear()
            assert _disable(admin, other).status_code == 200
            assert locked == sorted((me, other))

    @pytest.mark.parametrize("first_to_act", ["admin", "leaver"])
    def test_two_administrators_disabling_each_other_leave_one(
        self,
        first_to_act: str,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        leaver = _browser_sign_in(app, **LEAVER)
        people = {
            "admin": (admin, _user(db_session, ADMIN_CREDENTIALS["email"]).id),
            "leaver": (leaver, _user(db_session, LEAVER["email"]).id),
        }
        winner_client, winner = people.pop(first_to_act)
        ((loser_client, loser),) = people.values()
        first = _new_session()
        try:
            disabling.disable(first, user_id=loser, caller=_session_token(first, winner_client))
            thread, out = _in_thread(lambda: _disable(loser_client, winner))
            waited = _blocked_on_a_lock_or_done(out["done"])
            first.commit()
        finally:
            first.close()
        thread.join(30)
        assert waited, "the second administrator did not wait"
        assert "error" not in out and out["result"].status_code == 401
        assert out["result"].json()["detail"] == "invalid or expired credentials"
        assert winner_client.get("/auth/me").status_code == 200
        with _new_session() as session:
            assert not service.is_disabled(session, winner)
            assert service.is_disabled(session, loser)
        assert len(_audit(db_session, "user.disable")) == 1


def _session_token(session: Session, client: TestClient) -> ApiToken:
    token = service.authenticate_token(session, client.cookies[SESSION_COOKIE], touch=False)
    assert token is not None
    return token


# --------------------------------------------------------------------------
# What a disabled administrator had already asked for
# --------------------------------------------------------------------------


@dataclass
class UnderWay:
    """Who and what an administrator's request can act on."""

    boss: uuid.UUID  # the administrator who disables the leaver
    boss_token: uuid.UUID
    boss_device: uuid.UUID
    webhook: uuid.UUID
    origin_request: uuid.UUID


# Every action of an administrator that gives or changes someone's access to
# Purser or its data: other people, sign-in settings, where data is sent.
ACCESS: dict[str, Callable[[TestClient, UnderWay], Any]] = {
    "a reset code for the one who disables": lambda c, u: c.post(f"/users/{u.boss}/password-reset"),
    "a new administrator": lambda c, u: c.post(
        "/users", json={"email": "new@example.com", "role": "admin"}
    ),
    "a new SSO-only person": lambda c, u: c.post(
        "/users", json={"email": "new@example.com", "sso_only": True}
    ),
    "unlinking single sign-on": lambda c, u: c.delete(f"/users/{u.boss}/oidc"),
    "revoking someone's token": lambda c, u: c.delete(f"/tokens/{u.boss_token}"),
    "signing someone's device out": lambda c, u: c.delete(f"/oauth/grants/{u.boss_device}"),
    "a setting": lambda c, u: c.put("/config", json={"oidc_auto_provision": True}),
    "resetting a setting": lambda c, u: c.delete("/config/oidc_auto_provision"),
    "the bank provider's keys": lambda c, u: c.put(
        "/plaid/keys",
        json={"client_id": "synthetic-id", "secret": "synthetic-key", "environment": "sandbox"},
    ),
    "a new webhook": lambda c, u: c.post(
        "/webhooks",
        json={"url": "https://hooks.example.com/b", "event_types": ["*"], "secret": "s" * 32},
    ),
    "a webhook's address": lambda c, u: c.patch(
        f"/webhooks/{u.webhook}", json={"url": "https://hooks.example.com/c"}
    ),
    "allowing an agent's receiver": lambda c, u: c.post(
        f"/events/callback-requests/{u.origin_request}/approve"
    ),
}


class TestUnderWay:
    """An administrator is disabled while a request of theirs is past its
    sign-in check. Whatever gives or changes access looks at them again under
    the lock disabling takes, and is refused."""

    @pytest.fixture
    def under_way(
        self,
        plaid_enabled: None,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> UnderWay:
        boss = _user(db_session, ADMIN_CREDENTIALS["email"])
        boss.oidc_issuer, boss.oidc_subject = ISSUER, "sub-boss"
        made = admin.post("/tokens", json={"name": "my-agent", "scopes": ["read"]})
        assert made.status_code == 201, made.text
        hook = admin.post(
            "/webhooks",
            json={"url": "https://hooks.example.com/a", "event_types": ["*"], "secret": "s" * 32},
        )
        assert hook.status_code == 201, hook.text
        asked = EventCallbackRequest(
            token_id=uuid.UUID(made.json()["id"]), origin="https://agent.example.com"
        )
        db_session.add(asked)
        db_session.commit()
        device = db_session.execute(
            select(OAuthGrant.id).where(OAuthGrant.user_id == boss.id)
        ).scalar_one()
        return UnderWay(
            boss=boss.id,
            boss_token=uuid.UUID(made.json()["id"]),
            boss_device=device,
            webhook=uuid.UUID(hook.json()["id"]),
            origin_request=asked.id,
        )

    @pytest.mark.parametrize("action", ACCESS)
    def test_a_disabled_administrators_request_changes_no_access(
        self,
        action: str,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
        under_way: UnderWay,
    ) -> None:
        leaver = _browser_sign_in(app, **LEAVER)
        leaver_id = _user(db_session, LEAVER["email"]).id
        first = _new_session()
        try:
            disabling.disable(first, user_id=leaver_id, caller=_session_token(first, admin))
            thread, out = _in_thread(lambda: ACCESS[action](leaver, under_way))
            waited = _blocked_on_a_lock_or_done(out["done"])
            first.commit()
        finally:
            first.close()
        thread.join(30)
        assert "error" not in out, out
        assert (out["result"].status_code, waited) == (401, True), out["result"].text
        assert out["result"].json()["detail"] == "invalid or expired credentials"
        theirs = select(ApiToken.id).where(ApiToken.user_id == leaver_id)
        changed = select(AuditLog.action).where(
            AuditLog.actor_token_id.in_(theirs), AuditLog.kind == "change"
        )
        assert db_session.execute(changed).scalars().all() == ["auth.login"]
        # The one who disabled them is untouched.
        assert admin.get("/auth/me").status_code == 200
        with TestClient(app) as again:
            assert (
                _login(again, ADMIN_CREDENTIALS["email"], ADMIN_CREDENTIALS["password"]).status_code
                == 200
            )

    @pytest.mark.parametrize("action", ACCESS)
    def test_the_same_request_works_for_an_administrator(
        self,
        action: str,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        under_way: UnderWay,
    ) -> None:
        """So the refusals above are the disabling's, not a bad request's."""
        leaver = _browser_sign_in(app, **LEAVER)
        response = ACCESS[action](leaver, under_way)
        assert response.status_code in (200, 201), response.text


# --------------------------------------------------------------------------
# Races
# --------------------------------------------------------------------------


class TestRaces:
    """The first session holds the lock with its change uncommitted; the
    second waits, then decides on what was committed."""

    @pytest.fixture
    def held(self, admin: TestClient, db_session: Session) -> Iterator[Session]:
        """A session in which the leaver is disabled, not yet committed."""
        user_id = _user(db_session, LEAVER["email"]).id
        first = _new_session()
        # Loaded before the lock, as a route does: the lock's own read decides.
        disabling.disable(first, user_id=user_id, caller=_session_token(first, admin))
        yield first
        first.close()

    def test_a_code_asked_for_meanwhile_is_not_issued(
        self, held: Session, admin: TestClient, db_session: Session
    ) -> None:
        user_id = _user(db_session, LEAVER["email"]).id

        def ask(session: Session) -> Any:
            user = session.get_one(User, user_id)
            assert user.disabled_at is None  # a stale copy, as the route's would be
            return password.issue_reset(session, user=user, caller=_session_token(session, admin))

        out = _racing(held, ask)
        assert out["waited"] and isinstance(out["error"], password.PersonDisabled)
        db_session.expire_all()
        assert not db_session.execute(select(PasswordReset)).first()

    def test_a_code_being_used_meanwhile_sets_nothing(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
        no_migrate: None,  # noqa: F811
    ) -> None:
        """With the server's code, whose row disabling leaves."""
        code = _host_code(LEAVER["email"])
        first = _new_session()
        user = _user(db_session, LEAVER["email"])
        disabling.disable(first, user_id=user.id, caller=_session_token(first, admin))
        out = _racing(
            first,
            lambda s: password.redeem(
                s, email=LEAVER["email"], code=code, new_password=NEW_PASSWORD
            ),
        )
        assert out["waited"] and "error" not in out and out["result"] is None
        assert db_session.execute(select(PasswordReset.issued_via)).scalar_one() == "host"

    def test_a_disabled_person_cannot_enable_themselves_from_a_request_under_way(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        user_id = _user(db_session, LEAVER["email"]).id
        leaver = _browser_sign_in(app, **LEAVER)
        first = _new_session()
        disabling.disable(first, user_id=user_id, caller=_session_token(first, admin))
        with _new_session() as other:
            caller = _session_token(other, leaver)  # authenticated before the commit
            other.commit()
            out = _racing(
                first, lambda s: disabling.enable(s, user_id=user_id, caller=s.merge(caller))
            )
        assert out["waited"] and isinstance(out["error"], service.CallerSignedOut)
        assert _user(db_session, LEAVER["email"]).disabled_at is not None

    def test_a_sign_in_that_verified_the_password_gets_no_session(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        held = _HeldVerification(monkeypatch, LEAVER["password"])
        with TestClient(app) as someone:
            thread, out = _in_thread(lambda: _login(someone, **_pw()))
            assert held.held.wait(30)
            assert _disable(admin, _user(db_session, LEAVER["email"]).id).status_code == 200
            held.release.set()
            thread.join(30)
            assert "error" not in out and out["result"].status_code == 401
            assert someone.get("/auth/me").status_code == 401

    def test_a_sign_in_that_locked_first_is_ended(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        user_id = _user(db_session, LEAVER["email"]).id
        first = _new_session()
        try:
            login = service.login_with_password(first, **LEAVER)
            assert login is not None
            thread, out = _in_thread(lambda: _disable(admin, user_id))
            waited = _blocked_on_a_lock_or_done(out["done"])
            first.commit()
        finally:
            first.close()
        thread.join(30)
        assert waited and out["result"].status_code == 200
        assert _after(_audit(db_session, "user.disable")[0])["sessions_ended"] == 1
        assert _enable(admin, user_id).status_code == 200
        with TestClient(app) as early:
            early.cookies.set(SESSION_COOKIE, login[1])
            assert early.get("/auth/me").status_code == 401

    def test_two_enabling_at_once_issue_one_code(
        self, admin: TestClient, db_session: Session
    ) -> None:
        user_id = _user(db_session, LEAVER["email"]).id
        assert _disable(admin, user_id).status_code == 200
        first = _new_session()
        _, issued = disabling.enable(first, user_id=user_id, caller=_session_token(first, admin))
        assert issued is not None

        def again(session: Session) -> Any:
            # Held, so the session keeps this copy from before the lock.
            stale = session.get_one(User, user_id)
            assert stale.disabled_at is not None
            return disabling.enable(session, user_id=user_id, caller=_session_token(session, admin))

        out = _racing(first, again)
        assert out["waited"] and str(out["error"]) == "leaver@example.com is not disabled."
        stored = db_session.execute(select(PasswordReset.code_hash)).scalar_one()
        assert stored == password.code_hash(issued.code)


# --------------------------------------------------------------------------
# Enabling
# --------------------------------------------------------------------------


class TestEnable:
    def test_it_gives_nothing_back_but_a_code(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        person = _person(app)
        assert _disable(admin, person.id).status_code == 200
        answer = _enable(admin, person.id)
        assert answer.status_code == 200, answer.text
        body = answer.json()
        assert body["disabled_at"] is None
        assert body["reset_url"].endswith("/reset-password") and body["expires_at"]
        # Nothing the person held works again.
        for way in (
            "REST, cookie",
            "REST, API token",
            "REST, app",
            "MCP, API token",
            "/live, API token",
            "agent socket",
            "event subscription",
            "password",
            "one-time code",
            "app consent",
            "app code exchange",
            "app refresh",
            "new API token, API token",
        ):
            attempt, _, refused = WAYS[way]
            assert attempt(person) == refused, way
        # Single sign-on does, and so does the new code.
        assert WAYS["SSO, linked"][0](person) == "signed in"
        with TestClient(app) as fresh:
            assert _redeem(fresh, LEAVER["email"], body["reset_code"]).status_code == 200
            assert fresh.get("/auth/me").json()["user"]["role"] == "admin"
            assert fresh.post("/tokens", json={"name": "my-agent"}).status_code == 201

        (enabled,) = _audit(db_session, "user.enable")
        assert enabled.entity_id == person.id and enabled.actor_token_id is not None
        assert _after(enabled) == {"via": "admin", "sessions_ended": 0, "tokens_revoked": 0}
        (issued,) = _audit(db_session, "user.password_reset_issued")
        assert _after(issued)["via"] == "admin"
        rows = [*_audit(db_session, "user.enable"), issued]
        assert body["reset_code"] not in str([r.before_after for r in rows])

    def test_what_appeared_while_they_were_disabled_stays_dead(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
    ) -> None:
        """A request under way when the person was disabled commits its token
        and its sign-in just after."""
        user = _user(db_session, LEAVER["email"])
        assert _disable(admin, user.id).status_code == 200
        user = _user(db_session, LEAVER["email"])
        late, raw_token = service.create_token(
            db_session, user=user, name="late", scopes=["read"], actor_token_id=None
        )
        raw_session = service._mint_session(db_session, user, "oidc")
        db_session.commit()
        with TestClient(app) as anonymous:
            for raw in (raw_token, raw_session):
                assert _me(anonymous, raw) == 401
            assert _enable(admin, user.id).status_code == 200
            for raw in (raw_token, raw_session):
                assert _me(anonymous, raw) == 401
        (enabled,) = _audit(db_session, "user.enable")
        assert _after(enabled) == {"via": "admin", "sessions_ended": 1, "tokens_revoked": 1}
        assert _audit(db_session, "token.revoke")[-1].entity_id == late.id

    def test_a_code_from_the_server_is_not_got_around(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
        no_migrate: None,  # noqa: F811
    ) -> None:
        """Disable works with one outstanding and the code then does not; an
        administrator cannot enable the person and take a code instead (#870);
        the server can."""
        user_id = _user(db_session, LEAVER["email"]).id
        code = _host_code(LEAVER["email"])
        assert _disable(admin, user_id).status_code == 200
        assert _after(_audit(db_session, "user.disable")[0])["code_ended"] is False
        with TestClient(app) as person:
            assert _redeem(person, LEAVER["email"], code).status_code == 403
            refused = _enable(admin, user_id)
            assert refused.status_code == 409
            assert refused.json()["detail"] == disabling.HOST_CODE.format(email=LEAVER["email"])
            assert _user(db_session, LEAVER["email"]).disabled_at is not None
            assert not _audit(db_session, "user.enable")

            enabled = _run_cli("reset-password", LEAVER["email"], "--enable")
            assert enabled.exit_code == 0, enabled.output
            assert _redeem(person, LEAVER["email"], code).status_code == 403  # replaced
            fresh = enabled.output.splitlines()[0].rsplit(": ", 1)[1]
            assert _redeem(person, LEAVER["email"], fresh).status_code == 200


# --------------------------------------------------------------------------
# The host command
# --------------------------------------------------------------------------


class TestHostCommand:
    def test_a_disabled_person_is_refused_without_the_flag(
        self,
        admin: TestClient,
        db_session: Session,
        no_migrate: None,  # noqa: F811
    ) -> None:
        user_id = _user(db_session, LEAVER["email"]).id
        assert _disable(admin, user_id).status_code == 200
        before = _user(db_session, LEAVER["email"]).password_hash
        result = _run_cli("reset-password", LEAVER["email"])
        assert result.exit_code == 1
        assert result.output == (
            "error: leaver@example.com is disabled, so they cannot sign in. Nothing was "
            "changed. To enable them, run this command again with --enable.\n"
        )
        person = _user(db_session, LEAVER["email"])
        assert person.disabled_at is not None and person.password_hash == before
        assert not db_session.execute(select(PasswordReset)).first()
        unknown = _run_cli("reset-password", "who@example.com").output
        assert "  leaver@example.com (admin, disabled)\n" in unknown
        assert "  member@example.com (member)\n" in unknown

    def test_with_the_flag_the_person_gets_in(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
        no_migrate: None,  # noqa: F811
    ) -> None:
        assert _disable(admin, _user(db_session, LEAVER["email"]).id).status_code == 200
        result = _run_cli("reset-password", LEAVER["email"], "--enable")
        assert result.exit_code == 0, result.output
        code_line, page_line, closing = result.output.splitlines()
        assert "/reset-password" in page_line
        assert closing == (
            "leaver@example.com is enabled again. Their old password and old API tokens "
            "do not come back."
        )
        with TestClient(app) as person:
            code = code_line.rsplit(": ", 1)[1]
            assert _redeem(person, LEAVER["email"], code).status_code == 200
        (row,) = _audit(db_session, "user.enable")
        assert row.actor_token_id is None
        assert _after(row) == {
            "via": "host",
            "sessions_ended": 0,
            "tokens_revoked": 0,
            "command": "purser reset-password",
        }

    def test_an_sso_only_person_is_enabled_and_gets_no_code(
        self,
        app: FastAPI,  # noqa: F811
        admin: TestClient,
        db_session: Session,
        no_migrate: None,  # noqa: F811
    ) -> None:
        _sso_session(app, db_session).close()
        assert _disable(admin, _user(db_session, "sso@example.com").id).status_code == 200
        assert _run_cli("reset-password", "sso@example.com").exit_code == 1
        result = _run_cli("reset-password", "sso@example.com", "--enable")
        assert result.exit_code == 0
        assert result.output == (
            "sso@example.com is enabled again and signs in through SSO. There is no code, "
            "because the account has no Purser password. Their old API tokens do not come back.\n"
        )
        person = _user(db_session, "sso@example.com")
        assert person.disabled_at is None and person.password_hash is None
        assert not db_session.execute(select(PasswordReset)).first()
        # Enabled, the flag changes nothing: the ordinary refusal.
        again = _run_cli("reset-password", "sso@example.com", "--enable")
        assert again.exit_code == 1 and "only through SSO" in again.output

    def test_the_flag_changes_nothing_for_someone_who_is_enabled(
        self,
        admin: TestClient,
        db_session: Session,
        no_migrate: None,  # noqa: F811
    ) -> None:
        result = _run_cli("reset-password", ADMIN_CREDENTIALS["email"], "--enable")
        assert result.exit_code == 0
        assert result.output.splitlines()[-1] == (
            "The old password no longer works, and 1 signed-in device(s) were signed out. "
            "API tokens keep working."
        )
        assert not _audit(db_session, "user.enable")


def test_browser_refusal_disabled(clean_db: None, migrated_engine: Any) -> None:
    op = mock_oidc.MockOP()
    op.start()
    try:
        with _oidc_env(op, auto_provision=True), TestClient(create_app()) as browser:
            _set_flag(add_person(mock_oidc.EMAIL, "sso-horse-battery"))
            refused = browser.get(
                _start(browser), headers={"Accept": "text/html"}, follow_redirects=False
            )
            assert refused.status_code == 303
            assert refused.headers["location"] == "/?sso=disabled"
            assert SESSION_COOKIE not in browser.cookies
    finally:
        op.stop()
