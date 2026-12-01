"""One rule for a row that does not decrypt, on every delivery path (issue
#757, decision 162).

Found by the review of #753: an event or a subscription that could not be
decrypted stalled delivery behind it, without a bound and without a signal.
The rule now, on agent fan-out, events/poll, agent delivery, admin fan-out,
admin delivery and subscribe / renew / unsubscribe:

- while the process's own key fails the encryption canary, hold: nothing is
  counted, skipped, stamped or ended, and a restart with the right key
  resumes everything in order;
- with a key that matches, the event is opened on its own, so it holds up
  nothing behind it; its delivery counts failed attempts and is passed only
  after the bound (24 hours and five attempts), with an audit row and a
  visible signal; a poll passes it at once and names it, with a cursor that
  reads it again.

Each finding of the issue has a test here that fails on the code before it:
1 ``TestCorruptEventBeforeFanOut``, 2 ``TestAdminDelivery``, 3
``TestAdminPassNeverStopsTheAgents``, 4 ``TestAgentCanAlwaysEndOrReplace``,
5 ``test_a_rotation_window_loses_no_event``, 6 ``TestHeldIsVisible``; and the
property test at the end.
"""

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, text

import purser.db
from purser import crypto, events, webhooks
from purser import event_subscriptions as service
from tests.conftest import TEST_ENCRYPTION_KEY, today
from tests.event_receiver import Receiver
from tests.test_event_followups import (
    _actions,
    _cycle,
    _due_now,
    _give_back,
    _lock_away,
    _subscriptions,
    _transactions,
    _unreadable_since,
    _unsubscribe,
    _use_key,
    admin_hook,  # noqa: F401 - fixture
    agent,  # noqa: F401 - fixture
    restore_key,  # noqa: F401 - fixture
)
from tests.test_event_subscriptions import (
    _poll,
    _spend,
    _subscribe,
    _token,
    world,  # noqa: F401 - fixture
)
from tests.test_webhooks import Receiver as AdminReceiver

JUNK_KEY = Fernet(Fernet.generate_key())  # a key no Purser process holds


def _event_id(engine: Engine, tx: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT id FROM events WHERE type = 'transaction.posted' AND entity_id = :tx"),
                {"tx": tx},
            ).scalar_one()
        )


def _corrupt(engine: Engine, tx: str) -> bytes:
    """Make a transaction's posted event unreadable: its stored payload is now
    under a key no process holds. Returns the original for ``_restore``."""
    with engine.begin() as conn:
        original = conn.execute(
            text(
                "SELECT payload_enc FROM events"
                " WHERE type = 'transaction.posted' AND entity_id = :tx"
            ),
            {"tx": tx},
        ).scalar_one()
        conn.execute(
            text(
                "UPDATE events SET payload_enc = :v"
                " WHERE type = 'transaction.posted' AND entity_id = :tx"
            ),
            {"v": JUNK_KEY.encrypt(b'{"date": "2026-01-01"}'), "tx": tx},
        )
    return bytes(original)


def _restore(engine: Engine, tx: str, original: bytes) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE events SET payload_enc = :v"
                " WHERE type = 'transaction.posted' AND entity_id = :tx"
            ),
            {"v": original, "tx": tx},
        )


def _age_unreadable(engine: Engine, interval: str = "25 hours") -> None:
    """Move every unreadable delivery's first failure back in time."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE webhook_deliveries SET unreadable_since ="
                f" unreadable_since - interval '{interval}' WHERE unreadable_since IS NOT NULL"
            )
        )


def _rows(engine: Engine, *, admin: bool = False) -> list[tuple[str, int, bool, bool]]:
    """(status, attempts, unreadable stamped, match_pending) per delivery,
    in event order."""
    column = "subscription_id" if admin else "event_subscription_id"
    with engine.connect() as conn:
        return [
            (row.status, row.attempts, row.unreadable_since is not None, row.match_pending)
            for row in conn.execute(
                text(
                    "SELECT d.status, d.attempts, d.unreadable_since, d.match_pending"
                    " FROM webhook_deliveries d JOIN events e ON e.id = d.event_id"
                    f" WHERE d.{column} IS NOT NULL ORDER BY e.at, e.id, d.created_at, d.id"
                )
            )
        ]


def _skipped_at(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT d.skipped_at FROM webhook_deliveries d JOIN events e"
                    " ON e.id = d.event_id WHERE d.event_subscription_id IS NOT NULL"
                    " ORDER BY e.at, e.id, d.created_at, d.id"
                )
            ).scalars()
        )


def _admin_posted(receiver: AdminReceiver) -> list[str]:
    """The transactions whose posted event the admin webhook received, in order."""
    out = []
    for request in receiver.received:
        body = json.loads(request.content)
        if body["type"] == "transaction.posted":
            out.append(body["entity_id"])
    return out


def _cycles(engine: Engine, n: int) -> None:
    for _ in range(n):
        _due_now(engine)
        _cycle()


# -- 1. an event unreadable before fan-out ---------------------------------------


class TestCorruptEventBeforeFanOut:
    def test_the_subscriptions_behind_it_get_later_events_and_it_is_passed_after_the_bound(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        plain = _subscribe(caller, receiver.secrets[0])["id"]
        filtered = _subscribe(caller, receiver.secrets[0], arguments={"account": "assets"})["id"]
        bad = _spend(world, "-5.00")
        _corrupt(migrated_engine, bad)
        good = _spend(world, "-6.00")
        _cycle()
        # The later event reached both subscriptions in the same cycle.
        assert sorted(_transactions(receiver)) == [good, good]
        # The unreadable one waits for each, its filters still to apply,
        # with one failed attempt and the stamp.
        assert sorted(_rows(migrated_engine)) == sorted(
            [("pending", 1, True, True)] * 2 + [("delivered", 1, False, False)] * 2
        )
        assert (
            _actions(migrated_engine, "event_delivery.unreadable")
            == ["event_delivery.unreadable"] * 2
        )
        # Retried, not passed, however many attempts, within the day.
        _cycles(migrated_engine, service.MAX_ATTEMPTS + 1)
        assert [r for r in _rows(migrated_engine) if r[0] != "delivered"] == [
            ("pending", service.MAX_ATTEMPTS + 2, True, True)
        ] * 2
        assert (
            _actions(migrated_engine, "event_delivery.unreadable")
            == ["event_delivery.unreadable"] * 2
        )  # once each, not once per cycle
        # Past the bound: passed, with an audit row each, and named to the
        # agent and counted for the admin.
        _age_unreadable(migrated_engine)
        _cycles(migrated_engine, 1)
        assert sorted(r[0] for r in _rows(migrated_engine)) == [
            "delivered",
            "delivered",
            "failed",
            "failed",
        ]
        assert _actions(migrated_engine, "event_delivery.skipped") == ["event_delivery.skipped"] * 2
        renewed = _subscribe(caller, receiver.secrets[0])
        assert renewed["deliveryStatus"]["skippedEvents"] == [
            {
                "eventId": _event_id(migrated_engine, bad),
                "name": "transaction.posted",
                "timestamp": renewed["deliveryStatus"]["skippedEvents"][0]["timestamp"],
                "reason": "unreadable",
            }
        ]
        listed = {r["handle"]: r for r in world.get("/events/subscriptions").json()}
        assert {h: (r["events_skipped"], r["events_unreadable"]) for h, r in listed.items()} == {
            plain: (1, 0),
            filtered: (1, 0),
        }
        assert _transactions(receiver) == [good, good]  # never sent
        # Nothing is retried for ever: later cycles leave it alone.
        _cycles(migrated_engine, 2)
        assert _actions(migrated_engine, "event_delivery.skipped") == ["event_delivery.skipped"] * 2

    def test_once_it_reads_it_is_delivered_or_closed_by_the_filter(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        """A row queued before its filters could be read: once the event
        reads, a subscription it matches gets it (late, never lost), and one
        it does not match never sees it."""
        caller, receiver = agent
        everything = _subscribe(caller, receiver.secrets[0])["id"]
        big = _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "100"})["id"]
        bad = _spend(world, "-5.00")
        original = _corrupt(migrated_engine, bad)
        good = _spend(world, "-6.00")
        _cycle()
        assert _transactions(receiver) == [good]
        _restore(migrated_engine, bad, original)
        _cycles(migrated_engine, 1)
        sent = [
            (r.headers["x-mcp-subscription-id"], json.loads(r.content)["data"]["transaction_id"])
            for r in receiver.requests
            if "type" not in json.loads(r.content)
        ]
        assert sent == [(everything, good), (everything, bad)]
        assert big not in {handle for handle, _ in sent}
        # The matching one is a normal delivered row; the other is closed
        # unsent (never deleted), and it is not a skip.
        assert sorted(_rows(migrated_engine)) == [
            ("delivered", 1, False, False),
            ("delivered", 1, False, False),
            ("failed", 1, False, False),
        ]
        assert _skipped_at(migrated_engine) == [None, None, None]
        assert _actions(migrated_engine, "event_delivery.skipped") == []

    def test_events_poll_passes_it_names_it_and_can_read_it_again(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, _ = agent
        start = _poll(caller, None)["cursor"]
        bad = _spend(world, "-5.00")
        original = _corrupt(migrated_engine, bad)
        good = _spend(world, "-6.00")
        first = _poll(caller, start)
        assert [e["data"]["transaction_id"] for e in first["events"]] == [good]
        assert first["truncated"] is True
        (skipped,) = first["skipped"]
        assert skipped["eventId"] == _event_id(migrated_engine, bad)
        assert (skipped["name"], skipped["reason"]) == ("transaction.posted", "unreadable")
        assert "data" not in skipped  # never its payload
        # The cursor past it moves on: the next poll does not repeat it.
        assert _poll(caller, first["cursor"])["events"] == []
        assert "skipped" not in _poll(caller, first["cursor"])
        # Once it reads, the skipped entry's cursor serves it (and what follows).
        _restore(migrated_engine, bad, original)
        again = _poll(caller, skipped["cursor"])
        assert [e["data"]["transaction_id"] for e in again["events"]] == [bad, good]
        assert again["truncated"] is False and "skipped" not in again

    def test_events_poll_holds_while_the_key_is_wrong(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        restore_key: None,  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        """A process whose key fails the canary passes nothing: the cursor
        stays before the first event it cannot read."""
        caller, _ = agent
        start = _poll(caller, None)["cursor"]
        first = _spend(world, "-5.00")
        second = _spend(world, "-6.00")
        _use_key(Fernet.generate_key().decode())
        held = _poll(caller, start)
        assert held["events"] == [] and "skipped" not in held
        assert held["truncated"] is False and held["hasMore"] is False
        _use_key(TEST_ENCRYPTION_KEY)
        resumed = _poll(caller, held["cursor"])
        assert [e["data"]["transaction_id"] for e in resumed["events"]] == [first, second]


# -- 2. an admin delivery whose event does not decrypt -----------------------------


class TestAdminDelivery:
    def test_it_is_counted_backed_off_and_passed_after_the_bound(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        migrated_engine: Engine,
    ) -> None:
        monkeypatch.setattr(webhooks, "ADMIN_BATCH", 2)
        bad = [_spend(world, f"-{i + 1}.00") for i in range(2)]
        for tx in bad:
            _corrupt(migrated_engine, tx)
        _cycle()
        posted = [r for r in _rows(migrated_engine, admin=True)]
        assert ("pending", 1, True, False) in posted
        # A later event is not starved by the unreadable ones, even when
        # they are all due and fill the batch: they back off.
        good = _spend(world, "-9.00")
        _due_now(migrated_engine)
        _cycle()
        _cycle()
        assert _admin_posted(admin_hook) == [good]
        hook_id = world.get("/webhooks").json()[0]["id"]
        rows = world.get(f"/webhooks/{hook_id}/deliveries").json()
        unreadable = [r for r in rows if r["unreadable_since"] is not None]
        assert len(unreadable) == 2 and {r["status"] for r in unreadable} == {"pending"}
        # Past the bound: passed, with one audit row each when it began and
        # one when it was passed.
        _cycles(migrated_engine, service.MAX_ATTEMPTS)
        assert {r[0] for r in _rows(migrated_engine, admin=True) if r[2]} == {"pending"}
        _age_unreadable(migrated_engine)
        _cycles(migrated_engine, 2)
        bad_rows = {
            json.dumps(r["event_id"]): r["status"]
            for r in world.get(f"/webhooks/{hook_id}/deliveries").json()
            if r["unreadable_since"] is not None
        }
        assert sorted(bad_rows.values()) == ["failed", "failed"]
        assert all(
            r["skipped_at"] is not None
            for r in world.get(f"/webhooks/{hook_id}/deliveries").json()
            if r["unreadable_since"] is not None
        )
        assert (
            _actions(migrated_engine, "webhook.delivery_unreadable")
            == ["webhook.delivery_unreadable"] * 2
        )
        assert (
            _actions(migrated_engine, "webhook.delivery_skipped")
            == ["webhook.delivery_skipped"] * 2
        )
        assert _admin_posted(admin_hook) == [good]


# -- 3. the admin pass never keeps the agents' pass from running -------------------


class TestAdminPassNeverStopsTheAgents:
    def test_an_unreadable_event_past_an_admin_webhooks_cursor(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        bad = _spend(world, "-5.00")
        _corrupt(migrated_engine, bad)
        good = _spend(world, "-6.00")
        _cycle()
        assert _transactions(receiver) == [good]
        assert _admin_posted(admin_hook) == [good]

    def test_an_admin_step_that_raises_does_not_stop_the_agents_pass(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        tx = _spend(world, "-5.00")

        def broken(session: Any) -> int:
            raise RuntimeError("an admin step that fails")

        monkeypatch.setattr(webhooks, "fan_out", broken)
        _cycle()
        assert _transactions(receiver) == [tx]

    def test_a_wrong_key_worker_with_an_admin_webhook_holds_everything_and_loses_nothing(
        self,
        world: TestClient,  # noqa: F811
        admin_hook: AdminReceiver,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        restore_key: None,  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        _subscribe(caller, receiver.secrets[0])
        receiver.status = 503
        first = _spend(world, "-5.00")
        _cycle()  # one delivery of each kind waiting: agent retried, admin delivered
        receiver.status = 200
        receiver.requests.clear()
        second = _spend(world, "-6.00")
        third = _spend(world, "-7.00")
        before = (_rows(migrated_engine), _rows(migrated_engine, admin=True))
        _use_key(Fernet.generate_key().decode())
        for _ in range(service.MAX_ATTEMPTS + 1):
            _due_now(migrated_engine)
            _cycle()  # never raises
        # Nothing counted, sent, stamped, skipped or ended.
        assert (_rows(migrated_engine), _rows(migrated_engine, admin=True)) == before
        assert _subscriptions(migrated_engine) == [("active", None)]
        assert _transactions(receiver) == []
        assert _actions(migrated_engine, "event_delivery.") == []
        assert _actions(migrated_engine, "webhook.delivery_") == []
        # With the right key, delivery resumes in order.
        _use_key(TEST_ENCRYPTION_KEY)
        _cycles(migrated_engine, 1)
        assert _transactions(receiver) == [first, second, third]
        assert _admin_posted(admin_hook) == [first, second, third]


# -- 4. an agent can always end or replace its subscription ------------------------


class TestAgentCanAlwaysEndOrReplace:
    def test_unsubscribe_and_subscribe_again_when_the_stored_url_does_not_decrypt(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        handle = _subscribe(caller, receiver.secrets[0])["id"]
        _lock_away(migrated_engine, handle)  # URL, arguments and secret
        _unsubscribe(caller)
        assert _subscriptions(migrated_engine) == [("ended", "unsubscribed")]
        again = _subscribe(caller, receiver.secrets[0])
        assert again["id"] == handle
        assert _subscriptions(migrated_engine) == [("active", None)]
        tx = _spend(world, "-5.00")
        _cycle()
        assert _transactions(receiver) == [tx]

    def test_subscribe_again_after_it_ended_faulted(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        handle = _subscribe(caller, receiver.secrets[0])["id"]
        _lock_away(migrated_engine, handle)
        _cycle()
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE event_subscriptions"
                    " SET unreadable_since = unreadable_since - interval '25 hours'"
                )
            )
        _cycle()
        assert _subscriptions(migrated_engine) == [("ended", "faulted")]
        _subscribe(caller, receiver.secrets[0])
        _unsubscribe(caller)
        _subscribe(caller, receiver.secrets[0])
        assert _subscriptions(migrated_engine) == [("active", None)]

    def test_renewing_repairs_a_held_subscription_and_loses_nothing(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        handle = _subscribe(caller, receiver.secrets[0], arguments={"account": "assets"})["id"]
        first = _spend(world, "-5.00")
        _lock_away(migrated_engine, handle)
        second = _spend(world, "-6.00")
        _cycle()
        assert _unreadable_since(migrated_engine, handle) is not None
        assert _transactions(receiver) == []
        _subscribe(caller, receiver.secrets[0], arguments={"account": "assets"})  # renewal
        _cycle()
        assert _unreadable_since(migrated_engine, handle) is None
        assert _transactions(receiver) == [first, second]
        assert _actions(migrated_engine, "event_subscription.re") == [
            "event_subscription.refresh",
            "event_subscription.readable",
        ]


# -- 5. a decryption failure in a projection during a key rotation -----------------


def test_a_rotation_window_loses_no_event(
    world: TestClient,  # noqa: F811
    agent: tuple[service.Caller, Receiver],  # noqa: F811
    restore_key: None,  # noqa: F811
    migrated_engine: Engine,
) -> None:
    """Step one of a rotation restarts every process with ``new,old``. The
    API comes back first and rewrites a transaction an older bill.late event
    projects, under the new key; the worker, still on the old key alone,
    passes the canary (it is still under the old key) but cannot read that
    row. Before #757 fan-out took the decryption failure for an unbuildable
    event and passed it for good; now it waits, and the worker restarted
    with both keys delivers it."""
    caller, receiver = agent
    _subscribe(caller, receiver.secrets[0], name="bill.late")
    resp = world.post(
        "/transactions",
        json={
            "account": "assets.checking",
            "category": "expenses.groceries",
            "amount": "-40.00",
            "date": today().isoformat(),
            "payee": "Synthetic Utility",
            "status": "expected",
        },
    )
    assert resp.status_code == 201, resp.text
    tx = str(resp.json()["id"])
    with purser.db.get_sessionmaker()() as session:
        events.emit(
            session,
            type_="bill.late",
            entity_type="transaction",
            entity_id=uuid.UUID(tx),
            payload={"date": "2026-01-01", "aging_days": 3, "payee": "Synthetic Utility"},
        )
        session.commit()
    new_key = Fernet.generate_key().decode()
    both = f"{new_key},{TEST_ENCRYPTION_KEY}"
    _use_key(both)  # the API, restarted first, writes the row under the new key
    rewritten = crypto.encrypt("Synthetic note")
    with migrated_engine.begin() as conn:
        conn.execute(
            text("UPDATE transactions SET description_enc = :v WHERE id = :id"),
            {"v": rewritten, "id": tx},
        )
    _use_key(TEST_ENCRYPTION_KEY)  # the worker, not restarted yet
    for _ in range(3):
        _due_now(migrated_engine)
        _cycle()
    assert receiver.bodies() == []
    assert [r[0] for r in _rows(migrated_engine)] == ["pending"]  # waiting, not passed
    _use_key(both)  # the worker restarted with both keys
    _cycles(migrated_engine, 1)
    assert [body["data"]["transaction_id"] for body in receiver.bodies()] == [tx]
    assert [r[0] for r in _rows(migrated_engine)] == ["delivered"]


# -- 6. a held subscription is visible ---------------------------------------------


class TestHeldIsVisible:
    def test_in_the_admin_list_and_to_the_agent(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> None:
        caller, receiver = agent
        handle = _subscribe(caller, receiver.secrets[0])["id"]
        (row,) = world.get("/events/subscriptions").json()
        assert row["held_since"] is None
        originals = _lock_away(migrated_engine, handle, ("url_enc",))
        _cycle()
        (row,) = world.get("/events/subscriptions").json()
        assert row["held_since"] is not None
        assert (row["events_unreadable"], row["events_skipped"]) == (0, 0)
        _give_back(migrated_engine, handle, originals)
        status = _subscribe(caller, receiver.secrets[0])["deliveryStatus"]
        assert status["active"] is False and status["heldSince"] == row["held_since"].replace(
            "+00:00", "Z"
        )
        _cycle()
        (row,) = world.get("/events/subscriptions").json()
        assert row["held_since"] is None
        assert _subscribe(caller, receiver.secrets[0])["deliveryStatus"]["active"] is True


# -- review of #805: a replay never rewrites a delivered row; skips agree -------


class TestReplayOverADeliveredRow:
    """The event was delivered; the agent unsubscribed; the event became
    unreadable; the agent subscribes again with a cursor from before it. The
    record of the real delivery stands whatever happens next (the #735 rule
    an unbuildable event already follows)."""

    @pytest.fixture
    def replayed(
        self,
        world: TestClient,  # noqa: F811
        agent: tuple[service.Caller, Receiver],  # noqa: F811
        migrated_engine: Engine,
    ) -> tuple[service.Caller, Receiver, str, bytes]:
        caller, receiver = agent
        start = _poll(caller, None)["cursor"]
        _subscribe(caller, receiver.secrets[0])
        tx = _spend(world, "-5.00")
        _cycle()
        assert _rows(migrated_engine) == [("delivered", 1, False, False)]
        _unsubscribe(caller)
        original = _corrupt(migrated_engine, tx)
        _subscribe(caller, receiver.secrets[0], cursor=start)
        _cycles(migrated_engine, 2)
        assert _rows(migrated_engine) == [("delivered", 1, False, False)]
        return caller, receiver, tx, original

    def test_it_stays_unreadable_past_the_bound(
        self,
        replayed: tuple[service.Caller, Receiver, str, bytes],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver, tx, _ = replayed
        _age_unreadable(migrated_engine)
        _cycles(migrated_engine, service.MAX_ATTEMPTS + 1)
        assert _rows(migrated_engine) == [("delivered", 1, False, False)]
        assert _skipped_at(migrated_engine) == [None]
        assert _actions(migrated_engine, "event_delivery.skipped") == []
        assert "skippedEvents" not in _subscribe(caller, receiver.secrets[0])["deliveryStatus"]
        assert _transactions(receiver) == [tx]  # sent once, never again

    def test_it_reads_again(
        self,
        replayed: tuple[service.Caller, Receiver, str, bytes],
        migrated_engine: Engine,
    ) -> None:
        _, receiver, tx, original = replayed
        _restore(migrated_engine, tx, original)
        _cycles(migrated_engine, 2)
        assert _rows(migrated_engine) == [("delivered", 1, False, False)]
        assert _transactions(receiver) == [tx]


def test_only_rows_passed_by_the_skip_path_count_as_skipped(
    world: TestClient,  # noqa: F811
    agent: tuple[service.Caller, Receiver],  # noqa: F811
    migrated_engine: Engine,
) -> None:
    """A delivery that was unreadable and then failed for another reason (its
    subscription ended) is not a skipped event: the renewal, the admin list
    and the audit log agree on that, and on a real skip."""
    caller, receiver = agent
    _subscribe(caller, receiver.secrets[0])
    bad = _spend(world, "-5.00")
    _corrupt(migrated_engine, bad)
    _cycle()
    assert _rows(migrated_engine) == [("pending", 1, True, True)]
    _unsubscribe(caller)
    _subscribe(caller, receiver.secrets[0])  # subscribe again, no replay
    renewed = _subscribe(caller, receiver.secrets[0])  # and renew
    assert "skippedEvents" not in renewed["deliveryStatus"]
    (row,) = world.get("/events/subscriptions").json()
    assert (row["events_skipped"], row["events_unreadable"]) == (0, 0)
    assert _actions(migrated_engine, "event_delivery.skipped") == []
    # A real skip, on the same subscription: all three say one.
    again = _spend(world, "-6.00")
    _corrupt(migrated_engine, again)
    _cycle()
    _age_unreadable(migrated_engine)
    _cycles(migrated_engine, service.MAX_ATTEMPTS)
    skipped = _subscribe(caller, receiver.secrets[0])["deliveryStatus"]["skippedEvents"]
    assert [s["eventId"] for s in skipped] == [_event_id(migrated_engine, again)]
    (row,) = world.get("/events/subscriptions").json()
    assert row["events_skipped"] == 1
    assert _actions(migrated_engine, "event_delivery.skipped") == ["event_delivery.skipped"]


# -- the property ------------------------------------------------------------------

STEP = st.one_of(
    st.tuples(st.just("spend"), st.sampled_from(["-5.00", "-150.00"])),
    st.tuples(st.just("corrupt"), st.just("")),
    st.tuples(st.just("rotation_row"), st.just("")),
    st.tuples(st.just("wrong_key_cycle"), st.just("")),
    st.tuples(st.just("cycle"), st.just("")),
)


@pytest.fixture
def property_world(
    world: TestClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, Receiver, AdminReceiver]]:
    from tests.event_receiver import new_secret
    from tests.test_event_followups import ADMIN_URL
    from tests.test_event_subscriptions import ORIGIN, _allow
    from tests.test_webhooks import _patch_http

    receiver = Receiver(new_secret())
    receiver.install(monkeypatch)
    _allow(world, ORIGIN)
    admin = AdminReceiver()
    assert world.post("/webhooks", json={"url": ADMIN_URL, "event_types": ["*"]}).status_code == 201
    _patch_http(monkeypatch, admin.transport())
    yield world, receiver, admin
    _use_key(TEST_ENCRYPTION_KEY)


@settings(
    max_examples=12,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(steps=st.lists(STEP, min_size=1, max_size=10))
def test_every_readable_event_is_delivered_once_and_none_is_skipped(
    property_world: tuple[TestClient, Receiver, AdminReceiver],
    migrated_engine: Engine,
    steps: list[tuple[str, str]],
) -> None:
    """Over random sequences of events, corrupt events, rows rewritten under
    the next key while the worker lacks it, cycles under a key that fails the
    canary and ordinary cycles: every readable event reaches each subscription
    it matches exactly once, in event order, and the admin webhook once;
    nothing readable is skipped; a poll from the start returns every readable
    event in order and names exactly the unreadable ones. (Events that stay
    unreadable are never passed here: the bound is a day away.)"""
    client, receiver, admin = property_world
    _use_key(TEST_ENCRYPTION_KEY)
    caller = _token(client)
    start = _poll(caller, None)["cursor"]
    everything = _subscribe(caller, receiver.secrets[0])["id"]
    big = _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "100"})["id"]
    try:
        receiver.requests.clear()
        admin.received.clear()
        new_key = Fernet.generate_key().decode()
        both = f"{new_key},{TEST_ENCRYPTION_KEY}"
        spent: list[tuple[str, str]] = []  # (tx, amount), in event order
        fresh: list[str] = []  # spent since the last cycle that could deliver
        corrupt: set[str] = set()
        rotated: set[str] = set()
        for action, amount in steps:
            if action == "spend":
                spent.append((_spend(client, amount), amount))
                fresh.append(spent[-1][0])
            elif action == "corrupt" and fresh:
                tx = fresh[-1]
                if tx not in rotated:
                    _corrupt(migrated_engine, tx)
                    corrupt.add(tx)
            elif action == "rotation_row" and fresh:
                tx = fresh[-1]
                if tx not in corrupt:
                    _use_key(both)
                    with migrated_engine.begin() as conn:
                        conn.execute(
                            text(
                                "UPDATE events SET payload_enc = :v"
                                " WHERE type = 'transaction.posted' AND entity_id = :tx"
                            ),
                            {"v": crypto.encrypt_json({"date": "2026-01-01"}), "tx": tx},
                        )
                    _use_key(TEST_ENCRYPTION_KEY)
                    rotated.add(tx)
            elif action == "wrong_key_cycle":
                _use_key(Fernet.generate_key().decode())
                _due_now(migrated_engine)
                _cycle()
                _use_key(TEST_ENCRYPTION_KEY)
            elif action == "cycle":
                _due_now(migrated_engine)
                _cycle()
                fresh.clear()
        # The worker restarted with both keys: everything readable arrives.
        _use_key(both)
        for _ in range(4):
            _due_now(migrated_engine)
            _cycle()
        readable = [(tx, amount) for tx, amount in spent if tx not in corrupt]
        got: dict[str, list[str]] = {everything: [], big: []}
        for request in receiver.requests:
            body = json.loads(request.content)
            if "type" not in body:
                got[request.headers["x-mcp-subscription-id"]].append(body["data"]["transaction_id"])
        expected = {
            everything: [tx for tx, _ in readable],
            big: [tx for tx, amount in readable if amount == "-150.00"],
        }
        posted = _admin_posted(admin)
        for received, wanted in [
            *((got[h], expected[h]) for h in expected),
            (posted, expected[everything]),
        ]:
            # Each exactly once; those readable all along in event order (a row
            # the worker could read only after its restart arrives late).
            assert sorted(received) == sorted(wanted)
            assert [t for t in received if t not in rotated] == [
                t for t in wanted if t not in rotated
            ]
        # Nothing readable was passed; the unreadable ones are still waiting.
        with migrated_engine.connect() as conn:
            skipped = conn.execute(
                text("SELECT count(*) FROM webhook_deliveries WHERE skipped_at IS NOT NULL")
            ).scalar_one()
        assert skipped == 0
        polled = _poll(caller, start, max_events=100)
        assert [e["data"]["transaction_id"] for e in polled["events"]] == [tx for tx, _ in readable]
        assert sorted(s["eventId"] for s in polled.get("skipped", [])) == sorted(
            _event_id(migrated_engine, tx) for tx in corrupt
        )
    finally:
        # Leave nothing waiting for the next example, also when this one
        # failed: Hypothesis replays a failure, and subscriptions or deliveries
        # left by it would reach the replay's receiver as someone else's (#907).
        _use_key(TEST_ENCRYPTION_KEY)
        for arguments in ({}, {"min_amount": "100"}):
            _unsubscribe(caller, arguments)
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE webhook_deliveries SET status = 'failed' WHERE status = 'pending'")
            )
            conn.execute(text("DELETE FROM webhook_deliveries WHERE status = 'failed'"))
