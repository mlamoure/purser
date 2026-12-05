"""MCP Events extension (#721): protocol tests through a real MCP client
over streamable HTTP, on the 2026-07-28 protocol (server/discover) and for
a handshake-era client (initialize)."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any, ClassVar

import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp_types import Request, RequestParams
from pydantic import ConfigDict, TypeAdapter
from sqlalchemy import Engine

from tests.conftest import MCP_HTTP_TIMEOUT, today
from tests.event_receiver import Receiver, new_secret, standard_webhooks_verify
from tests.test_mcp import LiveServer

IDENTIFIER = "io.modelcontextprotocol/events"
ANY = TypeAdapter(dict[str, Any])
MODERN = "2026-07-28"
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "example-client", "version": "1.0.0"},
    "io.modelcontextprotocol/clientCapabilities": {"extensions": {IDENTIFIER: {}}},
}


class _Params(RequestParams):
    model_config = ConfigDict(extra="allow")


class _Named(Request[_Params, str]):
    name_param: ClassVar[str | None] = "name"


class _Unnamed(Request[_Params, str]):
    pass


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[LiveServer]:
    server = LiveServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def reader(admin_client: TestClient) -> str:
    return admin_client.post("/tokens", json={"name": "watcher", "scopes": ["read"]}).json()[
        "token"
    ]


def session_calls(
    url: str, token: str, calls: list[tuple[str, dict[str, Any]]], *, modern: bool = True
) -> list[dict[str, Any]]:
    """Run ``calls`` in one client session; an error becomes {"error": {...}}."""

    async def run() -> list[dict[str, Any]]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared.exceptions import MCPError

        out: list[dict[str, Any]] = []
        async with (
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}, timeout=MCP_HTTP_TIMEOUT
            ) as http,
            streamable_http_client(f"{url}/mcp", http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            if modern:
                found = await session.discover()
                out.append({"capabilities": found.capabilities.model_dump(by_alias=True)})
            else:
                init = await session.initialize()
                out.append({"capabilities": init.capabilities.model_dump(by_alias=True)})
            for method, params in calls:
                kind = _Unnamed if method == "events/list" else _Named
                try:
                    result = await session.send_request(
                        kind(method=method, params=_Params(**params)), ANY
                    )
                    out.append(result)
                except MCPError as exc:
                    out.append({"error": {"code": exc.error.code, "data": exc.error.data}})
        return out

    return asyncio.run(run())


class TestDiscovery:
    def test_modern_client_sees_extension_and_lists(
        self, live_server: LiveServer, reader: str
    ) -> None:
        caps, listed = session_calls(live_server.url, reader, [("events/list", {})])
        assert IDENTIFIER in (caps["capabilities"].get("extensions") or {})
        names = {e["name"] for e in listed["events"]}
        assert "bill.late" in names
        assert listed["resultType"] == "complete"

    def test_handshake_client_sees_extension_and_lists(
        self, live_server: LiveServer, reader: str
    ) -> None:
        caps, listed = session_calls(live_server.url, reader, [("events/list", {})], modern=False)
        assert IDENTIFIER in (caps["capabilities"].get("experimental") or {})
        assert {e["name"] for e in listed["events"]} >= {"transaction.posted"}


def raw_rpc(
    url: str, token: str, method: str, params: dict[str, Any], *, version: str = "2025-03-26"
) -> dict[str, Any]:
    """One JSON-RPC request sent byte-for-byte as written (no SDK stamping)."""
    import httpx

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": version,
    }
    if version == MODERN:
        headers["Mcp-Method"] = method
        if isinstance(params.get("name"), str):
            headers["Mcp-Name"] = params["name"]
        params = {"_meta": MODERN_META, **params}
    resp = httpx.post(
        f"{url}/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=headers,
        timeout=30,
    )
    assert resp.status_code == 200, resp.text
    if resp.headers["content-type"].startswith("text/event-stream"):
        data = [line[5:] for line in resp.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])  # type: ignore[no-any-return]
    return resp.json()  # type: ignore[no-any-return]


HANDSHAKE = "2025-03-26"
ERAS = [MODERN, HANDSHAKE]
ORIGIN = "https://receiver.example.com"
URL = f"{ORIGIN}/mcp-events/callback_123"


@pytest.fixture
def world(admin_client: TestClient) -> TestClient:
    admin_client.post(
        "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
    )
    admin_client.post(
        "/categories",
        json={"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
    )
    return admin_client


def _spend(client: TestClient, amount: str) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.dining",
            "amount": amount,
            "date": today().isoformat(),
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def rpc(url: str, token: str, era: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """The result, or {"error": {...}} — through the SDK client for the
    modern era (it stamps _meta and the routing headers) and byte-for-byte
    for the handshake era."""
    if era == MODERN:
        return session_calls(url, token, [(method, params)])[1]
    reply = raw_rpc(url, token, method, params, version=era)
    return reply["result"] if "result" in reply else {"error": reply["error"]}


class TestAdvertised:
    def test_handshake_initialize_carries_the_profile_key(
        self, live_server: LiveServer, reader: str
    ) -> None:
        reply = raw_rpc(
            live_server.url,
            reader,
            "initialize",
            {
                "protocolVersion": HANDSHAKE,
                "capabilities": {},
                "clientInfo": {"name": "example-server", "version": "1.0.0"},
            },
        )
        capabilities = reply["result"]["capabilities"]
        assert capabilities["events"] == {}
        assert capabilities["experimental"][IDENTIFIER] == {}

    def test_discover_carries_the_extension_and_the_profile_key(
        self, live_server: LiveServer, reader: str
    ) -> None:
        capabilities = raw_rpc(live_server.url, reader, "server/discover", {}, version=MODERN)[
            "result"
        ]["capabilities"]
        assert capabilities["extensions"][IDENTIFIER] == {}
        assert capabilities["events"] == {}

    def test_unauthenticated_is_refused(self, live_server: LiveServer, world: TestClient) -> None:
        import httpx

        resp = httpx.post(f"{live_server.url}/mcp/", json={"jsonrpc": "2.0", "id": 1})
        assert resp.status_code == 401


@pytest.mark.parametrize("era", ERAS)
class TestProtocol:
    def test_list(self, live_server: LiveServer, reader: str, era: str) -> None:
        listed = rpc(live_server.url, reader, era, "events/list", {})
        by_name = {e["name"]: e for e in listed["events"]}
        assert set(by_name) >= {
            "bill.late",
            "forecast.shortfall",
            "budget.threshold",
            "feed.auth_required",
            "feed.stale",
            "balance.drift",
            "suggestion.created",
            "recurring.price_changed",
            "variance.threshold",
            "asset.stale",
            "transaction.posted",
        }
        posted = by_name["transaction.posted"]
        assert posted["delivery"] == ["poll", "webhook"]
        assert set(posted["inputSchema"]["properties"]) == {
            "account",
            "category",
            "min_amount",
            "withhold",
        }
        assert posted["payloadSchema"]["additionalProperties"] is False

    def test_poll_resume_dedup_and_replay_bound(
        self,
        live_server: LiveServer,
        reader: str,
        world: TestClient,
        era: str,
        migrated_engine: Engine,
    ) -> None:
        from sqlalchemy import text

        url = live_server.url
        start = rpc(url, reader, era, "events/poll", {"name": "transaction.posted", "cursor": None})
        assert start["events"] == [] and start["truncated"] is False
        first = _spend(world, "-10.00")
        second = _spend(world, "-11.00")
        page = rpc(
            url,
            reader,
            era,
            "events/poll",
            {"name": "transaction.posted", "cursor": start["cursor"], "maxEvents": 1},
        )
        assert [e["data"]["transaction_id"] for e in page["events"]] == [first]
        assert page["hasMore"] is True
        rest = rpc(
            url,
            reader,
            era,
            "events/poll",
            {"name": "transaction.posted", "cursor": page["cursor"]},
        )
        assert [e["data"]["transaction_id"] for e in rest["events"]] == [second]
        again = rpc(
            url,
            reader,
            era,
            "events/poll",
            {"name": "transaction.posted", "cursor": start["cursor"], "maxEvents": 1},
        )
        assert again["events"][0]["eventId"] == page["events"][0]["eventId"]
        # Age the first event two hours: a five-minute bound skips it.
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE events SET at = at - interval '2 hours' WHERE entity_id = :id"),
                {"id": first},
            )
        old = rpc(url, reader, era, "events/poll", {"name": "transaction.posted", "cursor": None})[
            "cursor"
        ]
        from purser import event_subscriptions as service

        position = service.decode_cursor(old)
        stale = service.encode_cursor((position[0].replace(year=position[0].year - 1), position[1]))
        bounded = rpc(
            url,
            reader,
            era,
            "events/poll",
            {"name": "transaction.posted", "cursor": stale, "maxAgeMs": 300_000},
        )
        assert bounded["truncated"] is True
        assert [e["data"]["transaction_id"] for e in bounded["events"]] == [second]

    def test_poll_errors(self, live_server: LiveServer, reader: str, era: str) -> None:
        unknown = rpc(live_server.url, reader, era, "events/poll", {"name": "no.such"})
        assert unknown["error"]["code"] == -32023
        bad = rpc(
            live_server.url,
            reader,
            era,
            "events/poll",
            {"name": "transaction.posted", "arguments": {"min_amount": 5}},
        )
        assert bad["error"]["code"] == -32602

    def test_subscribe_refresh_unsubscribe(
        self,
        live_server: LiveServer,
        reader: str,
        world: TestClient,
        era: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        world.put("/config", json={"event_callback_origins": [ORIGIN]})
        params = {
            "name": "transaction.posted",
            "arguments": {"account": "assets.checking"},
            "delivery": {"mode": "webhook", "url": URL, "secret": receiver.secrets[0]},
            "cursor": None,
            "ttlMs": 3_600_000,
        }
        created = rpc(live_server.url, reader, era, "events/subscribe", params)
        assert created["id"].startswith("sub_") and created["truncated"] is False
        assert created["refreshBefore"].endswith("Z")
        tx = _spend(world, "-21.00")
        world.post("/webhooks/deliver")
        (body,) = receiver.bodies()
        assert body["data"]["transaction_id"] == tx
        request = next(r for r in receiver.requests if b'"eventId"' in r.content)
        assert standard_webhooks_verify(receiver.secrets[0], request.headers, request.content)
        assert request.headers["x-mcp-subscription-id"] == created["id"]
        refreshed = rpc(
            live_server.url, reader, era, "events/subscribe", {**params, "cursor": body["cursor"]}
        )
        assert refreshed["id"] == created["id"]
        assert refreshed["deliveryStatus"]["active"] is True
        assert refreshed["deliveryStatus"]["lastError"] is None
        gone = rpc(
            live_server.url,
            reader,
            era,
            "events/unsubscribe",
            {"name": params["name"], "arguments": params["arguments"], "delivery": {"url": URL}},
        )
        assert "error" not in gone
        _spend(world, "-22.00")
        world.post("/webhooks/deliver")
        assert len(receiver.bodies()) == 1

    def test_subscribe_refusals(
        self,
        live_server: LiveServer,
        reader: str,
        world: TestClient,
        era: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        params: dict[str, Any] = {
            "name": "transaction.posted",
            "arguments": {},
            "delivery": {"mode": "webhook", "url": URL, "secret": receiver.secrets[0]},
        }
        refused = rpc(live_server.url, reader, era, "events/subscribe", params)
        assert refused["error"]["code"] == -32024
        world.put("/config", json={"event_callback_origins": [ORIGIN]})
        plain = {
            **params,
            "delivery": {**params["delivery"], "url": "http://receiver.example.com/x"},
        }
        assert (
            rpc(live_server.url, reader, era, "events/subscribe", plain)["error"]["code"] == -32602
        )
        receiver.echo = False
        failed = rpc(live_server.url, reader, era, "events/subscribe", params)
        # The webhook profile (handshake-era clients) uses the draft's number.
        assert failed["error"]["code"] == (-32027 if era == MODERN else -32015)
        assert failed["error"]["data"] == {"reason": "challenge_failed"}
        writer = world.post("/tokens", json={"name": "w", "scopes": ["write"]}).json()["token"]
        receiver.echo = True
        denied = rpc(live_server.url, writer, era, "events/subscribe", params)
        assert denied["error"]["code"] == -32024


class TestWebhookProfileFixtures:
    """Requests shaped exactly as the webhook profile's pages show them
    (OpenAI's MCP Events guide; OpenClaw implements the same profile over
    2026-07-28). Only the event name, its arguments and the URL are Purser's."""

    SUBSCRIBE: ClassVar[dict[str, Any]] = {
        "name": "transaction.posted",
        "arguments": {"account": "assets.checking"},
        "delivery": {
            "mode": "webhook",
            "url": "https://receiver.example.com/mcp-events/callback_123",
            "secret": "<set per test>",
        },
        "cursor": None,
    }
    UNSUBSCRIBE: ClassVar[dict[str, Any]] = {
        "name": "transaction.posted",
        "arguments": {"account": "assets.checking"},
        "delivery": {
            "mode": "webhook",
            "url": "https://receiver.example.com/mcp-events/callback_123",
        },
    }

    @pytest.mark.parametrize("era", ERAS)
    def test_profile_subscribe_and_unsubscribe(
        self,
        live_server: LiveServer,
        reader: str,
        world: TestClient,
        era: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        world.put("/config", json={"event_callback_origins": [ORIGIN]})
        subscribe = {**self.SUBSCRIBE, "delivery": {**self.SUBSCRIBE["delivery"]}}
        subscribe["delivery"]["secret"] = receiver.secrets[0]  # type: ignore[index]
        reply = raw_rpc(live_server.url, reader, "events/subscribe", subscribe, version=era)
        result = reply["result"]
        assert set(result) >= {"id", "refreshBefore", "cursor", "truncated"}
        # The verification request the profile describes.
        (challenge,) = receiver.requests
        assert json.loads(challenge.content)["type"] == "verification"
        assert {"webhook-id", "webhook-timestamp", "webhook-signature"} <= set(challenge.headers)
        assert challenge.headers["x-mcp-subscription-id"] == result["id"]
        reply = raw_rpc(
            live_server.url, reader, "events/unsubscribe", self.UNSUBSCRIBE, version=era
        )
        assert "error" not in reply
        assert {k: v for k, v in reply["result"].items() if k not in ("resultType", "_meta")} == {}

    def test_modern_request_without_mcp_name_is_accepted(
        self, live_server: LiveServer, reader: str
    ) -> None:
        import httpx

        resp = httpx.post(
            f"{live_server.url}/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "events/poll",
                "params": {"_meta": MODERN_META, "name": "bill.late", "cursor": None},
            },
            headers={
                "Authorization": f"Bearer {reader}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": MODERN,
                "Mcp-Method": "events/poll",
            },
            timeout=30,
        )
        assert resp.status_code == 200, resp.text
        assert "cursor" in resp.text
