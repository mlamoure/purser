"""The MCP Host/Origin guard (DNS-rebinding protection, purser/mcp/mount.py).

The allowlist admits the instance's public host — PURSER_PUBLIC_URL, which is
what a reverse proxy forwards — the exact names in PURSER_ALLOWED_HOSTS (#633)
and the local dev hosts. FastMCP answers 421 for any other Host and 403 for an
Origin outside the list.

Two facts shape the integration tests:
- FastMCP also admits the server's own host, and TestClient's default Host
  is that host (``testserver``), so every request here names its Host.
- Bearer authentication runs before the guard, so a request without a valid
  token is a 401 whatever its Host.
"""

import asyncio
import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session
from starlette.applications import Starlette
from starlette.routing import Match, Mount, Route

import purser.config
from purser import audit
from purser.api.middleware import AuditMiddleware
from purser.mcp.mount import BareMount, _host_origin_allowlist
from purser.models import AuditLog
from tests.conftest import today

PUBLIC_URL = "https://purser.example.com"
PUBLIC_HOST = "purser.example.com"
FOREIGN_HOST = "rebind.example.net"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "allowlist-test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


# A home server (decision 117): its address is the public URL, and its other
# names are listed (#633). RFC 5737 documentation addresses only.
HOME_URL = "http://192.0.2.10:8000"
HOME_NAMES = "homeserver,homeserver.local"


@contextmanager
def _env(**variables: str) -> Iterator[None]:
    """PURSER_* variables set and the cached Settings dropped on both sides,
    so neither these values nor stale ones leak into neighbouring tests."""
    names = {f"PURSER_{key.upper()}": value for key, value in variables.items()}
    previous = {name: os.environ.get(name) for name in names}
    os.environ.update(names)
    purser.config.get_settings.cache_clear()
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        purser.config.get_settings.cache_clear()


def test_allowlist_admits_the_public_host_and_local_dev_hosts() -> None:
    with _env(public_url=PUBLIC_URL):
        hosts, origins = _host_origin_allowlist()
    assert {PUBLIC_HOST, f"{PUBLIC_HOST}:*", "localhost", "localhost:*"} <= set(hosts)
    assert PUBLIC_URL in origins
    assert "*" not in hosts
    assert "*" not in origins


def test_allowlist_adds_the_allowed_names_exactly() -> None:
    """Each allowed name on any port, or on the one port written with it; its
    origins on the public URL's port. No entry is a pattern (#633)."""
    with _env(public_url=HOME_URL, allowed_hosts=f"{HOME_NAMES},192.0.2.11:8010"):
        hosts, origins = _host_origin_allowlist()
    assert {"homeserver", "homeserver:*", "homeserver.local", "homeserver.local:*"} <= set(hosts)
    assert "192.0.2.11:8010" in hosts
    assert "192.0.2.11" not in hosts and "192.0.2.11:*" not in hosts
    assert {"http://homeserver:8000", "http://homeserver.local:8000"} <= set(origins)
    assert "http://192.0.2.11:8010" in origins
    assert not [h for h in hosts if any(c in h.removesuffix(":*") for c in "*?[")]


@pytest.fixture
def read_token(admin_client: TestClient) -> str:
    """Minted on the default app: an https public URL makes the session cookie
    Secure, which TestClient's plain-http requests would never send back."""
    resp = admin_client.post("/tokens", json={"name": "allowlist-reader", "scopes": ["read"]})
    assert resp.status_code == 201, resp.text
    return resp.json()["token"]


@pytest.fixture
def mcp_client(read_token: str) -> Iterator[TestClient]:
    """An app built while PURSER_PUBLIC_URL is set: the MCP wrapper reads the
    allowlist once, at create_app()."""
    from purser.api.app import create_app

    with _env(public_url=PUBLIC_URL), TestClient(create_app()) as c:
        yield c


@pytest.fixture
def home_client(read_token: str) -> Iterator[TestClient]:
    """A home server reached by its address and its listed names (#633)."""
    from purser.api.app import create_app

    with _env(public_url=HOME_URL, allowed_hosts=HOME_NAMES), TestClient(create_app()) as c:
        yield c


def _initialize(
    client: TestClient,
    *,
    host: str,
    token: str | None,
    origin: str | None = None,
    path: str = "/mcp/",
):
    headers = {**MCP_HEADERS, "Host": host}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if origin is not None:
        headers["Origin"] = origin
    return client.post(path, json=INITIALIZE, headers=headers, follow_redirects=False)


def _call(
    client: TestClient, token: str, path: str, tool: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    """One tool call at ``path``; its JSON-RPC result."""
    resp = client.post(
        path,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        },
        headers={**MCP_HEADERS, "Host": PUBLIC_HOST, "Authorization": f"Bearer {token}"},
        follow_redirects=False,
    )
    assert resp.status_code == 200, resp.text
    data = next(x for x in resp.text.splitlines() if x.startswith("data: "))
    return dict(json.loads(data[6:])["result"])


class TestHostOriginGuard:
    def test_public_host_needs_the_public_url(
        self, admin_client: TestClient, read_token: str
    ) -> None:
        # Control: the default app (PURSER_PUBLIC_URL unset) refuses the same
        # request, so the 200 below is the allowlist's doing.
        resp = _initialize(admin_client, host=PUBLIC_HOST, token=read_token)
        assert resp.status_code == 421

    def test_foreign_host_is_misdirected(self, mcp_client: TestClient, read_token: str) -> None:
        resp = _initialize(mcp_client, host=FOREIGN_HOST, token=read_token)
        assert resp.status_code == 421

    def test_misdirected_answer_names_the_address_and_the_setting(
        self, mcp_client: TestClient, read_token: str
    ) -> None:
        """An agent that connects by the wrong name is told which one works
        and which setting changes it (#581), instead of a bare status."""
        resp = _initialize(mcp_client, host="192.0.2.10:8000", token=read_token)
        assert resp.status_code == 421
        detail = resp.json()["detail"]
        assert f"{PUBLIC_URL}/mcp" in detail
        assert "'192.0.2.10:8000'" in detail
        assert "PURSER_PUBLIC_URL" in detail

    def test_misdirected_answer_is_not_given_without_a_token(self, mcp_client: TestClient) -> None:
        resp = _initialize(mcp_client, host=FOREIGN_HOST, token=None)
        assert resp.status_code == 401
        assert PUBLIC_URL not in resp.text

    def test_public_host_is_served(self, mcp_client: TestClient, read_token: str) -> None:
        resp = _initialize(mcp_client, host=PUBLIC_HOST, token=read_token)
        assert resp.status_code == 200, resp.text
        assert '"serverInfo"' in resp.text

    def test_public_host_with_public_origin_is_served(
        self, mcp_client: TestClient, read_token: str
    ) -> None:
        resp = _initialize(mcp_client, host=PUBLIC_HOST, token=read_token, origin=PUBLIC_URL)
        assert resp.status_code == 200, resp.text

    def test_public_host_with_foreign_origin_is_forbidden(
        self, mcp_client: TestClient, read_token: str
    ) -> None:
        resp = _initialize(
            mcp_client, host=PUBLIC_HOST, token=read_token, origin=f"https://{FOREIGN_HOST}"
        )
        assert resp.status_code == 403

    def test_missing_bearer_is_unauthorized_before_the_host_check(
        self, mcp_client: TestClient
    ) -> None:
        resp = _initialize(mcp_client, host=FOREIGN_HOST, token=None)
        assert resp.status_code == 401
        assert resp.json() == {"error": "invalid or missing bearer token"}


class TestAllowedHosts:
    """#633: the machine's other names reach the MCP endpoint; any other name
    still gets 421, so DNS rebinding stays blocked."""

    @pytest.mark.parametrize(
        "host", ["homeserver:8000", "homeserver.local:8000", "HomeServer.Local:8000"]
    )
    def test_an_allowed_name_is_served(
        self, home_client: TestClient, read_token: str, host: str
    ) -> None:
        resp = _initialize(home_client, host=host, token=read_token)
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize("host", ["192.0.2.10:8000", "localhost:8000", "127.0.0.1:8000"])
    def test_the_public_url_and_localhost_keep_working(
        self, home_client: TestClient, read_token: str, host: str
    ) -> None:
        resp = _initialize(home_client, host=host, token=read_token)
        assert resp.status_code == 200, resp.text

    def test_an_allowed_name_as_origin_is_served(
        self, home_client: TestClient, read_token: str
    ) -> None:
        resp = _initialize(
            home_client,
            host="192.0.2.10:8000",
            token=read_token,
            origin="http://homeserver.local:8000",
        )
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize(
        "host", ["otherbox:8000", "homeserver.example.net:8000", "evil-homeserver.local:8000"]
    )
    def test_an_unlisted_name_is_still_misdirected(
        self, home_client: TestClient, read_token: str, host: str
    ) -> None:
        resp = _initialize(home_client, host=host, token=read_token)
        assert resp.status_code == 421

    def test_the_421_says_how_to_allow_another_name(
        self, home_client: TestClient, read_token: str
    ) -> None:
        resp = _initialize(home_client, host="otherbox:8000", token=read_token)
        assert resp.status_code == 421
        detail = resp.json()["detail"]
        assert f"{HOME_URL}/mcp" in detail
        assert "homeserver, homeserver.local" in detail
        assert "add it to PURSER_ALLOWED_HOSTS" in detail
        assert "'otherbox'" in detail


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
class TestWithAndWithoutTheTrailingSlash:
    """#1715: people are given the address ``/mcp``. It answers by itself, as
    ``/mcp/`` does: a client that does not follow a redirect on a POST, or
    drops its Authorization header when it does, connects all the same."""

    def test_initialize_is_answered_as_a_stream(
        self, mcp_client: TestClient, read_token: str, path: str
    ) -> None:
        resp = _initialize(mcp_client, host=PUBLIC_HOST, token=read_token, path=path)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert '"serverInfo"' in resp.text

    def test_a_foreign_host_is_misdirected_with_the_explanation(
        self, mcp_client: TestClient, read_token: str, path: str
    ) -> None:
        resp = _initialize(mcp_client, host=FOREIGN_HOST, token=read_token, path=path)
        assert resp.status_code == 421
        assert f"Connect to {PUBLIC_URL}/mcp." in resp.json()["detail"]

    def test_a_foreign_origin_is_forbidden(
        self, mcp_client: TestClient, read_token: str, path: str
    ) -> None:
        resp = _initialize(
            mcp_client,
            host=PUBLIC_HOST,
            token=read_token,
            origin=f"https://{FOREIGN_HOST}",
            path=path,
        )
        assert resp.status_code == 403

    @pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    def test_every_method_needs_a_token(
        self, mcp_client: TestClient, path: str, method: str
    ) -> None:
        resp = mcp_client.request(
            method, path, headers={"Host": PUBLIC_HOST}, follow_redirects=False
        )
        assert resp.status_code == 401
        if method != "HEAD":
            assert resp.json() == {"error": "invalid or missing bearer token"}

    @pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "PATCH", "DELETE", "OPTIONS"])
    def test_the_other_methods_reach_the_transport(
        self, mcp_client: TestClient, read_token: str, path: str, method: str
    ) -> None:
        """Without sessions there is no stream to open with GET and nothing to
        end with DELETE; the transport refuses both, on both forms."""
        resp = mcp_client.request(
            method,
            path,
            headers={
                **MCP_HEADERS,
                "Host": PUBLIC_HOST,
                "Authorization": f"Bearer {read_token}",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 405, resp.text

    @pytest.mark.parametrize(
        "header",
        [
            "",
            "Bearer",
            "Bearer ",
            "Bearer not-a-token",
            "Basic {token}",
            "{token}",
            "Token {token}",
        ],
    )
    def test_a_malformed_authorization_is_refused(
        self, mcp_client: TestClient, read_token: str, path: str, header: str
    ) -> None:
        resp = mcp_client.post(
            path,
            json=INITIALIZE,
            headers={
                **MCP_HEADERS,
                "Host": PUBLIC_HOST,
                "Authorization": header.format(token=read_token),
            },
            follow_redirects=False,
        )
        assert resp.status_code == 401
        assert resp.json() == {"error": "invalid or missing bearer token"}

    def test_a_revoked_token_is_refused(
        self, admin_client: TestClient, mcp_client: TestClient, path: str
    ) -> None:
        minted = admin_client.post("/tokens", json={"name": "ended", "scopes": ["read"]}).json()
        token = minted["token"]
        assert _initialize(mcp_client, host=PUBLIC_HOST, token=token, path=path).status_code == 200
        assert admin_client.delete(f"/tokens/{minted['id']}").status_code < 300
        assert _initialize(mcp_client, host=PUBLIC_HOST, token=token, path=path).status_code == 401

    def test_an_expired_token_is_refused(
        self, mcp_client: TestClient, read_token: str, migrated_engine: Engine, path: str
    ) -> None:
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE api_tokens SET expires_at = '2020-01-01T00:00:00Z'"
                    " WHERE name = 'allowlist-reader'"
                )
            )
        resp = _initialize(mcp_client, host=PUBLIC_HOST, token=read_token, path=path)
        assert resp.status_code == 401

    def test_an_oversized_body_is_refused_before_the_token_is_read(
        self, mcp_client: TestClient, path: str
    ) -> None:
        limit = purser.config.get_settings().max_request_bytes
        resp = mcp_client.post(
            path, content=b"x" * (limit + 1), headers={"Host": PUBLIC_HOST}, follow_redirects=False
        )
        assert resp.status_code == 413

    def test_a_call_is_scoped_and_logged(
        self, mcp_client: TestClient, read_token: str, migrated_engine: Engine, path: str
    ) -> None:
        """A read token reads and is refused a write tool, and each call
        leaves the one audit row a tool call leaves, not a REST one."""
        assert not _call(mcp_client, read_token, path, "list_accounts").get("isError")
        refused = _call(mcp_client, read_token, path, "trigger_sync")
        assert refused["isError"]
        assert "write" in json.dumps(refused["content"])
        with migrated_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT a.action, a.channel, a.kind, a.outcome FROM audit_log a"
                    " JOIN api_tokens t ON t.id = a.actor_token_id"
                    " WHERE t.name = 'allowlist-reader' ORDER BY a.seq"
                )
            ).all()
        assert [tuple(r) for r in rows] == [
            ("mcp.list_accounts", "mcp", "read", "empty"),
            ("mcp.trigger_sync", "mcp", "write", "denied"),
        ]

    def test_a_payee_reference_reaches_the_tool_as_sent(
        self,
        admin_client: TestClient,
        mcp_client: TestClient,
        read_token: str,
        db_session: Session,
        path: str,
    ) -> None:
        """#1796: the tool call itself resolves references, so the REST step
        that does it (DisclosureMiddleware) leaves the body alone. If it did
        not, the call and its audit row would hold the payee's name."""
        for kind, body in (
            ("accounts", {"path": "assets.cash", "name": "Cash", "type": "cash"}),
            (
                "categories",
                {"path": "expenses.food", "name": "Food", "type": "category_expense"},
            ),
        ):
            assert admin_client.post(f"/{kind}", json=body).is_success
        made = admin_client.post(
            "/transactions",
            json={
                "account": "assets.cash",
                "category": "expenses.food",
                "amount": "-3.00",
                "date": today().isoformat(),
                "payee": "Zephyrine Bakery",
            },
        )
        assert made.is_success, made.text

        def search(**arguments: Any) -> list[dict[str, Any]]:
            result = _call(mcp_client, read_token, path, "search_transactions", arguments)
            assert not result.get("isError"), result
            return list(result["structuredContent"]["items"])

        (row,) = search(withhold=["payee"])
        ref = row["payee"]
        assert ref.startswith("py_")
        assert [r["id"] for r in search(payee=ref)] == [row["id"]]
        logged = db_session.scalars(
            select(AuditLog)
            .where(AuditLog.action == "mcp.search_transactions")
            .order_by(AuditLog.seq.desc())
        ).first()
        assert logged is not None and logged.detail is not None
        assert logged.detail["args"]["payee"] == ref

    def test_the_rest_audit_passes_it_by(self, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
        """#1796: AuditMiddleware writes one row per REST call whose route
        names an actor, and leaves MCP to the tool calls' own rows. The MCP
        routes name none, so the test above passes without this skip; here
        the app names one."""
        rows: list[str] = []
        monkeypatch.setattr(audit, "record_call", lambda **row: rows.append(row["action"]))
        monkeypatch.setattr(audit, "record_receipt", lambda *_: None)

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            scope["state"]["audit_actor"] = uuid.uuid4()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        async def send(message: Any) -> None:
            pass

        for at in (path, "/accounts"):
            scope = {"type": "http", "method": "POST", "path": at, "state": {}}
            asyncio.run(AuditMiddleware(inner)(scope, None, send))  # type: ignore[arg-type]
        assert rows == ["POST /accounts"]


class TestTheRouteWithoutTheSlash:
    @pytest.mark.parametrize("root", ["", "/base"])
    def test_the_app_gets_the_scope_the_mount_gives(self, root: str) -> None:
        seen: list[dict[str, Any]] = []

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            seen.append(
                {k: scope.get(k) for k in ("type", "method", "path", "root_path", "headers")}
            )

        app = Starlette(routes=[Route("/mcp", BareMount(inner)), Mount("/mcp", inner)])
        for path in ("/mcp", "/mcp/"):
            scope = {
                "type": "http",
                "method": "POST",
                "path": root + path,
                "root_path": root,
                "headers": [(b"host", b"localhost")],
            }
            asyncio.run(app(scope, None, None))  # type: ignore[arg-type]
        assert seen[0] == seen[1]
        assert seen[0]["root_path"] == f"{root}/mcp"

    @pytest.mark.parametrize(
        "path",
        [
            "/mcpfoo",
            "/mcp.json",
            "/mcp/",
            "/mcp/../x",
            "/mcp/x",
            "//mcp",
            "/MCP",
            "/mcp\n",
            "/x/mcp",
        ],
    )
    def test_it_matches_no_other_path(self, mcp_client: TestClient, path: str) -> None:
        app: Any = mcp_client.app
        (route,) = [r for r in app.router.routes if isinstance(getattr(r, "app", None), BareMount)]

        def match(at: str) -> Match:
            return route.matches({"type": "http", "method": "POST", "path": at})[0]  # type: ignore[no-any-return]

        assert match("/mcp") is Match.FULL
        assert match(path) is Match.NONE
