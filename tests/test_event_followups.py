"""MCP Events follow-ups from the reviews of #730 and #741 (issue #735):

1. a decryption failure does not end subscriptions for good (a key rotation
   the worker has not caught up with; a row this process cannot read yet);
2. retention: ended subscriptions and finished deliveries are pruned, and
   nothing a replay, a lease or an undelivered event needs is;
3. a database error for one subscription stays with that subscription;
4. a webhook delivery writes the audit call row a poll does, once;
5. the admin webhooks hold no transaction across their HTTP calls;
6. a slow receiver over a whole cycle, and a replay over delivered rows;
7. an unbuildable event never rewrites a delivered row;

and the request deadline covering a name lookup that hangs.
"""

import asyncio
import json
import os
import socket
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError

import purser.config
import purser.db
from purser import event_subscriptions as service
from purser import webhooks
from purser.mcp import events as mcp_events
from purser.models import AuditLog
from tests.conftest import TEST_ENCRYPTION_KEY
from tests.event_receiver import Receiver, new_secret
from tests.test_event_subscriptions import (
    ORIGIN,
    URL,
    _allow,
    _error,
    _poll,
    _spend,
    _subscribe,
    _token,
    world,  # noqa: F401 - fixture
)
from tests.test_webhooks import Receiver as AdminReceiver
from tests.test_webhooks import _patch_http

ADMIN_URL = "https://admin-hook.example.com/purser"


@pytest.fixture
def agent(world: TestClient, monkeypatch: pytest.MonkeyPatch) -> tuple[service.Caller, Receiver]:  # noqa: F811
    caller = _token(world)
    receiver = Receiver(new_secret())
    receiver.install(monkeypatch)
    _allow(world, ORIGIN)
    return caller, receiver


@pytest.fixture
def admin_hook(world: TestClient, monkeypatch: pytest.MonkeyPatch) -> AdminReceiver:  # noqa: F811
    """An admin webhook on every event, answering 200."""
    receiver = AdminReceiver()
    resp = world.post("/webhooks", json={"url": ADMIN_URL, "event_types": ["*"]})
    assert resp.status_code == 201, resp.text
    _patch_http(monkeypatch, receiver.transport())
    return receiver


@pytest.fixture
def restore_key() -> Iterator[None]:
    """Tests that swap PURSER_ENCRYPTION_KEY always get the suite's key back."""
    yield
    _use_key(TEST_ENCRYPTION_KEY)


def _use_key(value: str) -> None:
    os.environ["PURSER_ENCRYPTION_KEY"] = value
    purser.config.get_settings.cache_clear()


def _cycle() -> dict[str, int]:
    """One delivery cycle the way the worker's job runs it: its own session."""
    with purser.db.get_sessionmaker()() as session:
        return webhooks.run_cycle(session)


def _backlog() -> None:
    """Fan out what is waiting now, without delivering it."""
    with purser.db.get_sessionmaker()() as session:
        service.fan_out(session)
        session.commit()


def _subscriptions(engine: Engine) -> list[tuple[str, str | None]]:
    """(status, end_reason) per subscription, oldest first, read as columns
    (no decryption)."""
    with engine.connect() as conn:
        return [
            (row.status, row.end_reason)
            for row in conn.execute(
                text("SELECT status, end_reason FROM event_subscriptions ORDER BY created_at, id")
            )
        ]


def _deliveries(engine: Engine) -> list[tuple[str, int]]:
    with engine.connect() as conn:
        return [
            (row.status, row.attempts)
            for row in conn.execute(
                text(
                    "SELECT d.status, d.attempts FROM webhook_deliveries d"
                    " JOIN events e ON e.id = d.event_id"
                    " WHERE d.event_subscription_id IS NOT NULL"
                    " ORDER BY e.at, e.id, d.created_at, d.id"
                )
            )
        ]


def _admin_deliveries(engine: Engine) -> list[tuple[str, int]]:
    with engine.connect() as conn:
        return [
            (row.status, row.attempts)
            for row in conn.execute(
                text(
                    "SELECT d.status, d.attempts FROM webhook_deliveries d"
                    " JOIN events e ON e.id = d.event_id"
                    " WHERE d.subscription_id IS NOT NULL ORDER BY e.at, e.id"
                )
            )
        ]


def _due_now(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_deliveries SET next_attempt_at = now() WHERE status = 'pending'")
        )


def _transactions(receiver: Receiver) -> list[str]:
    return [body["data"]["transaction_id"] for body in receiver.bodies()]


def _actions(engine: Engine, prefix: str) -> list[str]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT action FROM audit_log WHERE action LIKE :p ORDER BY at, id"),
                {"p": f"{prefix}%"},
            ).scalars()
        )


ENCRYPTED = ("arguments_enc", "url_enc", "secret_enc")


def _lock_away(
    engine: Engine, handle: str, columns: tuple[str, ...] = ENCRYPTED
) -> dict[str, bytes]:
    """Put a subscription's stored values under a key this process lacks (what
    a row written by a process that already has the next key looks like to
    one that does not). Returns the originals for ``_give_back``."""
    other = Fernet(Fernet.generate_key())
    with engine.begin() as conn:
        row = conn.execute(
            text(f"SELECT {', '.join(columns)} FROM event_subscriptions WHERE handle = :h"),
            {"h": handle},
        ).one()
        originals = {column: bytes(getattr(row, column)) for column in columns}
        for column in columns:
            conn.execute(
                text(f"UPDATE event_subscriptions SET {column} = :v WHERE handle = :h"),
                {"v": other.encrypt(b"under another key"), "h": handle},
            )
    return originals


def _give_back(engine: Engine, handle: str, originals: dict[str, bytes]) -> None:
    with engine.begin() as conn:
        for column, value in originals.items():
            conn.execute(
                text(f"UPDATE event_subscriptions SET {column} = :v WHERE handle = :h"),
                {"v": value, "h": handle},
            )


def _unreadable_since(engine: Engine, handle: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT unreadable_since FROM event_subscriptions WHERE handle = :h"),
            {"h": handle},
        ).scalar_one()


def _age_the_mark(engine: Engine, interval: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE event_subscriptions SET unreadable_since ="
                f" unreadable_since - interval '{interval}' WHERE unreadable_since IS NOT NULL"
            )
        )


# -- 1. a decryption failure is retried, not final -----------------------------


class TestDecryptionFailure:
    def test_a_rotation_the_worker_has_not_caught_up_with_ends_nothing(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        restore_key: None,
        migrated_engine: Engine,
    ) -> None:
        """`rotate-key` ran while the worker still holds only the old key:
        from the worker's side, every stored value is under a key it lacks.
        Its cycles must end nothing; once it has the key, delivery resumes
        and the event that waited arrives."""
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _subscribe(caller, receiver.secrets[0], arguments={"account": "assets"})
        tx = _spend(world, "-5.00")
        _use_key(Fernet.generate_key().decode())
        for _ in range(3):
            _cycle()
        assert _subscriptions(migrated_engine) == [("active", None), ("active", None)]
        _use_key(TEST_ENCRYPTION_KEY)  # the worker restarts with the key
        _cycle()
        assert _subscriptions(migrated_engine) == [("active", None), ("active", None)]
        assert _transactions(receiver) == [tx, tx]  # one per subscription, none lost


# -- 3. a database error stays with its subscription ---------------------------


def _failing(engine: Engine) -> dict[str, str]:
    """handle -> last_error for the subscriptions that have one, checking
    that ``failed_since`` is set with it."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT handle, last_error, failed_since FROM event_subscriptions"
                " WHERE last_error IS NOT NULL OR failed_since IS NOT NULL"
            )
        ).all()
    assert all(row.failed_since is not None and row.last_error for row in rows)
    return {row.handle: row.last_error for row in rows}


def _poison_sql(session: Any) -> None:
    session.execute(text("SELECT 1 / 0"))  # a DataError: a DBAPIError


class TestDatabaseErrorIsolation:
    def test_a_database_error_in_one_fan_out_does_not_stall_the_others(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        other = _token(world)
        broken = _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "1"})
        healthy = _subscribe(other, receiver.secrets[0])
        real = service.Subscription.matches

        def matches(self: service.Subscription, session: Any, event: Any) -> Any:
            if self.arguments.get("min_amount") == "1":
                _poison_sql(session)
            return real(self, session, event)

        monkeypatch.setattr(service.Subscription, "matches", matches)
        first = _spend(world, "-5.00")
        _cycle()
        second = _spend(world, "-6.00")
        _cycle()
        # The healthy subscription got both, each cycle, whatever the other did.
        assert _transactions(receiver) == [first, second]
        assert {r.headers["x-mcp-subscription-id"] for r in receiver.requests[-2:]} == {
            healthy["id"]
        }
        # The stalled one says so, to the admin and to the agent, and the
        # healthy one does not. One audit row for the two failing cycles.
        assert _failing(migrated_engine) == {broken["id"]: "internal_error"}
        listed = {r["handle"]: r["last_error"] for r in world.get("/events/subscriptions").json()}
        assert listed == {broken["id"]: "internal_error", healthy["id"]: None}
        renewed = _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "1"})
        assert renewed["deliveryStatus"]["lastError"] == "internal_error"
        assert renewed["deliveryStatus"]["failedSince"] is not None
        assert _actions(migrated_engine, "event_subscription.internal_error") == [
            "event_subscription.internal_error"
        ]
        assert _subscriptions(migrated_engine) == [("active", None), ("active", None)]
        # The broken one is still there and lost nothing: once its error
        # clears, it gets both events and the fault is taken off the row.
        monkeypatch.setattr(service.Subscription, "matches", real)
        _cycle()
        assert sorted(_transactions(receiver)) == sorted([first, second, first, second])
        assert _failing(migrated_engine) == {}

    def test_a_database_error_judging_one_subscription_does_not_stall_the_sweep(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        broken = _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "1"})
        lapsed = _subscribe(caller, receiver.secrets[0])
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE event_subscriptions SET expires_at = now() - interval '1 minute'"
                    " WHERE handle = :h"
                ),
                {"h": lapsed["id"]},
            )
        real = service._ending

        def ending(session: Any, sub: Any, now: Any, allowed: Any) -> Any:
            if sub.handle == broken["id"]:
                _poison_sql(session)
            return real(session, sub, now, allowed)

        monkeypatch.setattr(service, "_ending", ending)
        _cycle()
        _cycle()
        # The lapsed lease ended although judging its neighbour failed. The
        # neighbour was not ended; its row says it is not being served, and
        # the fan-out that went fine in the same passes did not take that off
        # (one audit row, not one per cycle).
        assert _subscriptions(migrated_engine) == [("active", None), ("ended", "expired")]
        assert _failing(migrated_engine) == {broken["id"]: "internal_error"}
        assert _actions(migrated_engine, "event_subscription.internal_error") == [
            "event_subscription.internal_error"
        ]
        monkeypatch.setattr(service, "_ending", real)
        _cycle()
        assert _failing(migrated_engine) == {}

    def test_no_terminated_notice_for_an_ending_that_did_not_hold(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """The sweep ends a subscription of a revoked token, but releasing
        its savepoint fails: the subscription is still live, so its receiver
        must not be told it ended. The next cycle ends it and tells it once."""
        from purser.models import WebhookDelivery

        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        assert world.delete(f"/tokens/{caller.token_id}").status_code == 200
        receiver.requests.clear()
        real = service.end

        def end_then_fail_the_release(session: Any, sub: Any, **kwargs: Any) -> None:
            real(session, sub, **kwargs)
            session.add(WebhookDelivery())  # violates its constraints at the flush

        monkeypatch.setattr(service, "end", end_then_fail_the_release)
        _cycle()
        assert _subscriptions(migrated_engine) == [("active", None)]
        assert receiver.bodies("terminated") == []
        monkeypatch.setattr(service, "end", real)
        _cycle()
        assert _subscriptions(migrated_engine) == [("ended", "revoked")]
        assert len(receiver.bodies("terminated")) == 1


def test_a_lost_connection_is_not_contained() -> None:
    """Only an error that stayed in its savepoint is one subscription's:
    with the connection gone the whole step fails and the next cycle retries."""

    class _Session:
        is_active = True

    lost = DBAPIError("SELECT 1", {}, Exception("gone"), connection_invalidated=True)
    alive = DBAPIError("SELECT 1", {}, Exception("bad row"))
    assert service._contained(_Session(), alive) is True  # type: ignore[arg-type]
    assert service._contained(_Session(), lost) is False  # type: ignore[arg-type]
    _Session.is_active = False
    assert service._contained(_Session(), alive) is False  # type: ignore[arg-type]


# -- 1, continued: a row this process cannot read ------------------------------


class TestUnreadableRow:
    def test_deliveries_already_waiting_are_not_spent_while_the_key_is_wrong(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        restore_key: None,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        receiver.status = 503
        tx = _spend(world, "-5.00")
        _cycle()
        assert _deliveries(migrated_engine) == [("pending", 1)]
        receiver.status = 200
        _use_key(Fernet.generate_key().decode())
        for _ in range(service.MAX_ATTEMPTS + 1):  # more cycles than a delivery has attempts
            _due_now(migrated_engine)
            _cycle()
        assert _deliveries(migrated_engine) == [("pending", 1)]  # untouched
        assert _unreadable_since(migrated_engine, _handle(migrated_engine)) is None
        _use_key(TEST_ENCRYPTION_KEY)
        _cycle()
        assert _deliveries(migrated_engine) == [("delivered", 2)]
        assert _transactions(receiver)[-1] == tx

    @pytest.mark.parametrize("column", ENCRYPTED)
    def test_it_is_held_and_resumes_when_it_reads_again(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
        column: str,
    ) -> None:
        """A row under a key this process lacks, while its own key matches the
        database: held and retried, nothing sent or spent, and the other
        subscription unaffected. When it reads again, nothing was lost."""
        caller, receiver = agent
        held = _subscribe(caller, receiver.secrets[0], arguments={"account": "assets"})["id"]
        healthy = _subscribe(caller, receiver.secrets[0])["id"]
        first = _spend(world, "-5.00")
        _backlog()  # one delivery waiting for each
        originals = _lock_away(migrated_engine, held, (column,))
        second = _spend(world, "-6.00")
        _cycle()
        _cycle()
        assert _subscriptions(migrated_engine) == [("active", None), ("active", None)]
        assert _unreadable_since(migrated_engine, held) is not None
        assert _unreadable_since(migrated_engine, healthy) is None
        # Marked once, however many cycles.
        assert _actions(migrated_engine, "event_subscription.unreadable") == [
            "event_subscription.unreadable"
        ]
        assert Counter(handle for handle, _ in _pairs(receiver)) == {healthy: 2}
        with migrated_engine.connect() as conn:
            waiting = conn.execute(
                text(
                    "SELECT d.status, d.attempts FROM webhook_deliveries d"
                    " JOIN event_subscriptions s ON s.id = d.event_subscription_id"
                    " WHERE s.handle = :h"
                ),
                {"h": held},
            ).all()
        assert [tuple(row) for row in waiting] == [("pending", 0)]  # not spent, not failed
        _give_back(migrated_engine, held, originals)
        _cycle()
        assert _unreadable_since(migrated_engine, held) is None
        assert _actions(migrated_engine, "event_subscription.readable") == [
            "event_subscription.readable"
        ]
        mine = [
            json.loads(r.content)["data"]["transaction_id"]
            for r in receiver.requests
            if r.headers["x-mcp-subscription-id"] == held and "type" not in json.loads(r.content)
        ]
        assert mine == [first, second]  # both, in order: delayed, never lost

    def test_it_ends_as_faulted_only_after_the_grace(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        gone = _subscribe(caller, receiver.secrets[0], arguments={"account": "assets"})["id"]
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-5.00")
        _backlog()
        _lock_away(migrated_engine, gone)
        _cycle()
        _age_the_mark(migrated_engine, "23 hours")
        _cycle()
        assert _subscriptions(migrated_engine) == [("active", None), ("active", None)]
        _age_the_mark(migrated_engine, "2 hours")  # 25 hours unreadable now
        _cycle()
        assert _subscriptions(migrated_engine) == [("ended", "faulted"), ("active", None)]
        assert sorted(_deliveries(migrated_engine)) == [("delivered", 1), ("failed", 0)]
        assert _actions(migrated_engine, "event_subscription.end") == ["event_subscription.end"]
        # A row that never reads is not retried for ever: the next cycles
        # leave it alone.
        _cycle()
        assert _actions(migrated_engine, "event_subscription.") == [
            "event_subscription.create",
            "event_subscription.create",
            "event_subscription.unreadable",
            "event_subscription.end",
        ]

    def test_nothing_ends_past_the_grace_while_the_process_key_is_wrong(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        restore_key: None,
        migrated_engine: Engine,
    ) -> None:
        """The grace runs out during a rotation the worker missed: the fault
        is the process's key, so even a long-marked row is kept."""
        caller, receiver = agent
        handle = _subscribe(caller, receiver.secrets[0])["id"]
        originals = _lock_away(migrated_engine, handle)
        _cycle()
        _age_the_mark(migrated_engine, "30 hours")
        _give_back(migrated_engine, handle, originals)  # the row is fine again ...
        _use_key(Fernet.generate_key().decode())  # ... but this process's key is not
        _cycle()
        assert _subscriptions(migrated_engine) == [("active", None)]
        _use_key(TEST_ENCRYPTION_KEY)
        tx = _spend(world, "-5.00")
        _cycle()
        assert _unreadable_since(migrated_engine, handle) is None
        assert _transactions(receiver) == [tx]

    def test_an_admin_can_end_a_held_subscription(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        handle = _subscribe(caller, receiver.secrets[0])["id"]
        _lock_away(migrated_engine, handle)
        _cycle()
        (row,) = world.get("/events/subscriptions").json()  # it still lists
        receiver.requests.clear()
        assert world.delete(f"/events/subscriptions/{row['id']}").json() == {"status": "ended"}
        assert _subscriptions(migrated_engine) == [("ended", "removed")]
        assert receiver.requests == []  # no notice: its URL and secret are unreadable
        assert world.delete(f"/events/subscriptions/{row['id']}").status_code == 404

    def test_an_event_that_does_not_decrypt_is_abandoned_not_retried_for_ever(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        """The key matches the database and the subscription reads: the
        event itself is unreadable. Its delivery counts failed attempts, and
        the next event is not held up; it is abandoned once it has been
        unreadable for a day and tried MAX_ATTEMPTS times (#757: the bound a
        subscription row gets, so a rotation step that restarted one process
        first loses nothing)."""
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-5.00")
        _backlog()
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE events SET payload_enc = :v WHERE id IN"
                    " (SELECT event_id FROM webhook_deliveries)"
                ),
                {"v": Fernet(Fernet.generate_key()).encrypt(b"{}")},
            )
        fine = _spend(world, "-6.00")
        _cycle()
        assert _deliveries(migrated_engine) == [("pending", 1), ("delivered", 1)]
        for _ in range(service.MAX_ATTEMPTS - 1):
            _due_now(migrated_engine)
            _cycle()
        assert _deliveries(migrated_engine) == [
            ("pending", service.MAX_ATTEMPTS),
            ("delivered", 1),
        ]
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE webhook_deliveries"
                    " SET unreadable_since = unreadable_since - interval '25 hours'"
                    " WHERE unreadable_since IS NOT NULL"
                )
            )
        _due_now(migrated_engine)
        _cycle()
        assert _deliveries(migrated_engine) == [
            ("failed", service.MAX_ATTEMPTS + 1),
            ("delivered", 1),
        ]
        assert _transactions(receiver) == [fine]
        assert _subscriptions(migrated_engine) == [("active", None)]


def _handle(engine: Engine) -> str:
    with engine.connect() as conn:
        return str(conn.execute(text("SELECT handle FROM event_subscriptions")).scalar_one())


# -- 7. an unbuildable event never rewrites a delivered row --------------------


def test_an_unbuildable_event_on_replay_leaves_the_delivered_row(
    world: TestClient,  # noqa: F811
    agent: tuple[service.Caller, Receiver],
    monkeypatch: pytest.MonkeyPatch,
    migrated_engine: Engine,
) -> None:
    caller, receiver = agent
    start = _poll(caller, None)["cursor"]
    _subscribe(caller, receiver.secrets[0])
    tx = _spend(world, "-5.00")
    _cycle()
    assert _deliveries(migrated_engine) == [("delivered", 1)]
    _unsubscribe(caller)
    _subscribe(caller, receiver.secrets[0], cursor=start)  # a replay over that row
    real = service.Subscription.matches

    def matches(self: service.Subscription, session: Any, event: Any) -> Any:
        if str(event.entity_id) == tx:
            raise ValueError("unbuildable")
        return real(self, session, event)

    monkeypatch.setattr(service.Subscription, "matches", matches)
    _cycle()
    # Passed, and the record of the real delivery stands.
    assert _deliveries(migrated_engine) == [("delivered", 1)]
    assert _transactions(receiver) == [tx]


def _unsubscribe(caller: service.Caller, arguments: dict[str, Any] | None = None) -> None:
    with purser.db.get_sessionmaker()() as session:
        service.unsubscribe(
            session,
            caller,
            name="transaction.posted",
            arguments=arguments or {},
            delivery={"url": URL},
        )
        session.commit()


# -- 6. a replay over rows already delivered; a slow receiver over a cycle -----


def test_a_replay_over_rows_already_delivered_sends_them_again(
    world: TestClient,  # noqa: F811
    agent: tuple[service.Caller, Receiver],
    migrated_engine: Engine,
) -> None:
    """A resubscribe with an older cursor replays events whose delivery rows
    an earlier lease left ``delivered``: each is sent again, once, in order,
    on the same row, and the cursor it carries ends past them all."""
    caller, receiver = agent
    start = _poll(caller, None)["cursor"]
    _subscribe(caller, receiver.secrets[0])
    ids = [_spend(world, f"-{i + 1}.00") for i in range(3)]
    _cycle()
    assert _transactions(receiver) == ids
    assert _deliveries(migrated_engine) == [("delivered", 1)] * 3
    _unsubscribe(caller)
    receiver.requests.clear()
    again = _subscribe(caller, receiver.secrets[0], cursor=start)
    assert again["truncated"] is False
    later = _spend(world, "-9.00")
    assert _cycle()["deliveries_created"] == 4
    assert _transactions(receiver) == [*ids, later]
    assert _deliveries(migrated_engine) == [("delivered", 1)] * 4  # reset, not duplicated
    # The cursor a delivery carries never passes that delivery's own event
    # (it was still waiting when sent): resuming from the last one serves it
    # again and nothing before it. The cursor a renewal returns is past all.
    resumed = _poll(caller, receiver.bodies()[-1]["cursor"])
    assert [e["data"]["transaction_id"] for e in resumed["events"]] == [later]
    renewed = _subscribe(caller, receiver.secrets[0])
    assert _poll(caller, renewed["cursor"])["events"] == []
    assert _cycle()["delivered"] == 0  # and nothing is sent a third time


def _slow(
    monkeypatch: pytest.MonkeyPatch, receiver: Receiver, delay: Callable[[httpx.Request], float]
) -> None:
    """The receiver answers each request only after ``delay(request)`` seconds."""

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(delay(request))
        return receiver.handler(request)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        service,
        "http_client",
        lambda: httpx.AsyncClient(transport=transport, follow_redirects=False),
    )


def _pairs(receiver: Receiver) -> Counter[tuple[str, str]]:
    return Counter(
        (r.headers["x-mcp-subscription-id"], json.loads(r.content)["data"]["transaction_id"])
        for r in receiver.requests
        if "type" not in json.loads(r.content)
    )


class TestSlowReceiverOverACycle:
    def test_a_receiver_that_answers_slowly_gets_its_budget_and_no_more(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """Every answer takes a while. A cycle sends the admin webhooks, then
        agent deliveries until its time budget is spent, shared between the
        tokens; what did not fit waits untouched and the next cycles deliver
        it: every event to every subscription exactly once."""
        caller, receiver = agent
        other = _token(world)
        mine = _subscribe(caller, receiver.secrets[0])["id"]
        theirs = _subscribe(other, receiver.secrets[0])["id"]
        ids = [_spend(world, f"-{i + 1}.00") for i in range(5)]
        _slow(monkeypatch, receiver, lambda request: 0.3)
        monkeypatch.setattr(service, "MCP_BUDGET_SECONDS", 0.75)
        started = time.monotonic()
        stats = _cycle()
        elapsed = time.monotonic() - started
        sent = sum(_pairs(receiver).values())
        assert 1 <= sent < 10  # the budget stopped it; it did not send all ten
        assert elapsed < 0.75 + 0.3 * 2 + 5  # budget, the request in flight, slack for a loaded box
        assert _admin_deliveries(migrated_engine) == [("delivered", 1)] * 5  # never held up
        assert stats["delivered"] == 5 + sent
        got = Counter(handle for handle, _ in _pairs(receiver))
        assert abs(got[mine] - got[theirs]) <= 1  # in turn, not one token first
        rows = Counter(_deliveries(migrated_engine))
        assert rows == {("delivered", 1): sent, ("pending", 0): 10 - sent}
        for _ in range(10):
            if sum(_pairs(receiver).values()) == 10:
                break
            _cycle()
        assert _pairs(receiver) == Counter((h, tx) for h in (mine, theirs) for tx in ids)
        assert len(admin_hook.received) == 5  # sent once

    def test_a_receiver_that_never_answers_in_time_costs_one_deadline_a_cycle(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """One token's receiver hangs past the request deadline. A whole
        cycle spends one deadline on it, delivers the other token's events
        and the admin webhooks, and leaves the hanging token's other
        deliveries untouched; once the receiver answers, all of it arrives."""
        sleeper, receiver = agent
        awake = _token(world)
        dark = _subscribe(sleeper, receiver.secrets[0])["id"]
        dark_too = _subscribe(sleeper, receiver.secrets[0], arguments={"account": "assets"})["id"]
        lit = _subscribe(awake, receiver.secrets[0])["id"]
        ids = [_spend(world, f"-{i + 1}.00") for i in range(3)]
        hanging = {dark, dark_too}
        _slow(
            monkeypatch,
            receiver,
            lambda request: 30.0 if request.headers["x-mcp-subscription-id"] in hanging else 0.0,
        )
        monkeypatch.setattr(service, "REQUEST_DEADLINE_SECONDS", 1.0)
        started = time.monotonic()
        stats = _cycle()
        elapsed = time.monotonic() - started
        assert elapsed < 15  # one 1 s deadline, not six, and never the 30 s
        assert _admin_deliveries(migrated_engine) == [("delivered", 1)] * 3
        assert (stats["delivered"], stats["retried"], stats["failed"]) == (3 + 3, 1, 0)
        assert _pairs(receiver) == Counter((lit, tx) for tx in ids)
        with migrated_engine.connect() as conn:
            attempts = sorted(
                conn.execute(
                    text(
                        "SELECT d.attempts FROM webhook_deliveries d"
                        " JOIN event_subscriptions s ON s.id = d.event_subscription_id"
                        " WHERE s.token_id = :t"
                    ),
                    {"t": sleeper.token_id},
                ).scalars()
            )
        assert attempts == [0, 0, 0, 0, 0, 1]
        hanging.clear()  # the receiver is back
        _due_now(migrated_engine)
        _cycle()
        assert _pairs(receiver) == Counter((h, tx) for h in (dark, dark_too, lit) for tx in ids)


def test_the_request_deadline_covers_a_resolver_that_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A name lookup runs in a thread nothing can cancel. The request still
    fails as a timeout at its deadline, instead of waiting for the lookup."""
    release = threading.Event()

    def hanging(*args: Any, **kwargs: Any) -> Any:
        release.wait(30)
        raise socket.gaierror("no answer")

    monkeypatch.setattr(socket, "getaddrinfo", hanging)
    monkeypatch.setattr(service, "REQUEST_DEADLINE_SECONDS", 0.5)
    started = time.monotonic()
    try:
        with pytest.raises(service.CallbackFailure) as caught:
            service.post(
                "https://resolver-hangs.example.com/hook",
                handle="sub_test",
                keys=[b"k" * 32],
                message_id="msg_test",
                payload={"type": "verification", "challenge": "c"},
            )
        elapsed = time.monotonic() - started
    finally:
        release.set()  # let the lookup's thread end
    assert caught.value.reason == "timeout"
    assert elapsed < 10  # the 0.5 s deadline, never the 30 s lookup


# -- 4. audit parity -------------------------------------------------------------


def _call_rows(action: str) -> list[AuditLog]:
    with purser.db.get_sessionmaker()() as session:
        return list(
            session.execute(
                select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.at)
            ).scalars()
        )


def _receipts(engine: Engine, row: AuditLog) -> list[str]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text("SELECT state FROM audit_receipts WHERE event_id = :id"), {"id": row.id}
            ).scalars()
        )


class TestAuditParity:
    @pytest.mark.parametrize("withhold", [[], ["amount"]])
    def test_a_delivery_writes_the_call_row_a_poll_of_the_same_event_does(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
        withhold: list[str],
    ) -> None:
        caller, receiver = agent
        arguments = {"withhold": withhold} if withhold else {}
        start = _poll(caller, None, arguments=arguments)["cursor"]
        sub = _subscribe(caller, receiver.secrets[0], arguments=arguments)
        _spend(world, "-42.50")
        _cycle()
        polled = _poll(caller, start, arguments=arguments)
        assert len(polled["events"]) == 1
        mcp_events._record_poll(caller, "transaction.posted", polled)
        (delivered,) = _call_rows("mcp.events/deliver")
        (poll,) = _call_rows("mcp.events/poll")
        same = (
            "actor_token_id",
            "kind",
            "entity_type",
            "entity_id",
            "channel",
            "outcome",
            "actor_kind",
            "integration_id",
            "privacy_requested",
            "identifiable",
            "data_types",
            "account_ids",
            "disclosed",
        )
        assert {k: getattr(delivered, k) for k in same} == {k: getattr(poll, k) for k in same}
        assert delivered.actor_token_id == caller.token_id and delivered.kind == "read"
        assert delivered.outcome == "shared" and delivered.channel == "mcp"
        assert delivered.identifiable == ([] if withhold else ["amount"])
        assert delivered.privacy_requested == withhold
        assert delivered.detail is not None and poll.detail is not None
        for key in ("event", "ok", "rows", "privacy", "identity"):
            assert delivered.detail[key] == poll.detail[key], key
        assert delivered.detail["method"] == "events/deliver"
        assert delivered.detail["subscription"] == sub["id"]
        assert delivered.detail["attempts"] == 1
        # The receiver's 2xx is the completion evidence.
        assert _receipts(migrated_engine, delivered) == ["returned"]
        assert URL not in json.dumps(delivered.detail)  # never the callback URL
        assert receiver.secrets[0] not in json.dumps(delivered.detail)

    def test_retries_write_one_row_and_a_delivery_never_accepted_writes_none(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        receiver.status = 503
        _spend(world, "-5.00")
        _cycle()
        _due_now(migrated_engine)
        _cycle()
        assert _deliveries(migrated_engine) == [("pending", 2)]
        assert _call_rows("mcp.events/deliver") == []  # no row per attempt
        receiver.status = 200
        _due_now(migrated_engine)
        _cycle()
        (row,) = _call_rows("mcp.events/deliver")
        assert row.detail is not None and row.detail["attempts"] == 3
        _cycle()
        assert len(_call_rows("mcp.events/deliver")) == 1  # and never a second
        receiver.status = 410  # final: abandoned without ever being accepted
        _spend(world, "-6.00")
        _cycle()
        assert _deliveries(migrated_engine) == [("delivered", 3), ("failed", 1)]
        assert len(_call_rows("mcp.events/deliver")) == 1

    def test_an_audit_row_that_cannot_be_written_does_not_undo_the_delivery(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        from purser import audit

        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-5.00")

        def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("audit down")

        monkeypatch.setattr(audit, "add_call", broken)
        before = audit.capture_health()["failures"]
        _cycle()
        assert _deliveries(migrated_engine) == [("delivered", 1)]  # sent once, recorded as sent
        assert audit.capture_health()["failures"] == before + 1
        _cycle()
        assert len(receiver.bodies()) == 1


# -- 5. the admin webhooks hold no transaction across their requests -----------


def _open_transactions(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND pid <> pg_backend_pid() AND xact_start IS NOT NULL"
                )
            ).scalar_one()
        )


class TestAdminPassHoldsNoTransaction:
    def _hook(self, world: TestClient, monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:  # noqa: F811
        resp = world.post("/webhooks", json={"url": ADMIN_URL, "event_types": ["*"]})
        assert resp.status_code == 201, resp.text
        _patch_http(monkeypatch, httpx.MockTransport(handler))

    def test_nothing_is_open_while_a_request_is_on_the_wire(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """While the admin pass waits on a receiver, the database has no open
        transaction of its, so the barrier agents' reads stop at is "now" and
        a poll made meanwhile sees every committed event."""
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        seen: list[tuple[int, int]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            polled = _poll(caller, start)  # what an agent polling right now gets
            seen.append((_open_transactions(migrated_engine), len(polled["events"])))
            return httpx.Response(200)

        self._hook(world, monkeypatch, handler)
        for i in range(3):
            _spend(world, f"-{i + 1}.00")
        stats = _cycle()
        assert stats["delivered"] == 3
        assert seen == [(0, 3)] * 3

    def test_each_delivery_commits_on_its_own(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """The pass dies on its second request: the first delivery is already
        recorded, so the next cycle does not send it twice."""

        class Killed(BaseException):
            pass

        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.headers["X-Purser-Delivery"])
            if len(calls) == 2:
                raise Killed
            return httpx.Response(200)

        self._hook(world, monkeypatch, handler)
        for i in range(3):
            _spend(world, f"-{i + 1}.00")
        with pytest.raises(Killed):
            _cycle()
        assert _admin_deliveries(migrated_engine) == [
            ("delivered", 1),
            ("pending", 0),
            ("pending", 0),
        ]
        _cycle()
        assert _admin_deliveries(migrated_engine) == [("delivered", 1)] * 3
        assert Counter(calls) == {calls[0]: 1, calls[1]: 2, calls[3]: 1}

    def test_a_delivery_an_overlapping_cycle_finished_is_left_as_it_recorded_it(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """Another cycle finishes the same delivery while this one's request
        is on the wire: this cycle's answer is not written over the finished
        row."""

        def handler(request: httpx.Request) -> httpx.Response:
            with migrated_engine.begin() as conn:  # the other cycle got there first
                conn.execute(
                    text(
                        "UPDATE webhook_deliveries SET status = 'delivered', attempts = 1,"
                        " response_status = 200 WHERE status = 'pending'"
                    )
                )
            return httpx.Response(500)

        self._hook(world, monkeypatch, handler)
        _spend(world, "-1.00")
        stats = _cycle()
        assert (stats["delivered"], stats["retried"], stats["failed"]) == (0, 0, 0)
        assert _admin_deliveries(migrated_engine) == [("delivered", 1)]

    def test_a_retry_an_overlapping_cycle_recorded_is_counted_beside_this_one(
        self,
        world: TestClient,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        """The other cycle's request failed and it recorded a retry while
        this one's request was on the wire. The row is still waiting, so this
        cycle records its own failed attempt too: two attempts for the two
        requests that were really sent (overlapping cycles can send one
        delivery twice; they never count a request that was not made)."""
        posts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            posts.append(request.headers["X-Purser-Delivery"])
            with migrated_engine.begin() as conn:  # the other cycle's own failed POST
                conn.execute(
                    text(
                        "UPDATE webhook_deliveries SET attempts = attempts + 1,"
                        " response_status = 503, last_attempt_at = now(),"
                        " next_attempt_at = now() + interval '60 seconds'"
                        " WHERE status = 'pending'"
                    )
                )
            return httpx.Response(500)

        self._hook(world, monkeypatch, handler)
        _spend(world, "-1.00")
        stats = _cycle()
        assert (stats["delivered"], stats["retried"], stats["failed"]) == (0, 1, 0)
        assert _admin_deliveries(migrated_engine) == [("pending", 2)]
        assert len(posts) == 1  # this cycle's one request; the other cycle made the second
        with migrated_engine.connect() as conn:
            status, wait = conn.execute(
                text(
                    "SELECT response_status, next_attempt_at - last_attempt_at"
                    " FROM webhook_deliveries"
                )
            ).one()
        # This cycle's answer, and the backoff of a second attempt (4 minutes).
        assert status == 500 and wait.total_seconds() == webhooks.BACKOFF_BASE_SECONDS * 4


# -- 2. retention ----------------------------------------------------------------


def _age_deliveries(engine: Engine, days: int, where: str = "true") -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_deliveries SET"
                f" created_at = created_at - interval '{days} days',"
                f" last_attempt_at = last_attempt_at - interval '{days} days'"
                f" WHERE {where}"
            )
        )


def _age_ended(engine: Engine, days: int, *, verified_days: int | None = None) -> None:
    """Move ended subscriptions' ``ended_at`` (and, by default, when their
    callback was verified) ``days`` into the past."""
    verified = days if verified_days is None else verified_days
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE event_subscriptions SET"
                f" ended_at = ended_at - interval '{days} days',"
                f" verified_at = verified_at - interval '{verified} days'"
                " WHERE status = 'ended'"
            )
        )


class TestRetention:
    def test_default_and_floor(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert purser.config.Settings().delivery_retention_days == 30
        monkeypatch.setenv("PURSER_DELIVERY_RETENTION_DAYS", "7")
        assert purser.config.Settings().delivery_retention_days == 7
        monkeypatch.setenv("PURSER_DELIVERY_RETENTION_DAYS", "6")
        with pytest.raises(ValidationError):
            purser.config.Settings()

    def test_finished_agent_deliveries_go_and_waiting_ones_never_do(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-1.00")
        _cycle()  # delivered
        receiver.status = 410
        _spend(world, "-2.00")
        _cycle()  # failed for good
        receiver.status = 503
        waiting = _spend(world, "-3.00")
        _cycle()  # still waiting (retried)
        _age_deliveries(migrated_engine, 40)  # all three are old now
        receiver.status = 200
        _spend(world, "-4.00")
        _due_now(migrated_engine)
        with migrated_engine.begin() as conn:  # hold the old waiting one back for now
            conn.execute(
                text(
                    "UPDATE webhook_deliveries SET next_attempt_at = now() + interval '1 hour'"
                    " WHERE attempts = 1 AND status = 'pending'"
                )
            )
        _cycle()  # a fresh delivered row
        assert _deliveries(migrated_engine) == [
            ("delivered", 1),
            ("failed", 1),
            ("pending", 1),
            ("delivered", 1),
        ]
        counts = service.prune_expired()
        assert counts == {"agent_deliveries": 2, "admin_deliveries": 0, "subscriptions": 0}
        # The old finished rows went; the old row still waiting and the fresh
        # one stayed.
        assert _deliveries(migrated_engine) == [("pending", 1), ("delivered", 1)]
        assert _actions(migrated_engine, "event_delivery.prune") == ["event_delivery.prune"]
        # The event that was waiting is still delivered.
        _due_now(migrated_engine)
        _cycle()
        assert _transactions(receiver)[-1] == waiting
        # Nothing left to prune writes no audit row.
        assert service.prune_expired() == {
            "agent_deliveries": 0,
            "admin_deliveries": 0,
            "subscriptions": 0,
        }
        assert len(_actions(migrated_engine, "event_delivery.prune")) == 1

    def test_the_setting_decides_the_age(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-1.00")
        _cycle()
        _age_deliveries(migrated_engine, 10)
        assert service.prune_expired()["agent_deliveries"] == 0  # 10 days < the default 30
        monkeypatch.setenv("PURSER_DELIVERY_RETENTION_DAYS", "7")
        purser.config.get_settings.cache_clear()
        try:
            assert service.prune_expired()["agent_deliveries"] == 1
        finally:
            monkeypatch.undo()
            purser.config.get_settings.cache_clear()

    def test_a_replay_still_works_after_its_rows_and_its_subscription_were_pruned(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        """An ended subscription and its delivery rows are pruned; the agent
        comes back with the cursor it kept and gets every event after it."""
        caller, receiver = agent
        start = _poll(caller, None)["cursor"]
        first = _subscribe(caller, receiver.secrets[0])
        ids = [_spend(world, f"-{i + 1}.00") for i in range(3)]
        _cycle()
        assert _transactions(receiver) == ids
        _unsubscribe(caller)
        _age_deliveries(migrated_engine, 40)
        _age_ended(migrated_engine, 40)
        assert service.prune_expired() == {
            "agent_deliveries": 3,
            "admin_deliveries": 0,
            "subscriptions": 1,
        }
        assert _subscriptions(migrated_engine) == [] and _deliveries(migrated_engine) == []
        # Unsubscribing what is gone is NotFound now, like a key never seen.
        assert _error(lambda: _unsubscribe(caller)).code == service.NOT_FOUND
        receiver.requests.clear()
        again = _subscribe(caller, receiver.secrets[0], cursor=start)
        assert again["id"] == first["id"] and again["truncated"] is False
        assert len(receiver.bodies("verification")) == 1  # verified afresh
        _cycle()
        assert _transactions(receiver) == ids  # all three again, in order
        assert _deliveries(migrated_engine) == [("delivered", 1)] * 3

    def test_a_replay_over_a_mix_of_pruned_and_kept_rows(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        start = _poll(caller, None)["cursor"]
        _subscribe(caller, receiver.secrets[0])
        old = _spend(world, "-1.00")
        _cycle()
        _age_deliveries(migrated_engine, 40)
        kept = _spend(world, "-2.00")
        _cycle()
        _unsubscribe(caller)
        assert service.prune_expired()["agent_deliveries"] == 1  # the old row only
        receiver.requests.clear()
        _subscribe(caller, receiver.secrets[0], cursor=start)
        _cycle()
        assert _transactions(receiver) == [old, kept]
        assert _deliveries(migrated_engine) == [("delivered", 1)] * 2

    def test_an_ended_subscription_stays_while_anything_still_needs_it(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _subscribe(caller, receiver.secrets[0], arguments={"account": "assets"})  # stays live
        _unsubscribe(caller)
        ended = [("ended", "unsubscribed"), ("active", None)]
        none = {"agent_deliveries": 0, "admin_deliveries": 0, "subscriptions": 0}
        # Ended a moment ago: inside the retention.
        assert service.prune_expired() == none
        # Ended long ago but its callback was verified this week: a subscribe
        # to that URL still needs no handshake, so the row stays.
        _age_ended(migrated_engine, 40, verified_days=3)
        assert service.prune_expired() == none
        assert _subscriptions(migrated_engine) == ended
        receiver.requests.clear()
        _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "5"})
        assert receiver.bodies("verification") == []  # the handshake cache held
        _unsubscribe(caller, {"min_amount": "5"})
        _age_ended(migrated_engine, 0, verified_days=10)
        # A delivery row still there (one that is waiting) keeps its subscription.
        with migrated_engine.begin() as conn:
            conn.execute(
                text("INSERT INTO events (type, payload_enc) VALUES ('transaction.posted', :p)"),
                {"p": b"x"},
            )
            conn.execute(
                text(
                    "INSERT INTO webhook_deliveries (event_subscription_id, event_id, created_at)"
                    " SELECT s.id, e.id, now() - interval '50 days'"
                    " FROM event_subscriptions s, events e"
                    " WHERE s.end_reason = 'unsubscribed'"
                    " AND s.ended_at < now() - interval '30 days'"
                )
            )
        assert service.prune_expired() == none
        assert _deliveries(migrated_engine) == [("pending", 0)]
        # A subscribe or unsubscribe in progress on the handle (its advisory
        # lock) keeps the row for this run.
        with migrated_engine.begin() as conn:
            conn.execute(text("DELETE FROM webhook_deliveries"))
        with migrated_engine.connect() as busy:
            tx = busy.begin()
            busy.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtextextended(handle, 0))"
                    " FROM event_subscriptions WHERE status = 'ended'"
                )
            )
            assert service.prune_expired() == none
            tx.rollback()
        # Nothing needs it any more: the old one goes; the one ended just
        # now and the live one stay.
        assert service.prune_expired() == {**none, "subscriptions": 1}
        assert _subscriptions(migrated_engine) == [("active", None), ("ended", "unsubscribed")]

    def test_admin_deliveries_go_except_the_ones_the_cursor_still_covers(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,
        migrated_engine: Engine,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Admin fan-out re-reads events at its cursor and relies on the row
        that is there to not send them twice: that row is never pruned.

        That is the unjudged fan-out (every correction, no filters: every
        webhook made before #1014); and the news window that keeps a recent
        event's row for a judged webhook's corrections (decision 184) is set
        aside here, since only delivery rows are aged."""
        from datetime import timedelta

        from purser import webhook_data

        monkeypatch.setattr(webhook_data, "NEWS_WINDOW", timedelta(0))
        (hook,) = world.get("/webhooks").json()
        assert world.patch(f"/webhooks/{hook['id']}", json={"include_corrections": True}).is_success
        _spend(world, "-1.00")
        _cycle()
        _age_deliveries(migrated_engine, 40)
        assert service.prune_expired()["admin_deliveries"] == 0  # the cursor is at its event
        assert _cycle()["deliveries_created"] == 0
        assert len(admin_hook.received) == 1  # not sent again
        _spend(world, "-2.00")
        _cycle()
        _age_deliveries(migrated_engine, 40)
        # The cursor moved to the second event: the first row can go.
        assert service.prune_expired()["admin_deliveries"] == 1
        assert _admin_deliveries(migrated_engine) == [("delivered", 1)]
        assert _cycle()["deliveries_created"] == 0
        assert len(admin_hook.received) == 2
        # A delivery still waiting is never pruned, however old.
        admin_hook.fail_first = 10**6
        _spend(world, "-3.00")
        _spend(world, "-4.00")
        _cycle()
        _age_deliveries(migrated_engine, 40)
        assert service.prune_expired()["admin_deliveries"] == 1  # the second event's row
        assert _admin_deliveries(migrated_engine) == [("pending", 1), ("pending", 1)]

    def test_batches(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        for i in range(5):
            _spend(world, f"-{i + 1}.00")
        _cycle()
        _age_deliveries(migrated_engine, 40)
        monkeypatch.setattr(service, "PRUNE_BATCH", 2)
        assert service.prune_expired()["agent_deliveries"] == 5

    def test_a_row_a_replay_queues_again_during_the_prune_is_kept(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        """The prune has picked an old delivered row; before it deletes, a
        replay sets that row back to waiting. The DELETE checks the status
        again on the row as it then is, so the waiting delivery survives."""
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        tx = _spend(world, "-1.00")
        _cycle()
        _age_deliveries(migrated_engine, 40)
        done: list[dict[str, int]] = []
        with migrated_engine.connect() as replay:
            held = replay.begin()
            replay.execute(  # what _enqueue's upsert does to a row that is there
                text(
                    "UPDATE webhook_deliveries SET status = 'pending', attempts = 0,"
                    " created_at = now(), next_attempt_at = now(), last_attempt_at = NULL"
                )
            )
            pruner = threading.Thread(target=lambda: done.append(service.prune_expired()))
            pruner.start()
            pruner.join(1.5)
            assert pruner.is_alive()  # it found the row and waits for the replay
            held.commit()
            pruner.join(20)
        assert done == [{"agent_deliveries": 0, "admin_deliveries": 0, "subscriptions": 0}]
        assert _deliveries(migrated_engine) == [("pending", 0)]
        receiver.requests.clear()
        _cycle()
        assert _transactions(receiver) == [tx]  # and it is delivered

    def test_a_row_replayed_and_delivered_again_during_the_prune_keeps_its_fresh_log(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],
        migrated_engine: Engine,
    ) -> None:
        """The prune has picked an old delivered row; before it deletes, a
        replay queues the row again and it is delivered again. It is final
        once more, but new: the DELETE checks the age again as well, so the
        fresh record of that delivery stays."""
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        _spend(world, "-1.00")
        _cycle()
        _age_deliveries(migrated_engine, 40)
        done: list[dict[str, int]] = []
        with migrated_engine.connect() as replay:
            held = replay.begin()
            replay.execute(  # re-queued (created_at now) and delivered again
                text(
                    "UPDATE webhook_deliveries SET status = 'delivered', attempts = 1,"
                    " created_at = now(), next_attempt_at = now(), last_attempt_at = now()"
                )
            )
            pruner = threading.Thread(target=lambda: done.append(service.prune_expired()))
            pruner.start()
            pruner.join(1.5)
            assert pruner.is_alive()
            held.commit()
            pruner.join(20)
        assert done == [{"agent_deliveries": 0, "admin_deliveries": 0, "subscriptions": 0}]
        assert _deliveries(migrated_engine) == [("delivered", 1)]
