"""Legacy native grants retain the limits explicitly approved at sign-in (#1443).


Completeness is structural and pinned here: every route behind the
role dependencies is called with a legacy device token and must refuse, and
every reference to ``is_admin`` and ``SCOPE_ADMIN`` in the package is counted
at a reviewed site, so an admin check added later either carries the rule or
fails ``test_every_admin_scope_reference_is_a_reviewed_site``.
"""

import ast
import collections
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from purser import audit, db
from purser.admin import grants, oauth
from purser.admin.auth import (
    BROWSER_ONLY_CODE,
    SESSION_COOKIE,
    require_admin,
    require_admin_session,
    require_person_session,
)
from purser.mcp import _registry
from purser.models import ApiToken, OAuthGrant, User
from tests.conftest import today
from tests.people import add_person
from tests.plaid_fake import plaid_enabled  # noqa: F401 (fixture)
from tests.test_mcp import _mcp_call, live_server  # noqa: F401 (fixture)
from tests.test_oauth_grants import (
    _authorize_params,
    _bearer,
    _browser_sign_in,
    _pkce,
    _signed_in,
)
from tests.test_privacy_rest import _all_routes

ROOT = Path(__file__).resolve().parents[1]


def _native(browser: TestClient) -> dict[str, Any]:
    """The browser's user on a purser-linux grant: the token response."""
    return _signed_in(browser)


def _anonymous(admin_client: TestClient) -> TestClient:
    """A client with no cookie: the native app's own HTTP client."""
    return TestClient(admin_client.app)


def _refused(response: Any) -> None:
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["code"] == BROWSER_ONLY_CODE, detail
    assert "web app" in detail["message"] and "browser" in detail["message"]


def _calls(dependant: Any) -> set[Any]:
    out: set[Any] = set()
    for dep in dependant.dependencies:
        out |= {dep.call} | _calls(dep)
    return out


# The dependencies that carry the browser rule (decision 378).
BROWSER_ONLY_DEPENDENCIES = {
    require_admin,
    require_admin_session,
    require_person_session,
    oauth.require_browser_session,
}


def _browser_only_routes(client: TestClient) -> list[tuple[str, str]]:
    """(method, path) of every route behind a browser-only dependency."""
    found = []
    for route in _all_routes(client):
        if _calls(route.dependant) & BROWSER_ONLY_DEPENDENCIES:
            found.extend((method, route.path) for method in sorted(route.methods))
    return sorted(found)


def _user_id(email: str) -> uuid.UUID:
    with db.get_sessionmaker()() as session:
        return session.execute(select(User.id).where(User.email == email)).scalar_one()


def _session_rows(email: str) -> list[ApiToken]:
    """The live session tokens of ``email``: its browsers' and apps'."""
    with db.get_sessionmaker()() as session:
        return list(
            session.execute(
                select(ApiToken).where(
                    ApiToken.user_id == _user_id(email), ApiToken.kind == "session"
                )
            ).scalars()
        )


# --------------------------------------------------------------------------
# The refusals (the M2 finding of #1330's review)
# --------------------------------------------------------------------------


def test_a_native_grant_cannot_mint_an_api_token(admin_client: TestClient) -> None:
    native = _native(admin_client)["access_token"]
    app = _anonymous(admin_client)
    refused = app.post("/tokens", json={"name": "kept"}, headers=_bearer(native))
    _refused(refused)
    assert "Purser for Linux" in refused.json()["detail"]["message"]
    linked = admin_client.post("/tokens", json={"name": "agent"}).json()
    _refused(
        app.post(
            "/tokens",
            json={"name": "agent 2", "replaces_token_id": linked["id"]},
            headers=_bearer(native),
        )
    )
    # The browser and an admin API token still mint, as before.
    admin_api = admin_client.post(
        "/tokens", json={"name": "ops", "scopes": ["read", "write", "admin"]}
    )
    assert admin_api.status_code == 201, admin_api.text
    minted = app.post("/tokens", json={"name": "x"}, headers=_bearer(admin_api.json()["token"]))
    assert minted.status_code == 201, minted.text


def test_a_native_grant_cannot_create_an_admin_or_reset_a_password(
    admin_client: TestClient,
) -> None:
    native = _native(admin_client)["access_token"]
    app = _anonymous(admin_client)
    _refused(
        app.post(
            "/users",
            json={"email": "second@example.com"},
            headers=_bearer(native),
        )
    )
    member = admin_client.post(
        "/users",
        json={"email": "member@example.com", "role": "member"},
    ).json()
    _refused(app.post(f"/users/{member['id']}/password-reset", headers=_bearer(native)))
    _refused(app.put("/config", json={}, headers=_bearer(native)))


@pytest.mark.usefixtures("plaid_enabled")  # its routes answer 404 while switched off
def test_every_browser_only_route_refuses_a_native_grant(admin_client: TestClient) -> None:
    """Walks the application: a route added later behind a browser-only
    dependency is called here too, as a bearer token and as the session
    cookie, so it refuses or this fails."""
    native = _native(admin_client)["access_token"]
    app = _anonymous(admin_client)
    thief = _anonymous(admin_client)
    thief.cookies.set(SESSION_COOKIE, native)
    routes = _browser_only_routes(admin_client)
    assert {
        ("POST", "/auth/password"),
        ("POST", "/oauth/authorize/request"),
        ("POST", "/tokens"),
        ("POST", "/users"),
        ("POST", "/users/{user_id}/password-reset"),
        ("PUT", "/config"),
        ("GET", "/auth/encryption-key"),
        ("POST", "/webhooks"),
        ("POST", "/plaid/links"),
        ("GET", "/audit"),
    } <= set(routes)
    placeholder = str(uuid.uuid4())
    for method, path in routes:
        url = path
        while "{" in url:
            start = url.index("{")
            url = url[:start] + placeholder + url[url.index("}", start) + 1 :]
        # A bearer token: 403 (the consent routes refuse any bearer first).
        response = app.request(method, url, headers=_bearer(native))
        assert response.status_code == 403, (method, path, response.text)
        if not path.startswith("/oauth/authorize"):
            assert response.json()["detail"]["code"] == BROWSER_ONLY_CODE, (method, path)
        # The same token as the cookie: the grant decides.
        response = thief.request(method, url)
        assert response.status_code == 403, (method, path, response.text)
        assert response.json()["detail"]["code"] == BROWSER_ONLY_CODE, (method, path)


def test_a_native_token_presented_as_the_cookie_is_refused_too(admin_client: TestClient) -> None:
    """The rule follows the grant, not the transport: the access token in the
    session cookie neither administers nor consents to a new device."""
    native = _native(admin_client)["access_token"]
    thief = _anonymous(admin_client)
    thief.cookies.set(SESSION_COOKIE, native)
    _refused(thief.post("/tokens", json={"name": "kept"}))
    _, challenge = _pkce()
    thief.get("/oauth/authorize", params=_authorize_params(challenge))
    _refused(thief.post("/oauth/authorize/request", json={"allow": True}))
    with db.get_sessionmaker()() as session:
        pending = session.query(OAuthGrant).filter_by(activated_at=None).count()
    assert pending == 0


def test_the_browser_still_consents(admin_client: TestClient) -> None:
    _, challenge = _pkce()
    admin_client.get("/oauth/authorize", params=_authorize_params(challenge))
    answer = admin_client.post("/oauth/authorize/request", json={"allow": True})
    assert answer.status_code == 200, answer.text
    assert "code=" in answer.json()["redirect_to"]


def test_a_native_member_is_told_about_the_scope_first(admin_client: TestClient) -> None:
    member = {"email": "member@example.com", "password": "member-password-1"}
    add_person(**member)
    browser = _browser_sign_in(admin_client.app, **member)
    native = _native(browser)["access_token"]
    refused = _anonymous(admin_client).get("/users", headers=_bearer(native))
    assert refused.status_code == 403
    assert refused.json()["detail"] == "requires scope: admin"


def test_admin_settings_inside_a_write_route_are_the_browsers(admin_client: TestClient) -> None:
    """``PATCH /accounts/{id}`` takes write scope, but its feed settings are
    admin (§7.1): a native admin is refused those, not the rename."""
    account = admin_client.post(
        "/accounts", json={"name": "Brokerage", "type": "brokerage", "path": "assets.brokerage"}
    ).json()
    native = _native(admin_client)["access_token"]
    app = _anonymous(admin_client)
    url = f"/accounts/{account['id']}"
    _refused(app.patch(url, json={"holdings_source": "manual"}, headers=_bearer(native)))
    renamed = app.patch(url, json={"name": "Brokerage 2"}, headers=_bearer(native))
    assert renamed.status_code == 200, renamed.text
    assert admin_client.patch(url, json={"holdings_source": "manual"}).status_code == 200


def test_history_offers_the_audit_log_only_where_it_opens(admin_client: TestClient) -> None:
    admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    admin_client.post(
        "/categories",
        json={"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
    )
    tx = admin_client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.dining",
            "amount": "-12.50",
            "date": today().isoformat(),
        },
    ).json()
    native = _native(admin_client)["access_token"]
    url = f"/transactions/{tx['id']}/history"
    assert admin_client.get(url).json()["can_open_audit_log"] is True
    theirs = _anonymous(admin_client).get(url, headers=_bearer(native))
    assert theirs.status_code == 200, theirs.text
    assert theirs.json()["can_open_audit_log"] is False


def test_a_native_grant_cannot_change_the_password(admin_client: TestClient) -> None:
    """The answer to a password change is the web app's session cookie: from
    an app it would turn that device into a browser sign-in that could then
    administer, and end every other device on the way."""
    from tests.conftest import ADMIN_CREDENTIALS

    native = _native(admin_client)["access_token"]
    app = _anonymous(admin_client)
    body = {
        "current_password": ADMIN_CREDENTIALS["password"],
        "new_password": "a-different-long-password",
    }
    refused = app.post("/auth/password", json=body, headers=_bearer(native))
    _refused(refused)
    assert SESSION_COOKIE not in refused.cookies
    # Nothing ended: the browser and the app both still work.
    assert admin_client.get("/auth/me").status_code == 200
    assert app.get("/auth/me", headers=_bearer(native)).status_code == 200
    thief = _anonymous(admin_client)
    thief.cookies.set(SESSION_COOKIE, native)
    _refused(thief.post("/auth/password", json=body))
    # The browser changes it, as before.
    changed = admin_client.post("/auth/password", json=body)
    assert changed.status_code == 200, changed.text


def _member_with_devices(admin_client: TestClient) -> tuple[TestClient, str]:
    """A member signed in from a browser and from an app: (browser, app token)."""
    member = {"email": "member@example.com", "password": "member-password-1"}
    add_person(**member)
    browser = _browser_sign_in(admin_client.app, **member)
    return browser, _native(browser)["access_token"]


def test_a_native_admin_manages_only_its_own_users_devices_and_tokens(
    admin_client: TestClient,
) -> None:
    """Another user's devices and sessions are an administrator's, from the
    browser: a stolen app token must not keep signing the owner's new
    browsers out. Its own user's stay its to manage."""
    _, member_app = _member_with_devices(admin_client)
    native = _native(admin_client)["access_token"]
    app = _anonymous(admin_client)
    theirs = app.get("/oauth/grants", headers=_bearer(native)).json()
    assert {d["user_email"] for d in theirs} == {"admin@example.com"}
    everyone = admin_client.get("/oauth/grants").json()
    member_grants = [d for d in everyone if d["user_email"] == "member@example.com"]
    assert len(member_grants) == 2
    for grant in member_grants:
        url = f"/oauth/grants/{grant['id']}"
        assert app.patch(url, json={"device_name": "x"}, headers=_bearer(native)).status_code == 404
        assert app.delete(url, headers=_bearer(native)).status_code == 404
    for row in _session_rows("member@example.com"):
        assert app.delete(f"/tokens/{row.id}", headers=_bearer(native)).status_code == 404
    assert app.get("/auth/me", headers=_bearer(member_app)).status_code == 200
    # Its own user's: rename and revoke still work.
    web = next(d for d in theirs if d["client_id"] == grants.WEB)
    renamed = app.patch(
        f"/oauth/grants/{web['id']}", json={"device_name": "Desk"}, headers=_bearer(native)
    )
    assert renamed.status_code == 200, renamed.text


def test_the_browser_and_an_admin_api_token_still_manage_everyone(
    admin_client: TestClient,
) -> None:
    browser, member_app = _member_with_devices(admin_client)
    admin_api = admin_client.post(
        "/tokens", json={"name": "ops", "scopes": ["read", "write", "admin"]}
    ).json()["token"]
    app = _anonymous(admin_client)
    member_grants = {
        d["client_id"]: d
        for d in admin_client.get("/oauth/grants").json()
        if d["user_email"] == "member@example.com"
    }
    assert len(app.get("/oauth/grants", headers=_bearer(admin_api)).json()) == 3
    revoked = admin_client.delete(f"/oauth/grants/{member_grants[grants.LINUX]['id']}")
    assert revoked.status_code == 200, revoked.text
    assert app.get("/auth/me", headers=_bearer(member_app)).status_code == 401
    web = app.delete(f"/oauth/grants/{member_grants[grants.WEB]['id']}", headers=_bearer(admin_api))
    assert web.status_code == 200, web.text
    assert browser.get("/auth/me").status_code == 401


def test_the_agent_panel_shows_an_app_no_access_or_config_rows(
    admin_client: TestClient,
) -> None:
    """The change feed of an agent request leaves out what only the audit
    log shows (users, tokens, settings) unless the reader may open it."""
    from tests.test_agent_requests import QUEUE, claim, create_request, token

    agent, token_id = token(admin_client, "read", "write")
    request_id = create_request(admin_client, mode="change")["id"]
    claim(admin_client, request_id, agent)
    with db.get_sessionmaker()() as session:
        audit.record(
            session,
            actor_token_id=token_id,
            action="user.create",
            entity_type="user",
            entity_id=uuid.uuid4(),
            after={"role": "member"},
        )
        session.commit()
    path = f"{QUEUE}/{request_id}/changes"
    native = _native(admin_client)["access_token"]
    in_browser = admin_client.get(path)
    assert in_browser.status_code == 200, in_browser.text
    assert "user.create" in in_browser.text
    from_app = _anonymous(admin_client).get(path, headers=_bearer(native))
    assert from_app.status_code == 200, from_app.text
    assert "user.create" not in from_app.text


# --------------------------------------------------------------------------
# What stays: reads, the person's writes, and revocation everywhere
# --------------------------------------------------------------------------


def test_a_native_grant_still_reads_writes_and_lists_its_devices(
    admin_client: TestClient,
) -> None:
    native = _native(admin_client)["access_token"]
    app = _anonymous(admin_client)
    created = app.post(
        "/accounts",
        json={"name": "Checking", "type": "checking", "path": "assets.checking"},
        headers=_bearer(native),
    )
    assert created.status_code == 201, created.text
    assert app.get("/accounts", headers=_bearer(native)).status_code == 200
    assert app.get("/auth/me", headers=_bearer(native)).status_code == 200
    devices = app.get("/oauth/grants", headers=_bearer(native))
    assert devices.status_code == 200
    assert {d["client_id"] for d in devices.json()} == {grants.WEB, grants.LINUX}


def test_revocation_stays_allowed_from_a_native_grant(admin_client: TestClient) -> None:
    app = _anonymous(admin_client)
    first = _native(admin_client)["access_token"]
    second = _native(admin_client)["access_token"]
    agent = admin_client.post("/tokens", json={"name": "agent"}).json()
    # Another device, from Signed-in devices on this one.
    devices = app.get("/oauth/grants", headers=_bearer(first)).json()
    other = next(d for d in devices if d["client_id"] == grants.LINUX and not d["is_current"])
    assert app.delete(f"/oauth/grants/{other['id']}", headers=_bearer(first)).status_code == 200
    assert app.get("/auth/me", headers=_bearer(second)).status_code == 401
    # An agent's API token.
    revoked = app.delete(f"/tokens/{agent['id']}", headers=_bearer(first))
    assert revoked.status_code == 200, revoked.text
    # Itself: the device signs out.
    me = app.get("/tokens", headers=_bearer(first)).json()
    current = next(t for t in me if t["is_current"])
    assert app.delete(f"/tokens/{current['id']}", headers=_bearer(first)).status_code == 200
    assert app.get("/auth/me", headers=_bearer(first)).status_code == 401


# --------------------------------------------------------------------------
# The rule itself, and where it is asked
# --------------------------------------------------------------------------


def test_which_credentials_may_administer(admin_client: TestClient) -> None:
    _native(admin_client)
    admin_client.post("/tokens", json={"name": "agent"})
    with db.get_sessionmaker()() as session:
        tokens = session.query(ApiToken).all()
        by_kind: dict[str, list[bool]] = {}
        for token in tokens:
            client = None
            if token.grant_id is not None:
                client = session.get_one(OAuthGrant, token.grant_id).client_id
            by_kind.setdefault(f"{token.kind}:{client}", []).append(
                grants.from_browser(session, token)
            )
        assert by_kind == {
            f"session:{grants.WEB}": [True],
            f"session:{grants.LINUX}": [False],
            "api:None": [True],
        }
        orphan = ApiToken(kind="session", scopes=["read", "write", "admin"], grant_id=None)
        assert grants.from_browser(session, orphan) is False
        assert grants.acts_as_admin(session, orphan) is False
        # A kind added later fails closed until someone decides it.
        later = ApiToken(kind="service", scopes=["read", "write", "admin"], grant_id=None)
        assert grants.from_browser(session, later) is False


ADMIN_NAMES = ("is_admin", "SCOPE_ADMIN")


def _admin_scope_references() -> collections.Counter[tuple[str, str, str]]:
    """How often each of ``ADMIN_NAMES`` is named (called, passed as a
    value, imported or compared) per site: (module, outermost function, or
    ``Class.method``, or ``<module>`` for top-level code, name)."""
    found: collections.Counter[tuple[str, str, str]] = collections.Counter()
    for path in sorted((ROOT / "purser").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()

        def walk(node: ast.AST, site: str, rel: str = rel) -> None:
            name = None
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = (node.asname or node.name).rsplit(".", 1)[-1]
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if site == "<module>":
                    site = node.name
                elif site.startswith("class "):
                    site = f"{site.removeprefix('class ')}.{node.name}"
                if node.name in ADMIN_NAMES:
                    found[(rel, site, node.name)] += 1
            elif isinstance(node, ast.ClassDef) and site == "<module>":
                site = f"class {node.name}"
            if name in ADMIN_NAMES:
                found[(rel, site.removeprefix("class "), name)] += 1
            for child in ast.iter_child_nodes(node):
                walk(child, site)

        walk(ast.parse(path.read_text()), "<module>")
    return found


# Every reference to the admin scope, counted, and why each is right under the
# browser rule (decision 378). A new reference, or one more at a listed site,
# fails until it asks ``grants.acts_as_admin`` / ``_acts_as_admin`` or the
# admin dependencies, or is reviewed in here.
REVIEWED_ADMIN_REFERENCES: dict[tuple[str, str, str], tuple[int, str]] = {
    # The scope itself and the role's scopes.
    ("purser/admin/security.py", "<module>", "SCOPE_ADMIN"): (2, "defined; in ALL_SCOPES"),
    ("purser/admin/security.py", "can_read", "SCOPE_ADMIN"): (1, "admin implies read"),
    ("purser/admin/security.py", "can_write", "SCOPE_ADMIN"): (1, "admin implies write"),
    ("purser/admin/security.py", "is_admin", "is_admin"): (1, "the definition"),
    ("purser/admin/security.py", "is_admin", "SCOPE_ADMIN"): (1, "the definition"),
    ("purser/admin/security.py", "withholds_external_ids", "SCOPE_ADMIN"): (
        1,
        "read redaction, unchanged by #1443",
    ),
    ("purser/admin/grants.py", "session_scopes", "SCOPE_ADMIN"): (1, "an admin's sign-in"),
    ("purser/admin/service.py", "<module>", "SCOPE_ADMIN"): (1, "ADMIN_SESSION_SCOPES"),
    # The rule.
    ("purser/admin/auth.py", "require_admin", "is_admin"): (1, "scope, then the grant"),
    ("purser/admin/auth.py", "require_admin_session", "is_admin"): (1, "scope, then the grant"),
    ("purser/admin/grants.py", "acts_as_admin", "is_admin"): (1, "the rule"),
    ("purser/mcp/_registry.py", "_acts_as_admin", "is_admin"): (1, "the rule, MCP"),
    ("purser/mcp/_registry.py", "<module>", "is_admin"): (
        1,
        "SCOPE_CHECKS['admin']; _enforce_scope adds may_administer",
    ),
    # Scope and device told apart, to refuse with the right message.
    ("purser/mcp/tools_write.py", "update_account", "is_admin"): (1, "feed_cost_basis"),
    ("purser/mcp/tools_write.py", "map_feed_accounts", "is_admin"): (1, "replace_feed"),
    ("purser/api/feed.py", "map_accounts", "is_admin"): (1, "replace_feed"),
    ("purser/api/quicken_investment_models.py", "needs_admin", "is_admin"): (
        1,
        "holdings source: scope or browser message",
    ),
    # Reads, unchanged by #1443.
    ("purser/api/webhooks.py", "replay_events", "is_admin"): (1, "undeclared payload keys"),
    # Revocation: an own user's tokens, as any session.
    ("purser/admin/service.py", "manages_user_tokens", "is_admin"): (
        1,
        "lists its own user's tokens",
    ),
}


def test_every_admin_scope_reference_is_a_reviewed_site() -> None:
    """``is_admin`` and ``SCOPE_ADMIN`` anywhere in the package, counted per
    site: a call, a reference passed as a value (``SCOPE_CHECKS``), an
    import or a membership test (``SCOPE_ADMIN in token.scopes``). An admin
    act done inline would otherwise skip the browser rule."""
    found = dict(_admin_scope_references())
    expected = {site: count for site, (count, _) in REVIEWED_ADMIN_REFERENCES.items()}
    assert found == expected, {
        "new or more": {k: v for k, v in found.items() if expected.get(k) != v},
        "gone or fewer": {k: v for k, v in expected.items() if found.get(k) != v},
    }


def test_the_consent_route_carries_the_rule(admin_client: TestClient) -> None:
    routes = {(method, r.path): r for r in _all_routes(admin_client) for method in r.methods}
    for key in [("GET", "/oauth/authorize/request"), ("POST", "/oauth/authorize/request")]:
        assert oauth.require_browser_session in _calls(routes[key].dependant), key


# --------------------------------------------------------------------------
# MCP
# --------------------------------------------------------------------------


def test_an_admin_tool_refuses_a_device_other_than_the_browser() -> None:
    principal = _registry.Principal(
        token_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="session:purser-linux:admin@example.com",
        scopes=("read", "write", "admin"),
        may_administer=False,
    )
    reset = _registry.current_principal.set(principal)
    try:
        with pytest.raises(_registry.McpAuthError, match=BROWSER_ONLY_CODE):
            _registry._enforce_scope("admin")
        assert _registry._enforce_scope("write") is principal
        assert _registry._acts_as_admin(principal) is False
    finally:
        _registry.current_principal.reset(reset)


def test_mcp_feed_settings_refuse_a_native_admin(
    admin_client: TestClient,
    live_server: Any,  # noqa: F811
) -> None:
    admin_client.post(
        "/accounts", json={"name": "Brokerage", "type": "brokerage", "path": "assets.brokerage"}
    )
    native = _native(admin_client)["access_token"]
    admin_api = admin_client.post(
        "/tokens", json={"name": "ops", "scopes": ["read", "write", "admin"]}
    ).json()["token"]
    args = {"account": "assets.brokerage", "feed_cost_basis": "total"}
    [refused] = _mcp_call(live_server.url, native, [("update_account", args)])
    assert BROWSER_ONLY_CODE in refused["error"], refused
    [allowed] = _mcp_call(live_server.url, admin_api, [("update_account", args)])
    assert "error" not in allowed, allowed


def test_the_mcp_principal_records_the_device(admin_client: TestClient) -> None:
    from purser.mcp.mount import _authenticate

    native = _native(admin_client)["access_token"]
    admin_api = admin_client.post(
        "/tokens", json={"name": "ops", "scopes": ["read", "write", "admin"]}
    ).json()["token"]
    assert _authenticate(native).may_administer is False  # type: ignore[union-attr]
    approved = _approved(admin_client)["access_token"]
    assert _authenticate(approved).may_administer is True  # type: ignore[union-attr]
    assert _authenticate(admin_api).may_administer is True  # type: ignore[union-attr]


def _approved(browser: TestClient, client_id: str = grants.LINUX) -> dict[str, Any]:
    from tests.test_oauth_grants import _exchange, _query

    verifier, challenge = _pkce()
    params = _authorize_params(challenge, client_id=client_id)
    browser.get("/oauth/authorize", params=params, follow_redirects=False)
    request_id = browser.get("/oauth/authorize/request").json()["request_id"]
    assert request_id
    stale = browser.post(
        "/oauth/authorize/request", json={"allow": True, "approve_role_for": str(uuid.uuid4())}
    )
    assert stale.status_code == 409
    answer = browser.post(
        "/oauth/authorize/request", json={"allow": True, "approve_role_for": request_id}
    )
    code = _query(answer.json()["redirect_to"])["code"]
    return _exchange(browser, code, verifier, client_id=client_id).json()


@pytest.mark.parametrize("client_id", [grants.LINUX, grants.MAC])
def test_approved_admin_role_survives_rotation_but_cannot_consent_from_device(
    admin_client: TestClient, client_id: str
) -> None:
    from tests.test_oauth_grants import _refresh

    app = _anonymous(admin_client)
    tokens = _approved(admin_client, client_id)
    headers = _bearer(tokens["access_token"])
    assert app.get("/users", headers=headers).status_code == 200
    assert app.post("/tokens", json={"name": "agent"}, headers=headers).status_code == 201
    app.cookies.set(SESSION_COOKIE, tokens["access_token"])
    assert app.get("/oauth/authorize/request").status_code == 403
    app.cookies.clear()
    rotated = _refresh(app, tokens["refresh_token"], client_id).json()
    assert app.get("/users", headers=_bearer(rotated["access_token"])).status_code == 200


def test_approved_member_stays_member(admin_client: TestClient) -> None:
    member, _ = _member_with_devices(admin_client)
    headers = _bearer(_approved(member)["access_token"])
    app = _anonymous(member)
    assert app.get("/auth/me", headers=headers).status_code == 200
    assert app.get("/users", headers=headers).status_code == 403
    assert app.post("/tokens", json={"name": "agent"}, headers=headers).status_code == 403


def test_approved_password_change_ends_sessions_without_cookie(admin_client: TestClient) -> None:
    from tests.conftest import ADMIN_CREDENTIALS
    from tests.test_oauth_grants import _refresh

    app = _anonymous(admin_client)
    tokens = _approved(admin_client)
    headers = _bearer(tokens["access_token"])
    changed = app.post(
        "/auth/password",
        json={
            "current_password": ADMIN_CREDENTIALS["password"],
            "new_password": "another-long-password",
        },
        headers=headers,
    )
    assert changed.status_code == 200, changed.text
    assert SESSION_COOKIE not in changed.cookies
    assert app.get("/auth/me", headers=headers).status_code == 401
    assert admin_client.get("/auth/me").status_code == 401
    assert _refresh(app, tokens["refresh_token"]).status_code == 400


def test_role_approval_is_bound_to_the_displayed_sign_in(admin_client: TestClient) -> None:
    member, _ = _member_with_devices(admin_client)
    _, challenge = _pkce()
    member.get("/oauth/authorize", params=_authorize_params(challenge), follow_redirects=False)
    approval = member.get("/oauth/authorize/request").json()["request_id"]
    pending = member.cookies[oauth.request_cookie_name()]
    member.cookies.clear()
    member.cookies.update(admin_client.cookies)
    # Simulate another tab signing in as the administrator after the member saw consent.
    member.cookies.set(oauth.request_cookie_name(), pending)
    other = member.get("/oauth/authorize/request").json()["request_id"]
    assert approval != other
    answer = member.post(
        "/oauth/authorize/request", json={"allow": True, "approve_role_for": approval}
    )
    assert answer.status_code == 409
