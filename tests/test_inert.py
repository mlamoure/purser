"""A copy started inert (#813, decision 200).

``PURSER_INERT=true`` starts a Purser that makes no outbound call: no
scheduler, no worker job, and every kind of outbound call refuses before any
I/O (409 ``inert``). The refusal is the whole effect: nothing is marked
failed, no ``sync.failed`` event, no connection status change. The web app,
the API, reads and hand edits work.

Every request here goes to a transport that records it and answers 599, so
"made no request" is checked, not assumed. Everything is synthetic.
"""

import contextlib
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from typer.testing import CliRunner

import purser.config
from purser import inert
from tests.conftest import today
from tests.test_feed import FeedHarness, payload_of

RealClient = httpx.Client
RealAsyncClient = httpx.AsyncClient


class Net:
    """Every httpx client built anywhere goes through this transport, which
    records the request and answers 599."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(599)

        transport = httpx.MockTransport(handler)

        def client(*args: Any, **kwargs: Any) -> httpx.Client:
            kwargs["transport"] = transport
            return RealClient(*args, **kwargs)

        def async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = transport
            return RealAsyncClient(*args, **kwargs)

        monkeypatch.setattr(httpx, "Client", client)
        monkeypatch.setattr(httpx, "AsyncClient", async_client)
        self.transport = transport


def _inert(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PURSER_INERT", "true")
    purser.config.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _settings_reread() -> Iterator[None]:
    yield
    purser.config.get_settings.cache_clear()


def _status(engine: Engine, connection_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT status FROM connections WHERE id = :id"), {"id": connection_id}
            ).scalar_one()
        )


def _failed(engine: Engine, connection_id: str) -> int:
    """``sync.failed`` events for this connection (the database is shared by
    the tests one worker runs, so other connections' events are not ours)."""
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT COUNT(*) FROM events WHERE type = 'sync.failed' AND entity_id = :id"),
                {"id": connection_id},
            ).scalar_one()
        )


def _count(engine: Engine, sql: str) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(sql)).scalar_one())


@pytest.fixture
def mapped(client: TestClient, clean_db: None, monkeypatch: pytest.MonkeyPatch) -> str:
    """A SimpleFIN connection with a mapped account, set up while live."""
    harness = FeedHarness(client, monkeypatch)
    harness.use_payload(payload_of([]))
    connection_id = harness.connect()
    harness.sync(connection_id)
    harness.map_new(connection_id, "Demo Checking", "assets.checking")
    return connection_id


class TestStart:
    def test_serve_starts_no_scheduler(
        self, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_forwarded_trust import serve_options

        def no_scheduler() -> None:
            raise AssertionError("an inert serve built a scheduler")

        monkeypatch.setattr("purser.scheduler.build_scheduler", no_scheduler)
        monkeypatch.delenv("PURSER_DISABLE_SCHEDULER", raising=False)
        _inert(monkeypatch)
        logs: list[Any] = []
        serve_options(monkeypatch, logs)
        assert any("started inert" in str(entry.get("event")) for entry in logs)

    def test_the_worker_idles(
        self, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from purser import cli

        def no_scheduler() -> None:
            raise AssertionError("an inert worker built a scheduler")

        def stop(_seconds: float) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr("purser.scheduler.build_scheduler", no_scheduler)
        monkeypatch.setattr(cli, "_run_migrations_checked", lambda: None)
        monkeypatch.setattr(cli, "_convert_split_backing", lambda: None)
        monkeypatch.setattr(cli, "configure_logging", lambda _level: None)
        monkeypatch.setattr(cli.time, "sleep", stop)
        _inert(monkeypatch)
        result = CliRunner().invoke(cli.app, ["worker"])
        assert result.exit_code == 0, (result.output, result.exception)


class TestOnDemand:
    def test_a_sync_answers_409_and_marks_nothing(
        self,
        mapped: str,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fetches = _count(migrated_engine, "SELECT COUNT(*) FROM raw_fetches")
        failed = _failed(migrated_engine, mapped)
        status = _status(migrated_engine, mapped)
        net = Net(monkeypatch)
        _inert(monkeypatch)

        resp = client.post(f"/connections/{mapped}/sync")
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == {"code": "inert", "message": inert.MESSAGE}
        assert net.requests == []
        assert _count(migrated_engine, "SELECT COUNT(*) FROM raw_fetches") == fetches
        assert _status(migrated_engine, mapped) == status
        assert _failed(migrated_engine, mapped) == failed

    def test_connecting_a_bank_answers_409(
        self, mapped: str, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_feed import SETUP_TOKEN

        net = Net(monkeypatch)
        _inert(monkeypatch)
        resp = client.post("/connections", json={"setup_token": SETUP_TOKEN})
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "inert"
        assert net.requests == []

    def test_reads_and_hand_edits_work(
        self, mapped: str, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resp = client.post(
            "/categories",
            json={"name": "Misc", "type": "category_expense", "path": "expenses.misc"},
        )
        assert resp.status_code == 201, resp.text
        net = Net(monkeypatch)
        _inert(monkeypatch)
        assert client.get("/accounts").status_code == 200
        resp = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": "expenses.misc",
                "amount": "-12.00",
                "date": "2026-01-15",
                "payee": "Example Cafe",
                "status": "posted",
            },
        )
        assert resp.status_code == 201, resp.text
        assert net.requests == []


class TestEveryKind:
    """Each kind's lowest request function refuses before any I/O, an
    injected client included."""

    def test_each_guard_refuses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from datetime import date

        from purser import ai_providers, event_subscriptions, webhooks
        from purser.feed import plaid, simplefin
        from purser.holdings import providers

        net = Net(monkeypatch)
        client = httpx.Client(transport=net.transport)
        _inert(monkeypatch)
        calls = [
            lambda: simplefin.claim_access_url(
                "aHR0cHM6Ly9leGFtcGxlLmNvbS9jbGFpbS8x", client=client
            ),
            lambda: simplefin.fetch_accounts(
                "https://user:pw@bridge.example.com/simplefin", client=client
            ),
            lambda: plaid.request(
                plaid.Keys(environment="sandbox", client_id="id", secret="secret"),
                "/item/get",
                {},
                client=client,
            ),
            lambda: providers.TiingoProvider("key", client=client).closes(
                "EXMP", date(2026, 1, 1), date(2026, 1, 2)
            ),
            lambda: providers.EodhdProvider("key", client=client).closes(
                "EXMP", date(2026, 1, 1), date(2026, 1, 2)
            ),
            lambda: providers.TwelveDataProvider("key", client=client).closes(
                "EXMP", date(2026, 1, 1), date(2026, 1, 2)
            ),
            lambda: ai_providers._request(
                "GET", "https://ai.example.com/models", headers={}, timeout=1, client=client
            ),
            lambda: webhooks._post(
                "https://hooks.example.com/in", b"{}", {}, deadline=1, client=client
            ),
            lambda: event_subscriptions.post(
                "https://hooks.example.com/in",
                handle="h",
                keys=[b"k" * 32],
                message_id="m",
                payload={},
            ),
        ]
        for call in calls:
            with pytest.raises(inert.InertError):
                call()
        assert net.requests == []


@pytest.fixture
def restored(
    mapped: str, client: TestClient, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """What a restored copy of a working instance holds, set up while live:
    a mapped bank connection, a price provider with a held symbol, an admin
    webhook and an agent's event subscription each with a delivery waiting
    in the queue, and an AI provider with rows payee memory answers and a
    row only the model could."""
    from purser import db, event_subscriptions, webhooks
    from purser.holdings import service as holdings
    from tests.event_receiver import Receiver, new_secret
    from tests.test_event_subscriptions import ORIGIN, _allow, _subscribe, _token

    for name, path in (("Dining", "expenses.dining"), ("Uncategorized", "expenses.uncategorized")):
        resp = client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
        assert resp.status_code == 201, resp.text
    # Prices: Tiingo, and one symbol held on a hand-tracked brokerage account.
    resp = client.put("/config", json={"price_provider": "tiingo", "price_api_key": "k" * 40})
    assert resp.status_code == 200, resp.text
    resp = client.post(
        "/accounts", json={"name": "Broker", "type": "brokerage", "path": "assets.broker"}
    )
    broker = resp.json()["id"]
    assert (
        client.patch(f"/accounts/{broker}", json={"holdings_source": "manual"}).status_code == 200
    )
    with db.get_sessionmaker()() as session:
        holdings.record_position(
            session,
            account_ref=broker,
            symbol="EXMP",
            quantity=Decimal("10"),
            as_of=today() - timedelta(days=5),
            token=None,
        )
        session.commit()
    # The AI provider, and rows: two posted ones that teach payee memory, a
    # pending one memory answers, and one only the model could.
    resp = client.put(
        "/config",
        json={
            "ai_provider": "local",
            "ai_base_url": "http://127.0.0.1:11434/v1",
            "ai_model": "example-model",
        },
    )
    assert resp.status_code == 200, resp.text

    def row(payee: str, category: str, days_ago: int, status: str) -> str:
        resp = client.post(
            "/transactions",
            json={
                "account": "assets.checking",
                "category": category,
                "amount": "-12.00",
                "date": (today() - timedelta(days=days_ago)).isoformat(),
                "payee": payee,
                "status": status,
            },
        )
        assert resp.status_code == 201, resp.text
        return str(resp.json()["id"])

    row("Example Diner", "expenses.dining", 30, "posted")
    row("Example Diner", "expenses.dining", 20, "posted")
    remembered = row("Example Diner", "expenses.uncategorized", 1, "pending")
    unknown = row("Example Mystery Shop", "expenses.uncategorized", 0, "pending")
    # An admin webhook and an agent's subscription, each with a delivery
    # waiting (fanned out, never sent).
    resp = client.post(
        "/webhooks", json={"url": "https://hooks.example.com/in", "event_types": ["*"]}
    )
    assert resp.status_code == 201, resp.text
    webhook = resp.json()["id"]
    secret = new_secret()
    receiver = Receiver(secret)
    receiver.install(monkeypatch)
    _allow(client, ORIGIN)
    _subscribe(_token(client), secret)
    row("Example Cafe", "expenses.dining", 0, "posted")
    with db.get_sessionmaker()() as session:
        webhooks.fan_out(session)
        event_subscriptions.fan_out(session)
        session.commit()
    queue = _queue(migrated_engine)
    assert {kind for kind, _status, _attempts in queue} == {"admin", "agent"}
    assert all(attempts == 0 for _kind, _status, attempts in queue)
    return {"webhook": webhook, "remembered": remembered, "unknown": unknown, "queue": queue}


def _queue(engine: Engine) -> list[tuple[str, str, int]]:
    """The delivery queue: (admin | agent, status, attempts), oldest first."""
    with engine.connect() as conn:
        return [
            ("admin" if r.subscription_id else "agent", r.status, int(r.attempts))
            for r in conn.execute(
                text(
                    "SELECT subscription_id, status, attempts FROM webhook_deliveries"
                    " ORDER BY created_at, id"
                )
            )
        ]


def _failing_subscriptions(engine: Engine) -> int:
    return _count(engine, "SELECT COUNT(*) FROM event_subscriptions WHERE failed_since IS NOT NULL")


def _events(engine: Engine, type_: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT COUNT(*) FROM events WHERE type = :t"), {"t": type_}
            ).scalar_one()
        )


def _audits(engine: Engine, action: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT COUNT(*) FROM audit_log WHERE action = :a"), {"a": action}
            ).scalar_one()
        )


class TestARestoredCopy:
    """A copy of a working instance, started inert: every outbound path
    refuses before it writes, and the restored state is left as it was."""

    def test_every_registered_job_makes_no_request_and_marks_nothing(
        self,
        restored: dict[str, Any],
        mapped: str,
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Every job the scheduler has, run directly (the scheduler itself
        never starts on an inert copy). A job added later that calls out
        without a guard, or catches the refusal as a failure, fails here."""
        from purser import scheduler

        status = _status(migrated_engine, mapped)
        failed = _failed(migrated_engine, mapped)
        price_failures = _events(migrated_engine, "price.fetch_failed")
        failing = _failing_subscriptions(migrated_engine)
        net = Net(monkeypatch)
        _inert(monkeypatch)

        scheduler._register_builtin_jobs()
        for _job_id, _cron, job in list(scheduler._JOBS):
            with contextlib.suppress(inert.InertError):  # refused before any write
                job()
        assert net.requests == []
        assert _failed(migrated_engine, mapped) == failed
        assert _status(migrated_engine, mapped) == status
        assert _events(migrated_engine, "price.fetch_failed") == price_failures
        assert _queue(migrated_engine) == restored["queue"]
        assert _failing_subscriptions(migrated_engine) == failing

    def test_price_fetch_and_key_test_answer_409(
        self,
        restored: dict[str, Any],
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        price_failures = _events(migrated_engine, "price.fetch_failed")
        audits = _audits(migrated_engine, "price.fetch")
        net = Net(monkeypatch)
        _inert(monkeypatch)
        for route, body in (("/prices/fetch", None), ("/prices/test", {})):
            resp = client.post(route, json=body) if body is not None else client.post(route)
            assert resp.status_code == 409, (route, resp.text)
            assert resp.json()["detail"]["code"] == "inert"
        assert net.requests == []
        assert _events(migrated_engine, "price.fetch_failed") == price_failures
        assert _audits(migrated_engine, "price.fetch") == audits

    def test_webhook_test_answers_409_and_uses_up_nothing(
        self,
        restored: dict[str, Any],
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        net = Net(monkeypatch)
        _inert(monkeypatch)
        resp = client.post(f"/webhooks/{restored['webhook']}/test")
        assert resp.status_code == 409, resp.text
        assert net.requests == []
        assert _audits(migrated_engine, "webhook.test") == 0
        assert _audits(migrated_engine, "webhook.test_result") == 0

    def test_deliver_now_leaves_the_queue_as_restored(
        self,
        restored: dict[str, Any],
        client: TestClient,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        failing = _failing_subscriptions(migrated_engine)
        net = Net(monkeypatch)
        _inert(monkeypatch)
        resp = client.post("/webhooks/deliver")
        assert resp.status_code == 409, resp.text
        assert net.requests == []
        assert _queue(migrated_engine) == restored["queue"]
        assert _failing_subscriptions(migrated_engine) == failing

    def test_categorize_now_runs_rules_and_memory_for_every_row(
        self, restored: dict[str, Any], client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The AI step is off, as with no provider; the pass does not stop
        at the first row that needs the model."""
        net = Net(monkeypatch)
        _inert(monkeypatch)
        resp = client.post("/categorize/run")
        assert resp.status_code == 200, resp.text
        assert resp.json()["deterministic"] >= 1
        assert net.requests == []
        category = {
            key: client.get(f"/transactions/{restored[key]}").json()["category_path"]
            for key in ("remembered", "unknown")
        }
        assert category == {"remembered": "expenses.dining", "unknown": "expenses.uncategorized"}

    def test_the_ai_test_refuses_before_any_lookup(
        self, restored: dict[str, Any], client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import socket

        looked_up: list[object] = []

        def recorded(*args: object, **kwargs: object) -> object:
            looked_up.append(args)
            raise OSError("no lookups in this test")

        # A host name, so a test that resolved it first would be seen.
        resp = client.put("/config", json={"ai_base_url": "http://ai.example.com/v1"})
        assert resp.status_code == 200, resp.text
        net = Net(monkeypatch)
        _inert(monkeypatch)
        monkeypatch.setattr(socket, "getaddrinfo", recorded)
        resp = client.post("/config/ai/test", json={})
        assert resp.status_code == 409, resp.text
        assert looked_up == [] and net.requests == []


def test_an_event_subscription_handshake_gets_the_inert_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent subscribing with a callback over MCP gets a proper error
    with the inert message, whatever its protocol version."""
    import asyncio
    from types import SimpleNamespace

    from mcp.shared.exceptions import MCPError

    from purser import event_subscriptions
    from purser.mcp import events

    def handshake() -> None:
        inert.refuse()

    _inert(monkeypatch)
    for version in ("2025-06-18", "2024-11-05"):
        ctx = SimpleNamespace(protocol_version=version)
        with pytest.raises(MCPError) as raised:
            asyncio.run(events._run(ctx, handshake))  # type: ignore[arg-type]
        assert raised.value.error.code == event_subscriptions.UNSUPPORTED
        assert raised.value.error.message == inert.MESSAGE


class TestHowItShows:
    def test_health_and_the_session_say_inert(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert admin_client.get("/healthz").json()["inert"] is False
        assert admin_client.get("/auth/me").json()["inert"] is False
        _inert(monkeypatch)
        assert admin_client.get("/healthz").json()["inert"] is True
        assert admin_client.get("/auth/me").json()["inert"] is True


@pytest.fixture(scope="module")
def live_server(migrated_engine: Engine) -> Iterator[Any]:
    from tests.test_mcp import LiveServer

    server = LiveServer()
    server.start()
    yield server
    server.stop()


def test_an_agent_is_told_the_copy_is_inert(
    mapped: str, client: TestClient, live_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP ``trigger_sync`` on an inert copy answers a tool error carrying
    the same words as the 409."""
    from tests.test_mcp import _mcp_raw

    token = client.post("/tokens", json={"name": "agent", "scopes": ["write"]}).json()["token"]
    net = Net(monkeypatch)
    _inert(monkeypatch)
    result = _mcp_raw(live_server.url, token, "trigger_sync", {"connection_id": mapped})
    assert result.is_error
    assert "started inert" in result.content[0].text
    assert net.requests == []
