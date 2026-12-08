"""Sync now (#1203, decision 237): a sync started by a person or an agent
settles like the scheduled one.

The scheduler, ``POST /connections/{id}/sync``, ``POST /connections/sync``
and MCP ``trigger_sync`` share one routine: the connections one after
another, then the answer; the matching pass, then the categorization pass,
follow without a further request. Each answer says what landed on each
account and when its bank last reported; ``GET /connections`` says when the
day's request limit frees a request.

Synthetic data only; dates come from the pinned clock (#533); money is
Decimal or decimal strings (guardrail 1). The SimpleFIN client is stubbed at
its own boundary (``tests.test_mcp_feed.StubBridge``); Plaid through
``tests.plaid_fake``.
"""

import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from purser.feed import service, simplefin
from tests import plaid_fake as fake
from tests import test_mcp, test_mcp_feed
from tests.conftest import today
from tests.test_categorize import _ai_env, _mock_ai_transport, _patch_http
from tests.test_mcp import LiveServer, _mcp_call
from tests.test_mcp_feed import PATH, StubBridge, _row, _token

# Fixtures shared with the MCP feed tests and the Plaid fake.
live_server = test_mcp.live_server
bridge = test_mcp_feed.bridge
connected = test_mcp_feed.connected
plaid_enabled = fake.plaid_enabled

BILL = "-80.00"


def _imported_rows(engine: Engine) -> list[tuple[str, str]]:
    """(content hash, status) of every live imported row on the test's account."""
    with engine.connect() as conn:
        return [
            (str(h), str(s))
            for h, s in conn.execute(
                text(
                    "SELECT DISTINCT t.content_hash, t.status FROM transactions t "
                    "JOIN postings p ON p.transaction_id = t.id "
                    "JOIN accounts a ON a.id = p.account_id "
                    "WHERE a.path = CAST(:path AS ltree) AND t.origin = 'import' "
                    "AND t.status <> 'void'"
                ),
                {"path": PATH},
            )
        ]


def _bill(client: TestClient) -> str:
    """A weekly bill due today on the fed account; today's occurrence id."""
    resp = client.post(
        "/schedules",
        json={
            "name": "City Utilities",
            "account": PATH,
            "rrule": "FREQ=WEEKLY",
            "dtstart": today().isoformat(),
            "amount": BILL,
            "payee": "City Utilities",
        },
    )
    assert resp.status_code == 201, resp.text
    instances = client.get(f"/schedules/{resp.json()['id']}").json()["instances"]
    (occurrence,) = [i for i in instances if i["date"] == today().isoformat()]
    return str(occurrence["transaction_id"])


def _bank_rows(bridge: StubBridge) -> None:
    """The bank row that pays the bill, and a coffee nothing at import
    categorizes (no rule, no payee memory): only the model does."""
    bridge.rows = [
        {**_row(0, BILL, "CITY UTILITIES 0042"), "payee": "City Utilities"},
        {**_row(1, "-4.50", "SYNTHETIC COFFEE 17"), "payee": "Synthetic Coffee"},
    ]


def _status(client: TestClient, transaction_id: str) -> str:
    return str(client.get(f"/transactions/{transaction_id}").json()["status"])


def _coffee_category(client: TestClient) -> str:
    page = client.get("/transactions", params={"account": PATH, "limit": 50}).json()
    (coffee,) = [t for t in page["items"] if t["payee"] == "Synthetic Coffee"]
    return str(coffee["category_path"])


@pytest.fixture
def settling(
    admin_client: TestClient,
    connected: str,
    bridge: StubBridge,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, str]]:
    """A connected account, a bill due today, a configured model that files
    any row under dining, and the bank rows that settle the bill and that
    the model categorizes: (connection id, occurrence id)."""
    import purser.config

    occurrence = _bill(admin_client)
    resp = admin_client.post(
        "/categories",
        json={"name": "Dining", "type": "category_expense", "path": "expenses.dining"},
    )
    assert resp.status_code == 201, resp.text
    _ai_env(monkeypatch, "openai")
    _patch_http(
        monkeypatch, _mock_ai_transport('{"category": "expenses.dining", "confidence": 0.9}', [])
    )
    _bank_rows(bridge)
    yield connected, occurrence
    purser.config.get_settings.cache_clear()


class TestTheSyncSettles:
    """The gap (#1203): a sync by hand imported rows and stopped, so the
    bill stayed open beside its payment until the 06:45 matching job, and
    the row uncategorized until the next scheduled sync."""

    def test_a_rest_sync_settles_the_bill_and_categorizes_the_row(
        self, admin_client: TestClient, settling: tuple[str, str]
    ) -> None:
        connection_id, occurrence = settling
        resp = admin_client.post(f"/connections/{connection_id}/sync")
        assert resp.status_code == 200, resp.text
        assert resp.json()["imported"] == 2
        # Nothing more is asked: the response's background task (which the
        # test client runs before it returns) matched and categorized.
        assert _status(admin_client, occurrence) == "void"  # matched
        assert _coffee_category(admin_client) == "expenses.dining"

    def test_the_answer_comes_first_then_matching_then_categorization(
        self,
        admin_client: TestClient,
        settling: tuple[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Matching can take a minute on a large ledger, so neither pass
        holds the request (decision 237): the answer comes once the import is
        done, and one background task runs matching, then categorization."""
        from purser import categorize, matching

        connection_id, occurrence = settling
        later: list[Callable[[], None]] = []
        real_after = service.after_sync
        monkeypatch.setattr(service, "after_sync", lambda: later.append(real_after))
        order: list[str] = []
        real_matching, real_categorize = matching.run_matching_job, categorize.run

        def run_matching_job() -> None:
            order.append("matching")
            real_matching()

        def run(*a: Any, **kw: Any) -> dict[str, int]:
            order.append("categorize")
            return real_categorize(*a, **kw)

        monkeypatch.setattr(matching, "run_matching_job", run_matching_job)
        monkeypatch.setattr(categorize, "run", run)

        assert admin_client.post(f"/connections/{connection_id}/sync").status_code == 200
        assert order == []  # neither pass ran inside the request
        assert _status(admin_client, occurrence) == "expected"
        assert _coffee_category(admin_client) == "expenses.uncategorized"
        assert len(later) == 1  # queued behind the answer, nothing asked again

        later[0]()
        assert order == ["matching", "categorize"]
        assert _status(admin_client, occurrence) == "void"
        assert _coffee_category(admin_client) == "expenses.dining"

    def test_a_failing_pass_fails_neither_the_sync_nor_the_other_pass(
        self,
        admin_client: TestClient,
        settling: tuple[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from purser import categorize, matching

        connection_id, occurrence = settling
        real_matching = matching.run_matching

        def broken(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("synthetic failure")

        # The matching job never raises (it rolls back and logs): broken
        # inside, the sync still answers and categorization still runs (the
        # test client runs the background task before it returns).
        monkeypatch.setattr(matching, "run_matching", broken)
        resp = admin_client.post(f"/connections/{connection_id}/sync")
        assert resp.status_code == 200, resp.text
        assert _status(admin_client, occurrence) == "expected"
        assert _coffee_category(admin_client) == "expenses.dining"

        # Categorization broken: the next sync still answers, and its
        # matching pass settles the bill.
        monkeypatch.setattr(matching, "run_matching", real_matching)
        monkeypatch.setattr(categorize, "run", broken)
        resp = admin_client.post(f"/connections/{connection_id}/sync")
        assert resp.status_code == 200, resp.text
        assert _status(admin_client, occurrence) == "void"

    def test_the_scheduled_sync_runs_the_same_routine(
        self, admin_client: TestClient, settling: tuple[str, str], migrated_engine: Engine
    ) -> None:
        connection_id, occurrence = settling
        with migrated_engine.begin() as conn:  # this test's connection only
            conn.execute(
                text("UPDATE connections SET status = 'disabled' WHERE id <> :id"),
                {"id": connection_id},
            )
        service.sync_all_active()
        assert _status(admin_client, occurrence) == "void"
        assert _coffee_category(admin_client) == "expenses.dining"


class TestSyncAnswer:
    def test_each_account_says_what_landed_and_when_the_bank_reported(
        self, admin_client: TestClient, connected: str, bridge: StubBridge
    ) -> None:
        bridge.rows = [_row(2, "-9.00", "Synthetic Grocer"), _row(1, "-3.00", "Synthetic Cafe")]
        body = admin_client.post(f"/connections/{connected}/sync").json()
        (account_id,) = [a["id"] for a in admin_client.get("/accounts").json() if a["path"] == PATH]
        assert body["accounts"] == [
            {"account_id": account_id, "imported": 2, "balance_date": today().isoformat()}
        ]
        again = admin_client.post(f"/connections/{connected}/sync").json()
        assert again["accounts"] == [
            {"account_id": account_id, "imported": 0, "balance_date": today().isoformat()}
        ]


class TestSyncEveryConnection:
    def test_every_live_connection_one_after_another_a_failure_stopping_none(
        self,
        admin_client: TestClient,
        connected: str,
        bridge: StubBridge,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.test_feed import SETUP_TOKEN

        second = admin_client.post("/connections", json={"setup_token": SETUP_TOKEN}).json()["id"]
        # The first connection's bank fails; the second still syncs.
        failing = {connected}
        real_sync = service.sync_connection

        def sync_connection(session: Session, *, connection_id: uuid.UUID, **kw: Any) -> Any:
            if str(connection_id) in failing:
                raise service.FeedError("sync failed: the bank said no (synthetic)")
            return real_sync(session, connection_id=connection_id, **kw)

        monkeypatch.setattr(service, "sync_connection", sync_connection)
        resp = admin_client.post("/connections/sync")
        assert resp.status_code == 200, resp.text
        by_id = {entry["connection_id"]: entry for entry in resp.json()}
        assert set(by_id) == {connected, second}
        assert by_id[connected]["ok"] is False
        assert by_id[connected]["error"] == "sync failed: the bank said no (synthetic)"
        assert by_id[connected]["provider"] == "simplefin"
        assert by_id[second]["ok"] is True and by_id[second]["error"] is None
        assert by_id[second]["provider"] == "simplefin"
        assert isinstance(by_id[second]["imported"], int)
        assert by_id[second]["raw_fetch_id"]
        assert by_id[second]["accounts"] == []  # nothing mapped on it

    def test_no_connection_is_an_empty_list(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        with migrated_engine.begin() as conn:
            conn.execute(text("UPDATE connections SET status = 'disabled'"))
        resp = admin_client.post("/connections/sync")
        assert resp.status_code == 200, resp.text
        assert resp.json() == []

    def test_a_member_may_sync_and_a_reader_may_not(
        self, admin_client: TestClient, connected: str
    ) -> None:
        reader = _token(admin_client, "reader-sync", ["read"])
        writer = _token(admin_client, "writer-sync", ["read", "write"])
        assert (
            admin_client.post(
                "/connections/sync", headers={"Authorization": f"Bearer {reader}"}
            ).status_code
            == 403
        )
        resp = admin_client.post("/connections/sync", headers={"Authorization": f"Bearer {writer}"})
        assert resp.status_code == 200, resp.text
        assert [e["connection_id"] for e in resp.json()] == [connected]


class TestTheLimitSaidAhead:
    def _seed_fetches(self, engine: Engine, connection_id: str, ages: list[timedelta]) -> None:
        from purser import crypto

        with engine.begin() as conn:
            for age in ages:
                conn.execute(
                    text(
                        "INSERT INTO raw_fetches (connection_id, source, content_hash, "
                        "payload_enc, fetched_at) VALUES (:c, 'simplefin', :h, :p, :at)"
                    ),
                    {
                        "c": connection_id,
                        "h": uuid.uuid4().hex,
                        "p": crypto.encrypt("{}"),
                        "at": datetime.now(UTC) - age,
                    },
                )

    def _health(self, client: TestClient, connection_id: str) -> dict[str, Any]:
        (row,) = [h for h in client.get("/connections").json() if h["id"] == connection_id]
        return dict(row)

    def test_null_while_requests_remain_then_when_the_oldest_leaves(
        self, admin_client: TestClient, connected: str, migrated_engine: Engine
    ) -> None:
        health = self._health(admin_client, connected)
        assert health["next_fetch_at"] is None
        assert health["one_login"] is False
        used = health["fetches_today"]
        oldest = timedelta(hours=20)
        self._seed_fetches(
            migrated_engine,
            connected,
            [oldest] + [timedelta(hours=1)] * (simplefin.BRIDGE_MAX_FETCHES_PER_DAY - used - 1),
        )
        health = self._health(admin_client, connected)
        assert health["fetches_today"] == simplefin.BRIDGE_MAX_FETCHES_PER_DAY
        expected = datetime.now(UTC) - oldest + timedelta(days=1)
        assert abs(datetime.fromisoformat(health["next_fetch_at"]) - expected) < timedelta(
            minutes=1
        )
        # The refusal is the one it always was.
        resp = admin_client.post(f"/connections/{connected}/sync")
        assert resp.status_code == 422
        assert resp.json()["detail"] == "Bridge rate limit reached (24 fetches/day); try later"


class TestTriggerSyncOverMcp:
    def test_an_account_syncs_its_connection_then_matching_and_categorization(
        self,
        live_server: LiveServer,
        admin_client: TestClient,
        settling: tuple[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        connection_id, occurrence = settling
        done = threading.Event()
        real_after = service.after_sync

        def after_sync() -> None:
            real_after()
            done.set()

        monkeypatch.setattr(service, "after_sync", after_sync)
        token = _token(admin_client, "agent-sync", ["read", "write"])
        (answer,) = _mcp_call(live_server.url, token, [("trigger_sync", {"account": PATH})])
        assert answer == {"synced": [{"connection_id": connection_id, "imported": 2, "ok": True}]}
        assert done.wait(30)  # matching and categorization followed on their own
        assert _status(admin_client, occurrence) == "void"
        assert _coffee_category(admin_client) == "expenses.dining"

    def test_an_account_no_connection_feeds_is_a_plain_error(
        self, live_server: LiveServer, admin_client: TestClient, connected: str
    ) -> None:
        token = _token(admin_client, "agent-sync2", ["read", "write"])
        resp = admin_client.post(
            "/accounts", json={"name": "Wallet", "type": "cash", "path": "assets.wallet"}
        )
        assert resp.status_code == 201, resp.text
        (answer,) = _mcp_call(
            live_server.url, token, [("trigger_sync", {"account": "assets.wallet"})]
        )
        assert "error" in answer
        assert "assets.wallet" in answer["error"] and "no bank connection" in answer["error"]


class TestTwoSyncsAtOnce:
    """Two syncs of one connection at the same moment (#1203 item 7), on the
    real test Postgres, each in its own session and thread. Measured
    2026-12-07: both end without an error and the ledger holds each bank
    row once, whether the first holds its fetch open while the second
    imports and commits, or both imports run together. So nothing guards
    against it (no lock; decision 237, §13)."""

    @pytest.fixture
    def rows(self, bridge: StubBridge) -> None:
        bridge.rows = [
            _row(3, "-12.50", "Synthetic Coffee"),
            _row(2, "-40.00", "Synthetic Grocer"),
            {**_row(0, "-7.25", "Synthetic Bakery"), "pending": True},
        ]

    def _run_two(
        self, connection_id: str, hold: Callable[[], None]
    ) -> tuple[list[BaseException], list[service.SyncOutcome]]:
        from purser.db import get_sessionmaker

        errors: list[BaseException] = []
        outcomes: list[service.SyncOutcome] = []

        def sync() -> None:
            try:
                with get_sessionmaker()() as session:
                    outcomes.extend(
                        service.sync_connections(
                            session, [uuid.UUID(connection_id)], actor_token_id=None
                        )
                    )
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=sync) for _ in range(2)]
        for thread in threads:
            thread.start()
        hold()
        for thread in threads:
            thread.join(60)
            assert not thread.is_alive()
        return errors, outcomes

    def _wrap_fetch(
        self, bridge: StubBridge, monkeypatch: pytest.MonkeyPatch, wait: Callable[[], None]
    ) -> None:
        real_fetch = bridge.fetch

        def fetch(access_url: str, **kwargs: Any) -> dict[str, Any]:
            answer = real_fetch(access_url, **kwargs)
            wait()
            return answer

        monkeypatch.setattr(simplefin, "fetch_accounts", fetch)

    def _assert_clean(
        self,
        errors: list[BaseException],
        outcomes: list[service.SyncOutcome],
        engine: Engine,
    ) -> None:
        assert errors == []
        assert [o.error for o in outcomes] == [None, None]
        rows = _imported_rows(engine)
        assert len(rows) == 3 and len({h for h, _ in rows}) == 3
        assert sorted(o.result["imported"] for o in outcomes if o.result) == [0, 3]

    def test_one_holds_its_fetch_open_while_the_other_commits(
        self,
        connected: str,
        bridge: StubBridge,
        rows: None,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release = threading.Event()
        first = threading.Lock()
        second_fetched = threading.Event()

        def wait() -> None:
            if first.acquire(blocking=False):  # the first fetch only: held open
                assert release.wait(30)
            else:
                second_fetched.set()

        self._wrap_fetch(bridge, monkeypatch, wait)

        def hold() -> None:
            # The second fetched; give its import and commit time to land.
            assert second_fetched.wait(30)
            for _ in range(300):
                if _imported_rows(migrated_engine):
                    break
                threading.Event().wait(0.1)
            release.set()

        errors, outcomes = self._run_two(connected, hold)
        self._assert_clean(errors, outcomes, migrated_engine)

    def test_both_imports_run_together(
        self,
        connected: str,
        bridge: StubBridge,
        rows: None,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        barrier = threading.Barrier(2)

        def wait() -> None:
            barrier.wait(30)  # both fetched: the imports start together

        self._wrap_fetch(bridge, monkeypatch, wait)
        errors, outcomes = self._run_two(connected, lambda: None)
        self._assert_clean(errors, outcomes, migrated_engine)


@pytest.mark.usefixtures("plaid_enabled")
class TestPlaid:
    """The same routes with a Plaid link: nothing in the routine, the routes
    or the tool names a provider."""

    @pytest.fixture
    def link(
        self, admin_client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[tuple[str, dict[str, str]]]:
        from purser.models import Connection
        from tests.test_feed_plaid_sync import map_both, new_link, set_keys

        fake.clear_plaid(db_session)
        db_session.execute(text("UPDATE connections SET status = 'disabled'"))
        db_session.commit()
        set_keys(db_session)
        fake.FakePlaid().standard().install(monkeypatch)
        connection = new_link(db_session)
        service.sync_connection(db_session, connection_id=connection.id, actor_token_id=None)
        db_session.commit()
        accounts = map_both(db_session, connection)
        paths = {external: str(a.id) for external, a in accounts.items()}
        yield str(connection.id), paths
        fake.clear_plaid(db_session)
        assert db_session.get(Connection, connection.id) is not None

    def test_one_connection_every_connection_and_the_health(
        self, admin_client: TestClient, link: tuple[str, dict[str, str]]
    ) -> None:
        connection_id, ids = link
        one = admin_client.post(f"/connections/{connection_id}/sync")
        assert one.status_code == 200, one.text
        accounts = {a["account_id"]: a for a in one.json()["accounts"]}
        assert set(accounts) == set(ids.values())
        assert all(a["balance_date"] is not None for a in accounts.values())
        assert all(a["imported"] == 0 for a in accounts.values())

        every = admin_client.post("/connections/sync")
        assert every.status_code == 200, every.text
        (entry,) = every.json()
        assert (entry["connection_id"], entry["provider"], entry["ok"]) == (
            connection_id,
            "plaid",
            True,
        )
        assert {a["account_id"] for a in entry["accounts"]} == set(ids.values())

        (health,) = [h for h in admin_client.get("/connections").json() if h["id"] == connection_id]
        assert health["one_login"] is True
        assert health["next_fetch_at"] is None
