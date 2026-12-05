"""Receivers agents asked for (#781, decision 159): a refused
``events/subscribe`` is recorded, an admin allows it with one click (the web
UI's session or a token with the admin scope) or dismisses it, and nothing is
ever sent to, or allowed for, an origin just because an agent asked."""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

import purser.db
from purser import event_callback_requests as requests_
from purser import event_subscriptions as service
from tests.event_receiver import Receiver, new_secret

ORIGIN = "https://receiver.example.com"
URL = f"{ORIGIN}/hooks/purser"
ROUTE = "/events/callback-requests"


def _token(client: TestClient, name: str = "my-agent", scopes: list[str] | None = None) -> Any:
    body = client.post("/tokens", json={"name": name, "scopes": scopes or ["read"]}).json()
    caller = service.Caller(token_id=uuid.UUID(body["id"]), scopes=tuple(body["scopes"]))
    return caller, body["token"]


def _subscribe(caller: service.Caller, secret: str, url: str = URL) -> dict[str, Any]:
    request = service.SubscribeRequest(
        name="transaction.posted",
        arguments={},
        delivery={"mode": "webhook", "url": url, "secret": secret},
    )
    return service.subscribe(purser.db.get_sessionmaker(), caller, request)


def _refused(caller: service.Caller, url: str = URL) -> dict[str, Any]:
    with pytest.raises(service.EventsError) as caught:
        _subscribe(caller, new_secret(), url)
    assert caught.value.code == service.FORBIDDEN
    data = caught.value.data
    assert data is not None
    return data


def _pending(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    resp = client.get(ROUTE, params=params)
    assert resp.status_code == 200, resp.text
    rows: list[dict[str, Any]] = resp.json()
    return rows


def _origins(client: TestClient) -> list[str]:
    values: list[str] = client.get("/config").json()["values"]["event_callback_origins"]
    return values


def _actions(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT action FROM audit_log"
                    " WHERE entity_type = 'event_callback_request' ORDER BY at"
                )
            ).scalars()
        )


class TestARefusedSubscribeIsRecorded:
    def test_one_request_per_token_and_origin_and_nothing_is_sent(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller, _ = _token(admin_client)
        receiver = Receiver(new_secret())
        receiver.install(monkeypatch)

        data = _refused(caller)
        assert data["reason"] == "callback origin not allowed"
        assert data["origin"] == ORIGIN
        assert data["approval"] == "requested"
        # What the agent tells the person, and what an admin token can call.
        assert "Settings > Agents & API > Events" in data["hint"]
        assert f"POST /events/callback-requests/{data['request']}/approve" in data["hint"]

        # Another path on the same origin, and a repeat: still one request.
        again = _refused(caller, f"{ORIGIN}/other/path")
        assert again["request"] == data["request"]
        [row] = _pending(admin_client)
        assert row["id"] == data["request"]
        assert row["origin"] == ORIGIN
        assert row["token_name"] == "my-agent"
        assert row["status"] == "pending"
        assert row["asks"] == 2
        # Asking allows nothing and sends nothing.
        assert _origins(admin_client) == []
        assert receiver.requests == []

    def test_each_token_and_each_origin_is_its_own_request(self, admin_client: TestClient) -> None:
        first, _ = _token(admin_client, "first-agent")
        second, _ = _token(admin_client, "second-agent")
        _refused(first)
        _refused(second)
        _refused(first, "https://receiver.example.com:8443/h")
        rows = _pending(admin_client)
        assert sorted((r["token_name"], r["origin"]) for r in rows) == [
            ("first-agent", ORIGIN),
            ("first-agent", "https://receiver.example.com:8443"),
            ("second-agent", ORIGIN),
        ]

    def test_a_token_cannot_fill_the_list(self, admin_client: TestClient) -> None:
        caller, _ = _token(admin_client)
        for n in range(requests_.MAX_PER_TOKEN):
            assert _refused(caller, f"https://r{n}.example.com/h")["approval"] == "requested"
        over = _refused(caller, "https://one-too-many.example.com/h")
        assert over["approval"] == "not_recorded"
        assert "request" not in over
        assert "at most 5 receivers waiting or dismissed" in over["hint"]
        assert len(_pending(admin_client)) == requests_.MAX_PER_TOKEN
        # One already recorded still counts as a repeat, not as a new one.
        assert _refused(caller, "https://r0.example.com/h")["approval"] == "requested"

    @pytest.mark.parametrize(
        "origin",
        [
            "https://xn--e1afmkfd.example.com",  # an internationalized name as a client sends it
            "https://192.0.2.30:8443",
        ],
    )
    def test_plain_origins_are_recordable(self, origin: str) -> None:
        assert requests_.recordable(origin)

    @pytest.mark.parametrize(
        "origin",
        [
            "https://\u0440eceiver.example.com",  # a Cyrillic letter in a familiar name
            "https://" + "a" * 300 + ".example.com",
            "",
        ],
    )
    def test_a_lookalike_or_oversized_origin_is_never_shown_for_approval(self, origin: str) -> None:
        assert not requests_.recordable(origin)

    def test_a_lookalike_origin_is_refused_unrecorded(self, admin_client: TestClient) -> None:
        caller, _ = _token(admin_client)
        data = _refused(caller, "https://\u0440eceiver.example.com/h")
        assert data["approval"] == "not_recorded"
        assert _pending(admin_client) == []

    def test_a_request_nobody_repeats_lapses(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        caller, _ = _token(admin_client)
        _refused(caller)
        with migrated_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE event_callback_requests SET last_asked_at = now() - interval '31 days'"
                )
            )
        assert _pending(admin_client) == []
        # The next ask by anyone clears it out; the count starts again.
        _refused(caller)
        [row] = _pending(admin_client)
        assert row["asks"] == 1


class TestAllow:
    def test_allowing_adds_the_origin_and_the_agent_can_subscribe(
        self, admin_client: TestClient, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        caller, _ = _token(admin_client)
        secret = new_secret()
        Receiver(secret).install(monkeypatch)
        request_id = _refused(caller)["request"]

        resp = admin_client.post(f"{ROUTE}/{request_id}/approve")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"origin": ORIGIN, "origins": [ORIGIN], "added": True}
        assert _origins(admin_client) == [ORIGIN]
        assert _pending(admin_client, include_dismissed=True) == []
        assert _subscribe(caller, secret)["id"].startswith("sub_")
        assert _actions(migrated_engine) == [
            "event_callback_request.create",
            "event_callback_request.approve",
        ]
        # Done once: the request is gone.
        assert admin_client.post(f"{ROUTE}/{request_id}/approve").status_code == 404

    def test_allowing_keeps_the_origins_already_listed(self, admin_client: TestClient) -> None:
        other = "https://agent-gateway.example.com"
        assert (
            admin_client.put("/config", json={"event_callback_origins": [other]}).status_code == 200
        )
        caller, _ = _token(admin_client)
        request_id = _refused(caller)["request"]
        body = admin_client.post(f"{ROUTE}/{request_id}/approve").json()
        assert body["origins"] == [other, ORIGIN]
        assert _origins(admin_client) == [other, ORIGIN]

    def test_allowing_keeps_the_environments_list(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The override the approval writes replaces the environment's list,
        so it has to carry that list forward."""
        from purser import appsettings
        from purser.config import get_settings

        monkeypatch.setenv("PURSER_EVENT_CALLBACK_ORIGINS", "https://from-env.example.com")
        get_settings.cache_clear()
        appsettings.invalidate()
        try:
            caller, _ = _token(admin_client)
            request_id = _refused(caller)["request"]
            body = admin_client.post(f"{ROUTE}/{request_id}/approve").json()
            assert body["origins"] == ["https://from-env.example.com", ORIGIN]
        finally:
            monkeypatch.undo()
            get_settings.cache_clear()
            appsettings.invalidate()

    def test_allowing_one_origin_settles_every_token_that_asked_for_it(
        self, admin_client: TestClient
    ) -> None:
        first, _ = _token(admin_client, "first-agent")
        second, _ = _token(admin_client, "second-agent")
        request_id = _refused(first)["request"]
        _refused(second)
        _refused(second, "https://elsewhere.example.com/h")
        assert admin_client.post(f"{ROUTE}/{request_id}/approve").status_code == 200
        assert [(r["token_name"], r["origin"]) for r in _pending(admin_client)] == [
            ("second-agent", "https://elsewhere.example.com")
        ]

    def test_an_origin_typed_in_meanwhile_is_not_added_twice(
        self, admin_client: TestClient
    ) -> None:
        caller, _ = _token(admin_client)
        request_id = _refused(caller)["request"]
        admin_client.put("/config", json={"event_callback_origins": [ORIGIN]})
        body = admin_client.post(f"{ROUTE}/{request_id}/approve").json()
        assert body == {"origin": ORIGIN, "origins": [ORIGIN], "added": False}
        assert _pending(admin_client) == []


class TestDismiss:
    def test_a_dismissed_request_stays_dismissed_when_asked_again(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        caller, _ = _token(admin_client)
        request_id = _refused(caller)["request"]

        resp = admin_client.delete(f"{ROUTE}/{request_id}")
        assert resp.status_code == 200 and resp.json() == {"status": "dismissed"}
        assert _pending(admin_client) == []
        assert _origins(admin_client) == []

        again = _refused(caller)
        assert again["approval"] == "dismissed"
        assert "Do not ask for it again" in again["hint"]
        assert _pending(admin_client) == []
        [row] = _pending(admin_client, include_dismissed=True)
        assert row["status"] == "dismissed" and row["asks"] == 2
        assert _actions(migrated_engine) == [
            "event_callback_request.create",
            "event_callback_request.dismiss",
        ]
        # Dismissing twice is not a thing; changing one's mind is.
        assert admin_client.delete(f"{ROUTE}/{request_id}").status_code == 404
        assert admin_client.post(f"{ROUTE}/{request_id}/approve").status_code == 200
        assert _origins(admin_client) == [ORIGIN]

    def test_a_wildcard_origin_is_never_recorded(self, admin_client: TestClient) -> None:
        """A wildcard can never be allowed (#871), so it is not offered."""
        caller, _ = _token(admin_client)
        data = _refused(caller, "https://*.example.com/hook")
        assert data["approval"] == "not_recorded"
        assert _pending(admin_client) == []

    def test_allowing_a_stored_wildcard_answers_422_with_the_reason(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        """A request kept before wildcards were refused (#871): a clear
        refusal, not a server error, and the list is unchanged."""
        caller, _ = _token(admin_client)
        with migrated_engine.begin() as conn:
            request_id = conn.execute(
                text(
                    "INSERT INTO event_callback_requests (token_id, origin)"
                    " VALUES (:t, 'https://*.example.com') RETURNING id"
                ),
                {"t": caller.token_id},
            ).scalar_one()
        resp = admin_client.post(f"{ROUTE}/{request_id}/approve")
        assert resp.status_code == 422, resp.text
        assert "wildcard" in resp.json()["detail"]
        assert _origins(admin_client) == []
        # The person can still dismiss it.
        assert admin_client.delete(f"{ROUTE}/{request_id}").status_code == 200

    def test_unknown_ids_are_404(self, admin_client: TestClient) -> None:
        missing = uuid.uuid4()
        assert admin_client.post(f"{ROUTE}/{missing}/approve").status_code == 404
        assert admin_client.delete(f"{ROUTE}/{missing}").status_code == 404


class TestWhoMayDecide:
    def test_a_token_with_the_admin_scope_can_allow(
        self, admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The owner's addition (2026-11-29): an agent given the admin scope
        finishes the setup itself, with the id its refusal named."""
        caller, raw = _token(admin_client, "ops-agent", ["read", "write", "admin"])
        secret = new_secret()
        Receiver(secret).install(monkeypatch)
        request_id = _refused(caller)["request"]
        bearer = {"Authorization": f"Bearer {raw}"}

        listed = admin_client.get(ROUTE, headers=bearer)
        assert [r["id"] for r in listed.json()] == [request_id]
        assert admin_client.post(f"{ROUTE}/{request_id}/approve", headers=bearer).status_code == 200
        assert _subscribe(caller, secret)["id"].startswith("sub_")

    @pytest.mark.parametrize("scopes", [["read"], ["read", "write"]])
    def test_an_agent_without_admin_cannot_allow_its_own_request(
        self, admin_client: TestClient, scopes: list[str]
    ) -> None:
        caller, raw = _token(admin_client, "my-agent", scopes)
        request_id = _refused(caller)["request"]
        bearer = {"Authorization": f"Bearer {raw}"}
        assert admin_client.get(ROUTE, headers=bearer).status_code == 403
        assert admin_client.post(f"{ROUTE}/{request_id}/approve", headers=bearer).status_code == 403
        assert admin_client.delete(f"{ROUTE}/{request_id}", headers=bearer).status_code == 403
        assert _origins(admin_client) == []
        assert len(_pending(admin_client)) == 1

    def test_unauthenticated_gets_401(self, clean_db: None, client: TestClient) -> None:
        assert client.get(ROUTE).status_code == 401
        assert client.post(f"{ROUTE}/{uuid.uuid4()}/approve").status_code == 401

    def test_revoking_the_token_removes_its_requests(self, admin_client: TestClient) -> None:
        caller, _ = _token(admin_client)
        _refused(caller)
        assert admin_client.delete(f"/tokens/{caller.token_id}").status_code in (200, 204)
        assert _pending(admin_client, include_dismissed=True) == []
