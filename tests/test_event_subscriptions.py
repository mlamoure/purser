"""MCP Events service (#721): poll positions and the barrier, filters and
withhold before delivery, webhook subscriptions (allowlist, https, callback
verification, signatures, refresh and rotation, revocation, expiry, retries)
and the admin's list and removal."""

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

import purser.db
from purser import event_subscriptions as service
from tests.conftest import today
from tests.event_receiver import Receiver, new_secret, standard_webhooks_verify

ORIGIN = "https://receiver.example.com"
URL = f"{ORIGIN}/hooks/purser"


@pytest.fixture
def world(admin_client: TestClient) -> TestClient:
    for name, kind, path in [
        ("Checking", "checking", "assets.checking"),
        ("Savings", "savings", "assets.savings"),
        ("Card", "credit_card", "liabilities.card"),
    ]:
        assert (
            admin_client.post("/accounts", json={"name": name, "type": kind, "path": path})
        ).status_code == 201
    for name, path in [("Dining", "expenses.dining"), ("Groceries", "expenses.groceries")]:
        admin_client.post(
            "/categories", json={"name": name, "type": "category_expense", "path": path}
        )
    return admin_client


def _token(client: TestClient, scopes: list[str] | None = None) -> service.Caller:
    body = client.post("/tokens", json={"name": "agent", "scopes": scopes or ["read"]}).json()
    return service.Caller(token_id=uuid.UUID(body["id"]), scopes=tuple(body["scopes"]))


def _spend(
    client: TestClient,
    amount: str,
    *,
    account: str = "assets.checking",
    category: str = "expenses.dining",
) -> str:
    resp = client.post(
        "/transactions",
        json={
            "account": account,
            "category": category,
            "amount": amount,
            "date": today().isoformat(),
            "payee": "Corner Bistro",
            "status": "posted",
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _poll(caller: service.Caller, cursor: str | None, **kw: Any) -> dict[str, Any]:
    with purser.db.get_sessionmaker()() as session:
        return service.poll(
            session,
            caller,
            name=kw.pop("name", "transaction.posted"),
            arguments=kw.pop("arguments", {}),
            cursor=cursor,
            **kw,
        )


def _allow(client: TestClient, *origins: str) -> None:
    resp = client.put("/config", json={"event_callback_origins": list(origins)})
    assert resp.status_code == 200, resp.text


def _subscribe(caller: service.Caller, secret: str, **kw: Any) -> dict[str, Any]:
    request = service.SubscribeRequest(
        name=kw.pop("name", "transaction.posted"),
        arguments=kw.pop("arguments", {}),
        delivery=kw.pop("delivery", {"mode": "webhook", "url": URL, "secret": secret}),
        **kw,
    )
    return service.subscribe(purser.db.get_sessionmaker(), caller, request)


def _error(fn: Any) -> service.EventsError:
    with pytest.raises(service.EventsError) as caught:
        fn()
    return caught.value


class TestPoll:
    def test_null_cursor_starts_from_now(self, world: TestClient) -> None:
        caller = _token(world)
        _spend(world, "-12.00")
        first = _poll(caller, None)
        assert first["events"] == [] and first["truncated"] is False
        tx = _spend(world, "-20.00")
        second = _poll(caller, first["cursor"])
        assert [e["data"]["transaction_id"] for e in second["events"]] == [tx]
        assert second["nextPollMs"] == service.NEXT_POLL_MS

    def test_resume_and_stable_event_ids(self, world: TestClient) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        for amount in ("-1.00", "-2.00", "-3.00"):
            _spend(world, amount)
        page = _poll(caller, start, max_events=2)
        assert len(page["events"]) == 2 and page["hasMore"] is True
        rest = _poll(caller, page["cursor"])
        assert len(rest["events"]) == 1 and rest["hasMore"] is False
        # The same position served twice gives the same eventIds (dedup).
        again = _poll(caller, start, max_events=2)
        assert [e["eventId"] for e in again["events"]] == [e["eventId"] for e in page["events"]]
        # Nothing new: the cursor still moves on, events stay empty.
        quiet = _poll(caller, rest["cursor"])
        assert quiet["events"] == []

    def test_occurrence_shape(self, world: TestClient) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        tx = _spend(world, "-42.50")
        (event,) = _poll(caller, start)["events"]
        assert set(event) == {"eventId", "name", "timestamp", "data"}
        assert event["name"] == "transaction.posted" and event["timestamp"].endswith("Z")
        assert event["data"] == {
            "transaction_id": tx,
            "date": today().isoformat(),
            "account": "assets.checking",
            "counterparty_account": None,
            "category": "expenses.dining",
            "amount": "-42.5000",
            "currency": "USD",
        }

    def test_max_age_bounds_replay_and_says_truncated(
        self, world: TestClient, migrated_engine: Engine
    ) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        old = _spend(world, "-5.00")
        new = _spend(world, "-6.00")
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE events SET at = at - interval '2 hours' WHERE entity_id = :id"),
                {"id": old},
            )
        # The cursor predates the old event; one hour back is the floor.
        stale = service.encode_cursor(
            (service.decode_cursor(start)[0] - timedelta(hours=3), service.ZERO_ID)
        )
        bounded = _poll(caller, stale, max_age_ms=3_600_000)
        assert bounded["truncated"] is True
        assert [e["data"]["transaction_id"] for e in bounded["events"]] == [new]
        unbounded = _poll(caller, stale)
        assert unbounded["truncated"] is False
        assert [e["data"]["transaction_id"] for e in unbounded["events"]] == [old, new]

    def test_replay_ceiling_truncates_an_ancient_cursor(
        self, world: TestClient, migrated_engine: Engine
    ) -> None:
        caller = _token(world)
        ancient = _spend(world, "-5.00")
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE events SET at = now() - interval '40 days' WHERE entity_id = :id"),
                {"id": ancient},
            )
        cursor = service.encode_cursor((_db_now() - timedelta(days=45), service.ZERO_ID))
        result = _poll(caller, cursor)
        assert result["truncated"] is True and result["events"] == []

    def test_an_uncommitted_older_event_is_not_skipped(
        self, world: TestClient, migrated_engine: Engine
    ) -> None:
        """The barrier: a transaction that started before a poll and commits
        after it still has its event served by the next poll."""
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        slow = migrated_engine.connect()
        tx = slow.begin()
        slow.execute(text("SELECT now()"))  # the slow transaction's start: its events' at
        early_id = uuid.uuid4()
        late = _spend(world, "-7.00")  # starts and commits later, with a later at
        first = _poll(caller, start)
        assert first["events"] == []  # held back behind the open transaction
        slow.execute(
            text(
                "INSERT INTO events (id, type, entity_type, entity_id, payload_enc) "
                "VALUES (:id, 'transaction.posted', 'transaction', NULL, :p)"
            ),
            {"id": early_id, "p": _encrypted({"date": today().isoformat()})},
        )
        tx.commit()
        slow.close()
        second = _poll(caller, first["cursor"])
        assert [e["eventId"] for e in second["events"]] == [str(early_id), _event_id(late)]

    def test_the_barrier_counts_client_sessions_only(self, world: TestClient) -> None:
        """An autovacuum worker has a transaction open while it works and
        never writes an event: it must not hold events back. With it counted,
        a delivery cycle that ran while autovacuum was on a table sent only
        the events recorded before the worker started (the single-process
        suite's test_no_filters_is_unchanged failure)."""
        with purser.db.get_sessionmaker()() as session:
            # A temporary table shadows the system view for this transaction.
            session.execute(
                text(
                    "CREATE TEMP TABLE pg_stat_activity (datname name, pid int,"
                    " xact_start timestamptz, backend_type text) ON COMMIT DROP"
                )
            )
            now = service.db_now(session)

            def open_since(minutes: int, backend_type: str) -> None:
                session.execute(
                    text(
                        "INSERT INTO pg_stat_activity VALUES (current_database(), 0,"
                        " now() - make_interval(mins => :m), :b)"
                    ),
                    {"m": minutes, "b": backend_type},
                )

            open_since(60, "autovacuum worker")
            assert service.barrier(session) == now
            open_since(30, "client backend")
            assert service.barrier(session) == now - timedelta(minutes=30)
            session.rollback()

    def test_malformed_cursor_and_unknown_event(self, world: TestClient) -> None:
        caller = _token(world)
        assert _error(lambda: _poll(caller, "nope")).code == service.INVALID_PARAMS
        err = _error(lambda: _poll(caller, None, name="no.such"))
        assert err.code == service.NOT_FOUND and err.data == {"kind": "event", "name": "no.such"}

    def test_arguments_are_validated_against_the_input_schema(self, world: TestClient) -> None:
        caller = _token(world)
        for bad in ({"colour": "red"}, {"min_amount": 10}, {"withhold": ["payees"]}):
            err = _error(lambda bad=bad: _poll(caller, None, arguments=bad))
            assert err.code == service.INVALID_PARAMS, bad

    def test_needs_read_scope(self, world: TestClient) -> None:
        writer = _token(world, ["write"])
        assert _error(lambda: _poll(writer, None)).code == service.FORBIDDEN
        assert _error(lambda: _poll(None, None)).code == service.FORBIDDEN  # type: ignore[arg-type]


def _encrypted(payload: dict[str, Any]) -> bytes:
    from purser import crypto

    return crypto.encrypt_json(payload)


def _event_id(entity_id: str) -> str:
    with purser.db.get_sessionmaker()() as session:
        return str(
            session.execute(
                text("SELECT id FROM events WHERE entity_id = :e AND type = 'transaction.posted'"),
                {"e": entity_id},
            ).scalar_one()
        )


class TestFiltersAndWithhold:
    """Applied on the server before delivery, one test per filter and per
    withholdable field."""

    def _events(self, caller: service.Caller, start: str, **arguments: Any) -> list[Any]:
        return _poll(caller, start, arguments=arguments)["events"]

    def test_account_filter_takes_the_path_and_beneath(self, world: TestClient) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        checking = _spend(world, "-1.00")
        _spend(world, "-2.00", account="liabilities.card")
        got = self._events(caller, start, account="assets.checking")
        assert [e["data"]["transaction_id"] for e in got] == [checking]
        assert len(self._events(caller, start, account="assets")) == 1
        assert len(self._events(caller, start, account="liabilities")) == 1
        assert self._events(caller, start, account="assets.check") == []  # whole labels only

    def test_category_filter(self, world: TestClient) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        _spend(world, "-1.00")
        groceries = _spend(world, "-2.00", category="expenses.groceries")
        got = self._events(caller, start, category="expenses.groceries")
        assert [e["data"]["transaction_id"] for e in got] == [groceries]
        assert len(self._events(caller, start, category="expenses")) == 2

    def test_min_amount_filter_either_sign(self, world: TestClient) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        _spend(world, "-99.99")
        big = _spend(world, "-100.00")
        refund = _spend(world, "250.00")
        got = self._events(caller, start, min_amount="100")
        assert [e["data"]["transaction_id"] for e in got] == [big, refund]

    def test_kind_filter(self, world: TestClient, migrated_engine: Engine) -> None:
        caller = _token(world)
        start = _poll(caller, None, name="suggestion.created")["cursor"]
        _suggest(migrated_engine)
        both = _poll(caller, start, name="suggestion.created")["events"]
        kinds = {e["data"]["kind"] for e in both}
        assert kinds  # the fixture produced at least one card
        kind = sorted(kinds)[0]
        only = _poll(caller, start, name="suggestion.created", arguments={"kind": kind})
        assert {e["data"]["kind"] for e in only["events"]} == {kind}
        other = next(k for k in ("trade_rule", "split", "schedule") if k not in kinds)
        none = _poll(caller, start, name="suggestion.created", arguments={"kind": other})
        assert none["events"] == []

    def test_withhold_amount_drops_and_names_it(self, world: TestClient) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        _spend(world, "-64.00")
        (event,) = self._events(caller, start, withhold=["amount"])
        assert "amount" not in event["data"]
        assert event["data"]["withheld"] == ["amount"]
        assert "64.00" not in json.dumps(event)  # the figure; an id may hold the digits

    @pytest.mark.parametrize("field", ["payee", "description"])
    def test_payee_and_description_never_appear(self, world: TestClient, field: str) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        _spend(world, "-8.00")
        plain = self._events(caller, start)
        withheld = self._events(caller, start, withhold=[field])
        assert "Corner Bistro" not in json.dumps(plain)
        assert withheld == plain  # nothing to leave out: payloads carry no names

    def test_filter_reads_amounts_even_when_withheld(self, world: TestClient) -> None:
        caller = _token(world)
        start = _poll(caller, None)["cursor"]
        _spend(world, "-10.00")
        big = _spend(world, "-500.00")
        got = self._events(caller, start, min_amount="100", withhold=["amount"])
        assert [e["data"]["transaction_id"] for e in got] == [big]
        assert "amount" not in got[0]["data"]


def _suggest(engine: Engine) -> None:
    """A transfer-pair card: money leaves checking and the same amount
    arrives in savings with no name signal, then the matching pass."""
    from purser import transfers
    from tests.test_matching import _imported

    _imported(None, engine, "assets.checking", "-300.00", today(), payee="WEB DEBIT")  # type: ignore[arg-type]
    _imported(None, engine, "assets.savings", "300.00", today(), payee="REMITTANCE")  # type: ignore[arg-type]
    with purser.db.get_sessionmaker()() as session:
        transfers.auto_link_pass(session)
        transfers.sync_candidate_suggestions(session)
        session.commit()


class TestSubscribe:
    def test_refused_without_an_allowed_origin(
        self, world: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller = _token(world)
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        err = _error(lambda: _subscribe(caller, receiver.secrets[0]))
        assert err.code == service.FORBIDDEN
        assert err.data and err.data["origin"] == ORIGIN
        assert err.data["setting"] == "PURSER_EVENT_CALLBACK_ORIGINS"
        _allow(world, "https://other.example.com")
        assert _error(lambda: _subscribe(caller, receiver.secrets[0])).code == service.FORBIDDEN
        assert receiver.requests == []  # nothing sent to a refused destination

    def test_origin_compares_scheme_host_and_port(
        self, world: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller = _token(world)
        secret = new_secret()
        Receiver(secret).install(monkeypatch)
        _allow(world, "https://receiver.example.com:8443")
        assert _error(lambda: _subscribe(caller, secret)).code == service.FORBIDDEN
        delivery = {"url": "https://receiver.example.com:8443/h", "secret": secret}
        assert _subscribe(caller, secret, delivery=delivery)["id"].startswith("sub_")

    def test_plain_http_is_refused(self, world: TestClient) -> None:
        caller = _token(world)
        _allow(world, ORIGIN)
        delivery = {"url": "http://receiver.example.com/hooks", "secret": new_secret()}
        err = _error(lambda: _subscribe(caller, "", delivery=delivery))
        assert err.code == service.INVALID_PARAMS

    def test_http_origin_cannot_be_allowed(self, world: TestClient) -> None:
        resp = world.put("/config", json={"event_callback_origins": ["http://x.example.com"]})
        assert resp.status_code == 422

    @pytest.mark.parametrize(
        "secret",
        ["", "secret", "whsec_not base64!", "whsec_" + "QUFB" * 2, "whsec_" + "QUFB" * 40],
    )
    def test_secret_must_be_standard_webhooks(self, world: TestClient, secret: str) -> None:
        caller = _token(world)
        _allow(world, ORIGIN)
        err = _error(lambda: _subscribe(caller, secret))
        assert err.code == service.INVALID_PARAMS

    def test_verification_handshake_before_first_delivery(
        self, world: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller = _token(world)
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        _allow(world, ORIGIN)
        result = _subscribe(caller, receiver.secrets[0])
        (challenge,) = receiver.requests
        assert json.loads(challenge.content)["type"] == "verification"
        assert challenge.headers["webhook-id"].startswith("msg_verification_")
        assert challenge.headers["x-mcp-subscription-id"] == result["id"]
        # A second subscription to the same URL by the same token: no new challenge.
        _subscribe(caller, receiver.secrets[0], arguments={"min_amount": "5"})
        assert len(receiver.requests) == 1

    def test_failed_challenge_is_a_callback_error(
        self, world: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller = _token(world)
        receiver = Receiver(new_secret())
        receiver.echo = False
        receiver.install(monkeypatch)
        _allow(world, ORIGIN)
        err = _error(lambda: _subscribe(caller, receiver.secrets[0]))
        assert err.code == service.CALLBACK_ENDPOINT_ERROR
        assert err.data == {"reason": "challenge_failed"}
        # Signed with a secret the receiver does not hold: 401 -> http_4xx.
        stranger = _error(lambda: _subscribe(caller, new_secret()))
        assert stranger.data == {"reason": "http_4xx"}
        assert world.get("/events/subscriptions").json() == []

    def test_deterministic_id_and_idempotent_subscribe(
        self, world: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller = _token(world)
        other = _token(world)
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        _allow(world, ORIGIN)
        a = _subscribe(
            caller, receiver.secrets[0], arguments={"min_amount": "5", "account": "assets"}
        )
        b = _subscribe(
            caller, receiver.secrets[0], arguments={"account": "assets", "min_amount": "5"}
        )
        assert a["id"] == b["id"]  # canonical-JSON equal arguments
        assert "deliveryStatus" in b and "deliveryStatus" not in a
        c = _subscribe(
            other, receiver.secrets[0], arguments={"min_amount": "5", "account": "assets"}
        )
        assert c["id"] != a["id"]  # the principal is part of the key
        assert len(world.get("/events/subscriptions").json()) == 2

    def test_ttl_grant(self, world: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        from datetime import datetime

        caller = _token(world)
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        _allow(world, ORIGIN)

        def lease(**kw: Any) -> timedelta:
            result = _subscribe(caller, receiver.secrets[0], **kw)
            expires = datetime.fromisoformat(result["refreshBefore"].replace("Z", "+00:00"))
            return expires - _db_now()

        assert abs(lease() - service.DEFAULT_TTL) < timedelta(minutes=1)
        hour = lease(ttl_ms=3_600_000, ttl_given=True)
        assert abs(hour - timedelta(hours=1)) < timedelta(minutes=1)
        assert lease(ttl_ms=1000, ttl_given=True) >= service.MIN_TTL - timedelta(minutes=1)
        never = lease(ttl_ms=None, ttl_given=True)  # no expiry is not granted
        assert abs(never - service.MAX_TTL) < timedelta(minutes=1)


def _deliver(client: TestClient) -> dict[str, int]:
    resp = client.post("/webhooks/deliver")
    assert resp.status_code == 200, resp.text
    return resp.json()  # type: ignore[no-any-return]


@pytest.fixture
def subscribed(
    world: TestClient, monkeypatch: pytest.MonkeyPatch
) -> tuple[service.Caller, Receiver, dict[str, Any]]:
    caller = _token(world)
    receiver = Receiver(new_secret())
    receiver.install(monkeypatch)
    _allow(world, ORIGIN)
    result = _subscribe(caller, receiver.secrets[0], arguments={"account": "assets.checking"})
    receiver.requests.clear()
    return caller, receiver, result


class TestDelivery:
    def test_signed_delivery_verifies_independently(
        self, world: TestClient, subscribed: tuple[service.Caller, Receiver, dict[str, Any]]
    ) -> None:
        _, receiver, sub = subscribed
        tx = _spend(world, "-15.00")
        _spend(world, "-16.00", account="liabilities.card")  # filtered out
        stats = _deliver(world)
        assert stats["delivered"] == 1
        (request,) = receiver.requests
        assert standard_webhooks_verify(receiver.secrets[0], request.headers, request.content)
        assert request.headers["x-mcp-subscription-id"] == sub["id"]
        assert request.headers["content-type"] == "application/json"
        body = json.loads(request.content)
        assert body["data"]["transaction_id"] == tx and body["name"] == "transaction.posted"
        assert request.headers["webhook-id"].startswith("msg_")
        assert request.headers["webhook-id"] != body["eventId"]
        assert body["cursor"].startswith("c1.")
        # Delivered once: another cycle sends nothing.
        assert _deliver(world)["delivered"] == 0

    def test_retry_keeps_the_message_id(
        self,
        world: TestClient,
        subscribed: tuple[service.Caller, Receiver, dict[str, Any]],
        migrated_engine: Engine,
    ) -> None:
        _, receiver, _ = subscribed
        receiver.status = 503
        _spend(world, "-15.00")
        assert _deliver(world)["retried"] == 1
        _due_now(migrated_engine)
        receiver.status = 200
        assert _deliver(world)["delivered"] == 1
        first, second = receiver.requests
        assert first.headers["webhook-id"] == second.headers["webhook-id"]

    @pytest.mark.parametrize("status", [410, 413])
    def test_410_and_413_are_not_retried(
        self,
        world: TestClient,
        subscribed: tuple[service.Caller, Receiver, dict[str, Any]],
        status: int,
    ) -> None:
        _, receiver, _ = subscribed
        receiver.status = status
        _spend(world, "-15.00")
        assert _deliver(world)["failed"] == 1

    def test_watermark_does_not_pass_an_undelivered_event(
        self,
        world: TestClient,
        subscribed: tuple[service.Caller, Receiver, dict[str, Any]],
        migrated_engine: Engine,
    ) -> None:
        caller, receiver, _ = subscribed
        receiver.status = 503
        first = _spend(world, "-1.00")
        _deliver(world)
        refreshed = _subscribe(
            caller, receiver.secrets[0], arguments={"account": "assets.checking"}
        )
        assert refreshed["deliveryStatus"]["lastError"] == "http_5xx"
        # Resuming from the refresh's cursor serves the pending event again.
        replay = _poll(caller, refreshed["cursor"], arguments={"account": "assets.checking"})
        assert first in [e["data"]["transaction_id"] for e in replay["events"]]

    def test_withhold_applies_to_webhook_payloads(
        self, world: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller = _token(world)
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)
        _allow(world, ORIGIN)
        _subscribe(caller, receiver.secrets[0], arguments={"withhold": ["amount"]})
        _spend(world, "-77.00")
        _deliver(world)
        (body,) = receiver.bodies()
        assert "amount" not in body["data"] and body["data"]["withheld"] == ["amount"]

    def test_secret_rotation_dual_signs(
        self, world: TestClient, subscribed: tuple[service.Caller, Receiver, dict[str, Any]]
    ) -> None:
        caller, receiver, _ = subscribed
        old = receiver.secrets[0]
        new = new_secret()
        receiver.secrets.append(new)
        _subscribe(caller, new, arguments={"account": "assets.checking"})
        _spend(world, "-3.00")
        _deliver(world)
        (request,) = [r for r in receiver.requests if "type" not in json.loads(r.content)]
        assert len(request.headers["webhook-signature"].split(" ")) == 2
        assert standard_webhooks_verify(old, request.headers, request.content)
        assert standard_webhooks_verify(new, request.headers, request.content)

    def test_revoked_token_delivers_nothing_more(
        self, world: TestClient, subscribed: tuple[service.Caller, Receiver, dict[str, Any]]
    ) -> None:
        caller, receiver, _ = subscribed
        _spend(world, "-1.00")
        assert world.delete(f"/tokens/{caller.token_id}").status_code == 200
        _spend(world, "-2.00")
        stats = _deliver(world)
        assert stats["delivered"] == 0
        assert receiver.bodies() == []
        (terminated,) = receiver.bodies("terminated")
        assert terminated["error"]["code"] == service.FORBIDDEN
        (row,) = world.get("/events/subscriptions", params={"include_ended": True}).json()
        assert row["status"] == "ended" and row["end_reason"] == "revoked"
        # Subscribing again with the revoked token is refused at the edge:
        # the token no longer authenticates; here the service sees the scope.

    def test_expired_lease_ends_silently(
        self,
        world: TestClient,
        subscribed: tuple[service.Caller, Receiver, dict[str, Any]],
        migrated_engine: Engine,
    ) -> None:
        _, receiver, _ = subscribed
        with migrated_engine.begin() as conn:
            conn.execute(
                text("UPDATE event_subscriptions SET expires_at = now() - interval '1 minute'")
            )
        _spend(world, "-1.00")
        _deliver(world)
        assert receiver.requests == []
        (row,) = world.get("/events/subscriptions", params={"include_ended": True}).json()
        assert row["end_reason"] == "expired"

    def test_origin_removed_from_allowlist_stops_delivery(
        self, world: TestClient, subscribed: tuple[service.Caller, Receiver, dict[str, Any]]
    ) -> None:
        _, receiver, _ = subscribed
        _allow(world)
        _spend(world, "-1.00")
        _deliver(world)
        assert receiver.requests == []
        (row,) = world.get("/events/subscriptions", params={"include_ended": True}).json()
        assert row["end_reason"] == "destination_not_allowed"

    def test_unsubscribe_stops_delivery_and_is_idempotent(
        self, world: TestClient, subscribed: tuple[service.Caller, Receiver, dict[str, Any]]
    ) -> None:
        caller, receiver, _ = subscribed
        args = {"account": "assets.checking"}
        delivery = {"url": URL}
        with purser.db.get_sessionmaker()() as session:
            assert (
                service.unsubscribe(
                    session, caller, name="transaction.posted", arguments=args, delivery=delivery
                )
                == {}
            )
            session.commit()
        with purser.db.get_sessionmaker()() as session:
            assert (
                service.unsubscribe(
                    session, caller, name="transaction.posted", arguments=args, delivery=delivery
                )
                == {}
            )
            err = _error(
                lambda: service.unsubscribe(
                    session, caller, name="transaction.posted", arguments={}, delivery=delivery
                )
            )
            assert err.code == service.NOT_FOUND
        _spend(world, "-1.00")
        _deliver(world)
        assert receiver.bodies() == []


class TestAdmin:
    def test_list_and_remove(
        self, world: TestClient, subscribed: tuple[service.Caller, Receiver, dict[str, Any]]
    ) -> None:
        _, receiver, sub = subscribed
        (row,) = world.get("/events/subscriptions").json()
        assert row["handle"] == sub["id"]
        assert row["event"] == "transaction.posted" and row["origin"] == ORIGIN
        assert row["token_name"] == "agent" and row["arguments"] == {"account": "assets.checking"}
        assert "hooks" not in json.dumps(row)  # the callback path stays encrypted
        assert world.delete(f"/events/subscriptions/{row['id']}").json() == {"status": "ended"}
        assert receiver.bodies("terminated")[0]["error"]["data"]["reason"] == "removed by an admin"
        assert world.get("/events/subscriptions").json() == []
        assert world.delete(f"/events/subscriptions/{row['id']}").status_code == 404

    def test_admin_only(self, world: TestClient) -> None:
        raw = world.post("/tokens", json={"name": "r", "scopes": ["read"]}).json()["token"]
        resp = world.get("/events/subscriptions", headers={"Authorization": f"Bearer {raw}"})
        assert resp.status_code == 403

    def test_mutations_are_audited(
        self,
        world: TestClient,
        subscribed: tuple[service.Caller, Receiver, dict[str, Any]],
        migrated_engine: Engine,
    ) -> None:
        (row,) = world.get("/events/subscriptions").json()
        world.delete(f"/events/subscriptions/{row['id']}")
        with migrated_engine.connect() as conn:
            actions = (
                conn.execute(
                    text(
                        "SELECT action FROM audit_log"
                        " WHERE entity_type = 'event_subscription' ORDER BY at"
                    )
                )
                .scalars()
                .all()
            )
        assert actions == ["event_subscription.create", "event_subscription.end"]


def _due_now(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE webhook_deliveries SET next_attempt_at = now() WHERE status = 'pending'")
        )


def _db_now() -> Any:
    with purser.db.get_sessionmaker()() as session:
        return service.db_now(session)
