"""GET /config/network: how this Purser is reached (#632, #771).

The app cannot see the host's port publishing from inside its container, so
the mode comes from what the deployment reports (Compose passes
PURSER_BIND_ADDRESS) and is "unknown" when it reports nothing. The response
also says whether the address the Purser UI is open at is one agents can use.
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from purser.config import get_settings


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Settings re-read per request: set variables, then call the route."""
    for name in (
        "PURSER_PUBLIC_URL",
        "PURSER_BIND_ADDRESS",
        "PURSER_ALLOWED_HOSTS",
        "FORWARDED_ALLOW_IPS",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    monkeypatch.undo()
    get_settings.cache_clear()


def _set(env: pytest.MonkeyPatch, **variables: str) -> None:
    for key, value in variables.items():
        env.setenv(f"PURSER_{key.upper()}", value)
    get_settings.cache_clear()


def _network(client: TestClient, host: str | None = None, **headers: str) -> dict[str, object]:
    sent = {name.replace("_", "-"): value for name, value in headers.items()}
    if host:
        sent["Host"] = host
    resp = client.get("/config/network", headers=sent)
    assert resp.status_code == 200, resp.text
    body: dict[str, object] = resp.json()
    return body


class TestNetworkReport:
    def test_compose_default_is_this_machine(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        _set(env, bind_address="127.0.0.1", public_url="http://localhost:8000")
        body = _network(admin_client, "localhost:8000")
        assert body["reach"] == "this_machine"
        assert body["mcp_url"] == "http://localhost:8000/mcp"
        assert body["bind_address"] == "127.0.0.1"
        assert body["public_url_is_local"] is True
        assert body["request_host_accepted"] is True
        assert str(body["guide_url"]).endswith(
            "/tutorials/ai-setup/#use-purser-from-another-machine-on-the-home-network"
        )

    def test_home_network_reports_the_address_and_the_names(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        _set(
            env,
            bind_address="0.0.0.0",
            public_url="http://192.0.2.10:8000/",
            allowed_hosts="192.0.2.10,homeserver,homeserver.local",
        )
        body = _network(admin_client, "homeserver.local:8000")
        assert body["reach"] == "home_network"
        assert body["public_url"] == "http://192.0.2.10:8000"
        assert body["mcp_url"] == "http://192.0.2.10:8000/mcp"
        assert body["allowed_hosts"] == ["192.0.2.10", "homeserver", "homeserver.local"]
        assert body["public_url_is_local"] is False
        assert body["request_host"] == "homeserver.local:8000"
        assert body["request_host_accepted"] is True

    def test_an_unreported_deployment_is_unknown(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        _set(env, public_url="http://192.0.2.10:8000")
        body = _network(admin_client, "192.0.2.10:8000")
        assert body["reach"] == "unknown"
        assert body["bind_address"] is None
        assert body["mcp_url"] == "http://192.0.2.10:8000/mcp"

    def test_an_https_public_url_is_a_reverse_proxy(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        _set(env, bind_address="127.0.0.1", public_url="https://purser.example.com")
        body = _network(admin_client, "purser.example.com")
        assert body["reach"] == "reverse_proxy"
        assert body["request_host_accepted"] is True
        assert body["port_reach"] == "this_machine"
        assert str(body["proxy_guide_url"]).endswith("/how-to/reverse-proxy/")

    def test_a_proxy_beside_an_open_port_is_reported(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        """https says a proxy is in front; the bind address still says the
        plain-HTTP port is open on the home network beside it (#771)."""
        _set(env, bind_address="0.0.0.0", public_url="https://purser.example.com")
        body = _network(admin_client, "purser.example.com")
        assert body["reach"] == "reverse_proxy"
        assert body["port_reach"] == "home_network"


def _through(admin: TestClient, peer: str, forwarded_for: str) -> dict[str, object]:
    """GET /config/network from a new app (it reads FORWARDED_ALLOW_IPS when
    built) as a connection from ``peer`` carrying ``forwarded_for``."""
    from purser.api.app import create_app

    visitor = TestClient(create_app(), client=(peer, 50000))
    visitor.cookies.update(admin.cookies)
    try:
        return _network(
            visitor, "purser.example.com", x_forwarded_for=forwarded_for, x_forwarded_proto="https"
        )
    finally:
        visitor.close()


class TestProxySeenInTheRequest:
    """What one request shows of a reverse proxy (#771). The test client
    connects as ``testclient``, which stands for the proxy's own address."""

    def test_a_direct_request_shows_no_proxy(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        _set(env, bind_address="127.0.0.1")
        body = _network(admin_client, "localhost:8000")
        assert body["via_proxy"] is False
        assert body["forwarded_trusted"] is None
        assert body["proxy_address"] is None

    def test_headers_the_server_did_not_apply_name_the_proxy_address(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        """The client address is still the proxy's: its headers were not
        trusted, and that address is what FORWARDED_ALLOW_IPS needs."""
        _set(env, bind_address="127.0.0.1")
        body = _network(
            admin_client,
            "purser.example.com",
            x_forwarded_for="198.51.100.7",
            x_forwarded_proto="https",
        )
        assert body["via_proxy"] is True
        assert body["forwarded_trusted"] is False
        assert body["proxy_address"] == "testclient"

    def test_with_no_proxy_trusted_the_report_says_so(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        """#784: FORWARDED_ALLOW_IPS unset trusts no proxy, a proxy on the
        same machine included, and the page needs to know it is unset."""
        _set(env, bind_address="127.0.0.1")
        body = _network(admin_client, "purser.example.com", x_forwarded_for="testclient")
        assert body["forwarded_allow_ips"] is None
        assert body["forwarded_trusted"] is False
        assert body["proxy_address"] == "testclient"

    def test_a_listed_proxy_whose_headers_were_applied(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        """The app's ForwardedHeaders applied the header for a peer
        FORWARDED_ALLOW_IPS lists: the client address is the visitor's."""
        env.setenv("FORWARDED_ALLOW_IPS", "172.30.80.1")
        _set(env, bind_address="127.0.0.1", public_url="https://purser.example.com")
        body = _through(admin_client, "172.30.80.1", "198.51.100.7")
        assert body["forwarded_allow_ips"] == "172.30.80.1"
        assert body["forwarded_trusts_everyone"] is False
        assert body["forwarded_trusted"] is True
        assert body["proxy_address"] is None

    def test_a_peer_off_the_list_is_untrusted_though_the_header_names_it(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        """#784 review: the list names another proxy; this one connects from
        127.0.0.1 and the admin browses on that machine, so X-Forwarded-For
        is 127.0.0.1 too. The page must still say the headers were ignored."""
        env.setenv("FORWARDED_ALLOW_IPS", "172.30.80.1")
        _set(env, bind_address="127.0.0.1", public_url="https://purser.example.com")
        body = _through(admin_client, "127.0.0.1", "127.0.0.1")
        assert body["forwarded_trusted"] is False
        assert body["proxy_address"] == "127.0.0.1"

    @pytest.mark.parametrize("value", ["*", "0.0.0.0/0", "::/0"])
    def test_a_list_that_trusts_everyone_is_reported(
        self, admin_client: TestClient, env: pytest.MonkeyPatch, value: str
    ) -> None:
        env.setenv("FORWARDED_ALLOW_IPS", value)
        _set(env, bind_address="127.0.0.1")
        body = _network(admin_client, "localhost:8000")
        assert body["forwarded_allow_ips"] == value
        assert body["forwarded_trusts_everyone"] is True

    def test_a_proxy_that_sends_no_client_address_cannot_be_judged(
        self, admin_client: TestClient, env: pytest.MonkeyPatch
    ) -> None:
        _set(env, bind_address="127.0.0.1")
        body = _network(admin_client, "purser.example.com", x_forwarded_proto="https")
        assert body["via_proxy"] is True
        assert body["forwarded_trusted"] is None
        assert body["proxy_address"] is None

    @pytest.mark.parametrize("host", ["otherbox:8000", "192.0.2.99:8000"])
    def test_an_address_agents_cannot_use_is_flagged(
        self, admin_client: TestClient, env: pytest.MonkeyPatch, host: str
    ) -> None:
        """The mismatch hint's source: the UI is open at a name the MCP Host
        guard refuses, so connection steps copied from it would get 421."""
        _set(
            env,
            bind_address="0.0.0.0",
            public_url="http://192.0.2.10:8000",
            allowed_hosts="homeserver",
        )
        body = _network(admin_client, host)
        assert body["request_host"] == host
        assert body["request_host_accepted"] is False


class TestNetworkScope:
    def test_unauthenticated_gets_401(self, clean_db: None, client: TestClient) -> None:
        assert client.get("/config/network").status_code == 401

    def test_agent_tokens_get_403(self, admin_client: TestClient) -> None:
        token = admin_client.post(
            "/tokens", json={"name": "agent", "scopes": ["read", "write"]}
        ).json()["token"]
        resp = admin_client.get("/config/network", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 403
