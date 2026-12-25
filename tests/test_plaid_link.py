"""Plaid keys, Hosted Link sessions, repair and removal (#688 slice 1b),
through the REST API.

No test reaches Plaid: ``tests/plaid_fake.py`` answers every call. Covered:
the keys are write-only and take admin scope, a sign-in or a token, while
every link route needs a person's sign-in (decision 206); the link state
machine (confirm first, waiting, linked, exited, expired, failed exchange,
the same login twice); a repair never exchanges; removal; and no key,
token or hosted URL in any log line, audit row, event or response that is
not the one place it belongs."""

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from purser import crypto
from purser.feed import plaid_link
from purser.feed.providers import plaid as plaid_provider
from purser.models import (
    Account,
    AuditLog,
    Connection,
    Event,
    PlaidItem,
    PlaidLinkSession,
    RawFetch,
)
from tests import plaid_fake as fake
from tests.conftest import today
from tests.people import add_person
from tests.plaid_fake import plaid_enabled  # noqa: F401 (fixture)
from tests.test_browser_grant import _approved, _member_with_devices
from tests.test_oauth_grants import _bearer, _signed_in

pytestmark = pytest.mark.usefixtures("plaid_enabled")

KEYS_BODY = {"client_id": fake.CLIENT_ID, "secret": fake.SECRET, "environment": "sandbox"}
URL = "https://secure.plaid.com/hl/test-mark"
LINK_TOKEN = "link-sandbox-test-mark"
PUBLIC_TOKEN = "public-sandbox-test-mark"
BEARERS = (fake.CLIENT_ID, fake.SECRET, fake.ACCESS_TOKEN_MARK, PUBLIC_TOKEN, LINK_TOKEN, URL)


@pytest.fixture
def plaid(
    admin_client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> fake.FakePlaid:
    fake.clear_plaid(db_session)
    # Item ids are unique for good (plaid_items keeps removed links), and the
    # connections earlier tests made survive reset_db: one id per test.
    return fake.FakePlaid().standard(item_id=f"item-{uuid.uuid4().hex[:12]}").install(monkeypatch)


@pytest.fixture
def keyed(admin_client: TestClient, plaid: fake.FakePlaid) -> TestClient:
    assert admin_client.put("/plaid/keys", json=KEYS_BODY).status_code == 200
    return admin_client


def admin_token_headers(client: TestClient) -> dict[str, str]:
    minted = client.post("/tokens", json={"name": "agent", "scopes": ["read", "write", "admin"]})
    assert minted.status_code == 201, minted.text
    return {"Authorization": f"Bearer {minted.json()['token']}"}


def start(client: TestClient) -> dict:
    resp = client.post("/plaid/links", json={"purpose": "new", "confirm": True})
    assert resp.status_code == 201, resp.text
    return resp.json()


def link_one(client: TestClient) -> str:
    """A finished new link; returns its connection id."""
    started = start(client)
    polled = client.post(f"/plaid/links/{started['id']}/poll").json()
    assert polled["state"] == "linked", polled
    return polled["connection_id"]


class TestMaskOnlyForAnAdministratorsSignIn:
    def test_discovery_shows_the_mask_to_a_sign_in_never_to_a_token(
        self, keyed: TestClient
    ) -> None:
        """Plaid's mask (#961) tells two accounts with one name apart while
        an administrator maps them. No API token gets it, an admin one
        included, and no name carries it."""
        connection_id = link_one(keyed)
        browser = {
            d["external_id"]: d
            for d in keyed.get(f"/connections/{connection_id}/discovered").json()
        }
        assert browser["acct-ira"]["name"] == "Example IRA"
        assert browser["acct-ira"]["mask"] == fake.IRA_MASK
        assert browser["acct-401k"]["mask"] == fake.K401_MASK
        headers = admin_token_headers(keyed)
        token = keyed.get(f"/connections/{connection_id}/discovered", headers=headers)
        assert token.status_code == 200
        assert {d["mask"] for d in token.json()} == {None}
        assert {d["name"] for d in token.json()} == {"Example IRA", "Example 401k"}
        inventory = keyed.get("/connections/inventory", headers=headers)
        assert inventory.status_code == 200
        assert fake.mask_leaks(inventory.text, ids=False) == []

    def test_a_native_app_gets_the_mask_when_its_person_approved_it_as_administrator(
        self, keyed: TestClient
    ) -> None:
        """A device approved for an administrator's role maps accounts like the
        browser (decisions 420 and 438). Without that approval, or for a
        member, it cannot read the list at all."""
        url = f"/connections/{link_one(keyed)}/discovered"
        app = TestClient(keyed.app)  # the native app's own HTTP client: no cookie
        approved = app.get(url, headers=_bearer(_approved(keyed)["access_token"]))
        assert approved.status_code == 200, approved.text
        masks = {d["external_id"]: d["mask"] for d in approved.json()}
        assert masks["acct-ira"] == fake.IRA_MASK
        assert masks["acct-401k"] == fake.K401_MASK

        member, _ = _member_with_devices(keyed)
        for tokens in (_signed_in(keyed), _approved(member)):
            refused = app.get(url, headers=_bearer(tokens["access_token"]))
            assert refused.status_code == 403, refused.text
            assert fake.mask_leaks(refused.text, ids=False) == []

    @pytest.mark.parametrize("scopes", [["read"], ["read", "write"], ["admin"]])
    def test_an_api_token_never_gets_the_mask(self, keyed: TestClient, scopes: list[str]) -> None:
        connection_id = link_one(keyed)
        minted = keyed.post("/tokens", json={"name": "agent", "scopes": scopes}).json()
        answer = TestClient(keyed.app).get(
            f"/connections/{connection_id}/discovered", headers=_bearer(minted["token"])
        )
        if "admin" in scopes:
            assert answer.status_code == 200, answer.text
            assert {d["mask"] for d in answer.json()} == {None}
        else:
            assert answer.status_code == 403, answer.text
        assert fake.mask_leaks(answer.text, ids=False) == []

    def test_keys_a_header_cannot_carry_are_refused(self, keyed: TestClient) -> None:
        resp = keyed.put("/plaid/keys", json={**KEYS_BODY, "secret": "s\u00e9cret-value"})
        assert resp.status_code == 422 and "printable ASCII" in resp.text
        assert "s\u00e9cret-value" not in resp.text


class TestKeys:
    def test_keys_are_write_only_and_masked_in_the_audit(
        self, keyed: TestClient, db_session: Session
    ) -> None:
        status = keyed.get("/plaid").json()
        assert status["configured"] is True
        assert status["environment"] == "sandbox"
        assert status["client_id_set"] and status["secret_set"]
        for resp in (keyed.get("/plaid"), keyed.get("/config")):
            assert fake.SECRET not in resp.text and fake.CLIENT_ID not in resp.text
        row = (
            db_session.execute(
                select(AuditLog)
                .where(AuditLog.action == "config.update")
                .order_by(AuditLog.at.desc())
            )
            .scalars()
            .first()
        )
        assert row is not None
        after = row.before_after["after"]
        assert after["plaid_secret"] == "set" and after["plaid_client_id"] == "set"
        assert after["plaid_environment"] == "sandbox"
        raw = db_session.execute(
            text("SELECT value, value_enc FROM app_settings WHERE key = 'plaid_secret'")
        ).one()
        assert raw.value is None and fake.SECRET.encode() not in bytes(raw.value_enc)

    def test_an_admin_token_sets_tests_and_removes_the_keys_but_never_links(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        """Decision 206: the keys take admin scope, so an administrator may
        script them with an admin API token; every link route stays an
        administrator's own browser sign-in."""
        from tests.test_identity import _second_client

        headers = admin_token_headers(keyed)
        with _second_client(keyed) as script:  # the token alone, no session cookie
            assert script.get("/plaid", headers=headers).status_code == 200  # admin read
            assert script.delete("/plaid/keys", headers=headers).status_code == 200
            assert keyed.get("/plaid").json()["configured"] is False
            resp = script.put("/plaid/keys", json=KEYS_BODY, headers=headers)
            assert resp.status_code == 200, resp.text
            assert fake.SECRET not in resp.text and fake.CLIENT_ID not in resp.text
            calls = len(plaid.calls)
            tested = script.post("/plaid/keys/test", headers=headers)
            assert tested.json() == {"ok": True, "environment": "sandbox", "error_code": None}
            assert len(plaid.calls) == calls + 1
            assert plaid.hosts[-1] == "https://sandbox.plaid.com"
            # Every link route refuses the token: starting, reading and polling a
            # session, and removing a link.
            connection_id = link_one(keyed)
            session_id = start(keyed)["id"]
            for method, path, body in (
                ("POST", "/plaid/links", {"purpose": "new", "confirm": True}),
                ("GET", f"/plaid/links/{session_id}", None),
                ("POST", f"/plaid/links/{session_id}/poll", None),
                ("POST", f"/plaid/connections/{connection_id}/remove", {"confirm": True}),
            ):
                resp = script.request(method, path, json=body, headers=headers)
                assert resp.status_code == 403, (path, resp.text)
                assert URL not in resp.text
        # Nor through /config, which an admin token may write.
        assert keyed.delete("/config/plaid_secret", headers=headers).status_code == 404
        resp = keyed.put("/config", json={"plaid_secret": "x"}, headers=headers)
        assert resp.status_code == 422
        assert plaid.count("/link/token/create") == 2  # the session's two; none for the token

    def test_only_admin_scope_touches_the_keys(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        """Read and write tokens and a member's session are refused on every
        key route, and nothing reaches Plaid."""
        from tests.test_identity import MEMBER, _second_client

        minted = keyed.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        agent = {"Authorization": f"Bearer {minted.json()['token']}"}
        reader = keyed.post("/tokens", json={"name": "reader", "scopes": ["read"]})
        read_only = {"Authorization": f"Bearer {reader.json()['token']}"}
        add_person(**MEMBER)
        calls = len(plaid.calls)
        with _second_client(keyed) as member, _second_client(keyed) as script:
            assert member.post("/auth/login", json=MEMBER).status_code == 200
            for client, headers in ((script, agent), (script, read_only), (member, {})):
                for method, path, body in (
                    ("PUT", "/plaid/keys", KEYS_BODY),
                    ("DELETE", "/plaid/keys", None),
                    ("POST", "/plaid/keys/test", None),
                ):
                    resp = client.request(method, path, json=body, headers=headers)
                    assert resp.status_code == 403, (path, resp.text)
        assert len(plaid.calls) == calls
        assert keyed.get("/plaid").json()["configured"] is True

    def test_reader_and_writer_tokens_cannot_read_plaid_status(self, keyed: TestClient) -> None:
        minted = keyed.post("/tokens", json={"name": "agent", "scopes": ["read", "write"]})
        headers = {"Authorization": f"Bearer {minted.json()['token']}"}
        assert keyed.get("/plaid", headers=headers).status_code == 403

    def test_test_keys(self, keyed: TestClient, plaid: fake.FakePlaid) -> None:
        assert keyed.post("/plaid/keys/test").json() == {
            "ok": True,
            "environment": "sandbox",
            "error_code": None,
        }
        plaid.answer(
            "/institutions/get", fake.error_body("INVALID_INPUT", "INVALID_API_KEYS"), status=400
        )
        assert keyed.post("/plaid/keys/test").json()["error_code"] == "INVALID_API_KEYS"
        assert set(plaid.hosts) == {"https://sandbox.plaid.com"}

    def test_environment_cannot_change_while_a_link_exists(self, keyed: TestClient) -> None:
        link_one(keyed)
        resp = keyed.put("/plaid/keys", json={**KEYS_BODY, "environment": "production"})
        assert resp.status_code == 409
        assert keyed.delete("/plaid/keys").status_code == 409
        # New keys for the same environment are fine.
        assert keyed.put("/plaid/keys", json=KEYS_BODY).status_code == 200

    def test_production_keys_call_the_production_host(
        self, admin_client: TestClient, plaid: fake.FakePlaid
    ) -> None:
        body = {**KEYS_BODY, "environment": "production"}
        assert admin_client.put("/plaid/keys", json=body).status_code == 200
        admin_client.post("/plaid/keys/test")
        assert plaid.hosts == ["https://production.plaid.com"]
        assert (
            admin_client.put("/plaid/keys", json={**body, "environment": "development"}).status_code
            == 422
        )


class TestLinking:
    def test_confirmation_comes_before_the_session(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        resp = keyed.post("/plaid/links", json={"purpose": "new"})
        assert resp.status_code == 422
        assert "confirm" in resp.json()["detail"]
        assert plaid.count("/link/token/create") == 0

    def test_link_finishes_exchanges_and_syncs(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        plaid.answer("/link/token/get", fake.link_token_get(finished=False))
        started = start(keyed)
        assert started["url"] == URL and started["state"] == "waiting"
        (_endpoint, _headers, body) = next(c for c in plaid.calls if c[0] == "/link/token/create")
        assert body["products"] == ["investments"]
        assert body["additional_consented_products"] == ["transactions", "liabilities"]
        assert body["transactions"] == {"days_requested": 730}
        assert body["hosted_link"] == {"url_lifetime_seconds": 1800}
        assert body["country_codes"] == ["US", "CA"]
        assert "access_token" not in body and "webhook" not in body and "redirect_uri" not in body
        # Still waiting: the URL again for the sign-in that started it.
        waiting = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert waiting["state"] == "waiting" and waiting["url"] == URL
        # One new link at a time.
        again = keyed.post("/plaid/links", json={"purpose": "new", "confirm": True})
        assert again.status_code == 409

        plaid.answer("/link/token/get", fake.link_token_get())
        done = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert done["state"] == "linked"
        assert done["url"] is None
        assert done["institution"] == fake.INSTITUTION and done["accounts"] == 2
        connection = db_session.get(Connection, done["connection_id"])
        assert connection is not None and connection.provider == "plaid"
        assert crypto.decrypt(connection.credential_enc) == fake.ACCESS_TOKEN_MARK
        assert fake.ACCESS_TOKEN_MARK.encode() not in bytes(connection.credential_enc)
        item = db_session.get(PlaidItem, connection.id)
        assert item is not None and item.item_id.startswith("item-")
        assert item.environment == "sandbox" and item.products == ["investments"]
        assert item.billed_products == ["investments"]  # from the first sync's /item/get
        row = db_session.get(PlaidLinkSession, done["id"])
        assert row is not None and row.link_token is None and row.hosted_url is None
        assert plaid.count("/item/public_token/exchange") == 1
        assert plaid.count("/investments/holdings/get") == 1  # the first sync
        # Polling a finished session asks Plaid nothing more.
        keyed.post(f"/plaid/links/{started['id']}/poll")
        assert plaid.count("/item/public_token/exchange") == 1
        status = keyed.get("/plaid").json()
        assert status["counts"] == {"linked": 1, "active": 1, "unexchanged": 0}
        assert [i["institution"] for i in status["items"]] == [fake.INSTITUTION]

    def test_another_sign_in_never_gets_the_url(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        plaid.answer("/link/token/get", fake.link_token_get(finished=False))
        started = start(keyed)
        view = plaid_link.session_view(db_session.get(PlaidLinkSession, started["id"]), None)
        assert view["url"] is None
        assert all(s["url"] is None for s in keyed.get("/plaid").json()["sessions"])

    def test_an_exit_is_recorded_and_counted(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        plaid.answer("/link/token/get", fake.link_token_get(public_token=None))
        started = start(keyed)
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "exited"
        assert ended["outcome"] == "requires_credentials"
        assert ended["institution"] == fake.INSTITUTION and ended["finished_at"]
        assert plaid.count("/item/public_token/exchange") == 0
        assert keyed.get("/plaid").json()["counts"]["unexchanged"] == 1

    def test_an_unopened_session_expires(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        plaid.answer("/link/token/get", fake.link_token_get(finished=False))
        started = start(keyed)
        db_session.execute(
            update(PlaidLinkSession)
            .where(PlaidLinkSession.id == started["id"])
            .values(expires_at=datetime.now(UTC) - timedelta(hours=1))
        )
        db_session.commit()
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "expired" and ended["outcome"] == "url_expired"
        # Unopened: no institution, so it is not counted as maybe spent.
        assert keyed.get("/plaid").json()["counts"]["unexchanged"] == 0

    def test_a_failed_exchange_is_recorded(self, keyed: TestClient, plaid: fake.FakePlaid) -> None:
        plaid.answer(
            "/item/public_token/exchange",
            fake.error_body("INVALID_INPUT", "INVALID_PUBLIC_TOKEN"),
            status=400,
        )
        started = start(keyed)
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "failed" and ended["outcome"] == "INVALID_PUBLIC_TOKEN"
        assert ended["connection_id"] is None
        assert fake.ACCESS_TOKEN_MARK not in json.dumps(ended)

    def test_the_same_login_twice_is_not_exchanged(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        first = link_one(keyed)
        started = start(keyed)
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "duplicate" and ended["outcome"] == "already_linked"
        assert ended["connection_id"] == first
        assert plaid.count("/item/public_token/exchange") == 1

    def test_another_login_at_the_same_institution_is_linked(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        link_one(keyed)
        plaid.answer(
            "/link/token/get",
            fake.link_token_get(
                accounts=[
                    {
                        "id": "acct-other",
                        "name": "Other IRA",
                        "mask": "3333",
                        "type": "investment",
                        "subtype": "ira",
                    }
                ]
            ),
        )
        plaid.answer(
            "/item/public_token/exchange",
            {
                "access_token": fake.ACCESS_TOKEN_MARK + "-2",
                "item_id": "item-example-2",
                "request_id": "r",
            },
        )
        started = start(keyed)
        assert keyed.post(f"/plaid/links/{started['id']}/poll").json()["state"] == "linked"

    def test_the_scheduler_job_finishes_a_session_with_the_page_closed(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        started = start(keyed)
        plaid_link.advance_open()
        db_session.expire_all()
        row = db_session.get(PlaidLinkSession, started["id"])
        assert row is not None and row.state == "linked"


class TestRepair:
    def test_repair_uses_update_mode_and_never_exchanges(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection_id = link_one(keyed)
        before = bytes(db_session.get(Connection, connection_id).credential_enc)
        resp = keyed.post(
            "/plaid/links", json={"purpose": "repair", "connection_id": connection_id}
        )
        assert resp.status_code == 201, resp.text
        create_calls = [c for c in plaid.calls if c[0] == "/link/token/create"]
        body = create_calls[-1][2]
        assert body["access_token"] == fake.ACCESS_TOKEN_MARK
        assert "products" not in body and "additional_consented_products" not in body
        # The finished update session still carries a public token: ignored.
        ended = keyed.post(f"/plaid/links/{resp.json()['id']}/poll").json()
        assert ended["state"] == "repaired"
        assert ended["connection_id"] == connection_id
        assert plaid.count("/item/public_token/exchange") == 1  # the link's, not the repair's
        db_session.expire_all()
        assert bytes(db_session.get(Connection, connection_id).credential_enc) == before
        assert keyed.get("/plaid").json()["counts"]["linked"] == 1
        audit = (
            db_session.execute(select(AuditLog).where(AuditLog.action == "connection.repair"))
            .scalars()
            .all()
        )
        assert len(audit) == 1

    def test_repair_refuses_a_simplefin_or_unknown_connection(self, keyed: TestClient) -> None:
        resp = keyed.post(
            "/plaid/links",
            json={"purpose": "repair", "connection_id": "00000000-0000-0000-0000-000000000000"},
        )
        assert resp.status_code == 422
        assert keyed.post("/plaid/links", json={"purpose": "repair"}).status_code == 422


class TestRemoveAndRotate:
    def test_remove_unmaps_keeps_history_and_the_count(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        from purser.feed import service

        connection_id = link_one(keyed)
        account = service.map_account(
            db_session,
            connection_id=connection_id,
            external_id="acct-ira",
            create={"name": "IRA", "type": "brokerage"},
            actor_token_id=None,
        )
        db_session.commit()
        resp = keyed.post(f"/plaid/connections/{connection_id}/remove", json={})
        assert resp.status_code == 422  # confirm first
        resp = keyed.post(f"/plaid/connections/{connection_id}/remove", json={"confirm": True})
        assert resp.status_code == 200, resp.text
        assert resp.json()["plaid"] == "removed"
        assert resp.json()["unmapped_accounts"] == [account.path]
        assert plaid.count("/item/remove") == 1
        db_session.expire_all()
        connection = db_session.get(Connection, connection_id)
        assert connection.status == "disabled" and connection.credential_enc is None
        kept = db_session.get(Account, account.id)
        assert kept.connection_id is None and kept.external_id is None and kept.closed_at is None
        assert db_session.get(PlaidItem, connection_id).removed_at is not None
        counts = keyed.get("/plaid").json()["counts"]
        assert counts["linked"] == 1 and counts["active"] == 0
        again = keyed.post(f"/plaid/connections/{connection_id}/remove", json={"confirm": True})
        assert again.status_code == 409
        # A removed link no longer syncs or repairs.
        sync = keyed.post(f"/connections/{connection_id}/sync")
        assert sync.status_code == 422
        repair = keyed.post(
            "/plaid/links", json={"purpose": "repair", "connection_id": connection_id}
        )
        assert repair.status_code == 422

    def test_remove_an_item_plaid_already_lost(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        connection_id = link_one(keyed)
        plaid.answer("/item/remove", fake.error_body("ITEM_ERROR", "ITEM_NOT_FOUND"), status=400)
        resp = keyed.post(f"/plaid/connections/{connection_id}/remove", json={"confirm": True})
        assert resp.json()["plaid"] == "already_gone"

    def test_remove_stops_when_plaid_refuses(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        connection_id = link_one(keyed)
        plaid.answer(
            "/item/remove", fake.error_body("API_ERROR", "INTERNAL_SERVER_ERROR"), status=500
        )
        resp = keyed.post(f"/plaid/connections/{connection_id}/remove", json={"confirm": True})
        assert resp.status_code == 422
        assert keyed.get("/plaid").json()["counts"]["active"] == 1


def test_no_bearer_value_leaks_anywhere(
    keyed: TestClient,
    plaid: fake.FakePlaid,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every key, token and the hosted URL stays out of the log (structlog
    prints to stdout: captured, as is the stdlib log), every column of every
    audit row (the request-audit detail too), every event, every archived
    fetch (decrypted) and every response but the ones that hand a waiting
    session's URL to an administrator, across link, sync (an echoing error
    included), repair, removal and the 409 and 422 refusals."""
    caplog.set_level(logging.DEBUG)
    capsys.readouterr()
    responses = []
    hands_url = []
    started = keyed.post("/plaid/links", json={"purpose": "new", "confirm": True})
    assert URL in started.text  # the one place it belongs
    hands_url.append(started)
    responses.append(keyed.post("/plaid/links", json={"purpose": "new", "confirm": True}))  # 409
    responses.append(keyed.post("/plaid/links", json={"purpose": "new"}))  # 422
    responses.append(keyed.put("/plaid/keys", json={"client_id": fake.CLIENT_ID}))  # 422
    responses.append(keyed.post(f"/plaid/links/{started.json()['id']}/poll"))
    connection_id = responses[-1].json()["connection_id"]
    # The keys by an admin API token (decision 206): set, test, a 422 that
    # names a key, and a removal refused while a link exists.
    token = admin_token_headers(keyed)
    responses.append(keyed.put("/plaid/keys", json=KEYS_BODY, headers=token))
    responses.append(keyed.post("/plaid/keys/test", headers=token))
    responses.append(keyed.put("/plaid/keys", json={"client_id": fake.CLIENT_ID}, headers=token))
    responses.append(keyed.delete("/plaid/keys", headers=token))  # 409
    responses.append(keyed.post(f"/connections/{connection_id}/sync"))
    # Investment transactions (#688 slice 2): history still arriving (its
    # error text echoes the access token), then every page of it.
    plaid.not_ready()
    responses.append(keyed.post(f"/connections/{connection_id}/sync"))
    plaid.history(fake.ira_history(today()))
    responses.append(keyed.post(f"/connections/{connection_id}/sync"))
    assert responses[-1].json()["investment_history"]["status"] == "listed"
    responses.append(keyed.get("/plaid"))
    responses.append(keyed.get("/connections"))
    responses.append(keyed.get("/connections/inventory"))
    responses.append(keyed.get(f"/connections/{connection_id}/discovered"))
    # The fake's error text echoes the access token.
    plaid.answer("/item/get", fake.item_body(error_code="ITEM_LOGIN_REQUIRED"))
    responses.append(keyed.post(f"/connections/{connection_id}/sync"))
    responses.append(
        keyed.post(f"/connections/{connection_id}/refetch", json={"start": "2026-11-01"})
    )
    repair = keyed.post("/plaid/links", json={"purpose": "repair", "connection_id": connection_id})
    hands_url.append(repair)
    responses.append(keyed.get(f"/plaid/links/{repair.json()['id']}"))
    hands_url.append(responses.pop())
    responses.append(
        keyed.post(f"/plaid/connections/{connection_id}/remove", json={"confirm": True})
    )
    responses.append(
        keyed.post(f"/plaid/connections/{connection_id}/remove", json={"confirm": True})
    )  # 409
    assert {r.status_code for r in responses} >= {200, 409, 422}
    for resp in responses:
        for value in BEARERS:
            assert value not in resp.text, (resp.request.url, value)
    for resp in hands_url:  # only the URL, never a token or a key
        for value in BEARERS:
            if value != URL:
                assert value not in resp.text, (resp.request.url, value)
    db_session.expire_all()
    audit_rows = db_session.execute(select(AuditLog)).scalars().all()
    columns = [c.key for c in AuditLog.__mapper__.column_attrs]
    stored = json.dumps(
        [{key: getattr(row, key) for key in columns} for row in audit_rows], default=str
    )
    stored += json.dumps(db_session.execute(select(Event.payload)).scalars().all(), default=str)
    raws = (
        db_session.execute(
            select(RawFetch).where(RawFetch.connection_id == uuid.UUID(connection_id))
        )
        .scalars()
        .all()
    )
    archived = "".join(crypto.decrypt(raw.payload_enc) for raw in raws)
    assert len(raws) >= 2 and plaid_provider.REDACTED in archived
    logged = "\n".join(record.getMessage() + repr(record.__dict__) for record in caplog.records)
    printed = capsys.readouterr()
    logged += printed.out + printed.err
    assert "plaid" in logged.lower()  # the capture saw Purser's own lines
    for value in BEARERS:
        assert value not in stored, value
        assert value not in archived, value
        assert value not in logged, value


class TestReviewFixes:
    """The review of PR #882: one waiting link, the access token committed
    at once, a transient exchange failure retried, the duplicate check on
    stored accounts, and a read-only GET."""

    def test_two_concurrent_new_links_create_one_session(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        import threading
        import time

        from purser.db import get_sessionmaker

        slow = plaid.routes["/link/token/create"]

        def slowly(body: dict) -> tuple[int, Any]:
            time.sleep(0.5)  # both requests ask Plaid; the unique index keeps one
            return slow(body)

        plaid.routes["/link/token/create"] = slowly
        outcomes: list[str] = []
        ready = threading.Barrier(2)

        def start_one() -> None:
            with get_sessionmaker()() as session:
                ready.wait()
                try:
                    plaid_link.start_link(
                        session,
                        purpose="new",
                        connection_id=None,
                        confirm=True,
                        actor_token_id=None,
                    )
                    session.commit()
                    outcomes.append("started")
                except plaid_link.PlaidLinkError as exc:
                    session.rollback()
                    outcomes.append("conflict" if exc.conflict else str(exc))

        threads = [threading.Thread(target=start_one) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert sorted(outcomes) == ["conflict", "started"]

    def test_the_database_allows_one_waiting_new_link(
        self, keyed: TestClient, db_session: Session
    ) -> None:
        from sqlalchemy.exc import IntegrityError

        def waiting() -> PlaidLinkSession:
            return PlaidLinkSession(
                purpose="new",
                environment="sandbox",
                state="waiting",
                link_token="t",
                hosted_url="https://secure.plaid.com/x",
                expires_at=datetime.now(UTC) + timedelta(minutes=30),
            )

        db_session.add(waiting())
        db_session.flush()
        db_session.add(waiting())
        with pytest.raises(IntegrityError, match="one_new_waiting"):
            db_session.flush()
        db_session.rollback()

    def test_a_double_click_answers_409(self, keyed: TestClient, plaid: fake.FakePlaid) -> None:
        plaid.answer("/link/token/get", fake.link_token_get(finished=False))
        start(keyed)
        again = keyed.post("/plaid/links", json={"purpose": "new", "confirm": True})
        assert again.status_code == 409

    def test_get_is_read_only_and_poll_is_a_post(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        started = start(keyed)
        got = keyed.get(f"/plaid/links/{started['id']}")
        assert got.status_code == 200 and got.json()["state"] == "waiting"
        assert plaid.count("/link/token/get") == 0
        assert plaid.count("/item/public_token/exchange") == 0
        cross = keyed.post(
            f"/plaid/links/{started['id']}/poll", headers={"Sec-Fetch-Site": "cross-site"}
        )
        assert cross.status_code == 403 and plaid.count("/link/token/get") == 0
        assert keyed.post(f"/plaid/links/{started['id']}/poll").json()["state"] == "linked"

    def test_any_admin_sign_in_continues_a_waiting_link(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        plaid.answer("/link/token/get", fake.link_token_get(finished=False))
        started = start(keyed)
        row = db_session.get(PlaidLinkSession, started["id"])
        assert row is not None
        other_admin_token = uuid.uuid4()
        assert plaid_link.session_view(row, other_admin_token)["url"] == URL
        assert plaid_link.session_view(row, None)["url"] is None

    def test_a_write_failure_after_the_exchange_never_exchanges_again(
        self,
        keyed: TestClient,
        plaid: fake.FakePlaid,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def fail(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("the database went away")

        monkeypatch.setattr(plaid_link, "_create_connection", fail)
        started = start(keyed)
        capsys.readouterr()
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        logged = capsys.readouterr().out
        item_id = plaid.routes["/item/public_token/exchange"]({})[1]["item_id"]
        assert ended["state"] == "failed"
        assert ended["outcome"] == f"not_stored: remove Item {item_id} in the Plaid Dashboard"
        assert "plaid link exchanged but not stored" in logged and item_id in logged
        assert fake.ACCESS_TOKEN_MARK not in logged
        monkeypatch.undo()
        again = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert again["state"] == "failed"
        assert plaid.count("/item/public_token/exchange") == 1

    def test_a_crashed_first_sync_keeps_the_link(
        self,
        keyed: TestClient,
        plaid: fake.FakePlaid,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from purser.feed import service

        def crash(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("synthetic crash in the first sync")

        monkeypatch.setattr(service, "sync_connection", crash)
        started = start(keyed)
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "linked" and ended["connection_id"]
        db_session.expire_all()
        connection = db_session.get(Connection, ended["connection_id"])
        assert connection is not None
        assert crypto.decrypt(connection.credential_enc) == fake.ACCESS_TOKEN_MARK
        assert db_session.get(PlaidItem, connection.id) is not None

    @pytest.mark.parametrize("failure", ["transport", "server", "rate"])
    def test_a_transient_exchange_failure_is_retried_on_the_next_poll(
        self, keyed: TestClient, plaid: fake.FakePlaid, failure: str
    ) -> None:
        import httpx

        good = plaid.routes["/item/public_token/exchange"]

        def broken(_body: dict) -> tuple[int, Any]:
            if failure == "transport":
                raise httpx.ConnectError("connection refused")
            if failure == "server":
                return 500, fake.error_body("API_ERROR", "INTERNAL_SERVER_ERROR")
            return 429, fake.error_body("RATE_LIMIT_EXCEEDED", "RATE_LIMIT")

        plaid.routes["/item/public_token/exchange"] = broken
        started = start(keyed)
        first = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert first["state"] == "waiting"
        plaid.routes["/item/public_token/exchange"] = good
        second = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert second["state"] == "linked"
        assert plaid.count("/item/public_token/exchange") == 2

    def test_a_definite_refusal_ends_the_session(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        plaid.answer(
            "/item/public_token/exchange",
            fake.error_body("INVALID_INPUT", "INVALID_PUBLIC_TOKEN"),
            status=400,
        )
        started = start(keyed)
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "failed" and ended["outcome"] == "INVALID_PUBLIC_TOKEN"

    def _second_login(self, plaid: fake.FakePlaid) -> None:
        plaid.answer(
            "/link/token/get",
            fake.link_token_get(
                accounts=[
                    {
                        "id": "acct-x",
                        "name": "Other Roth",
                        "mask": "9999",
                        "type": "investment",
                        "subtype": "roth",
                    }
                ]
            ),
        )
        plaid.answer(
            "/item/public_token/exchange",
            {
                "access_token": fake.ACCESS_TOKEN_MARK + "-2",
                "item_id": f"item-{uuid.uuid4().hex[:12]}",
                "request_id": "r",
            },
        )

    def test_another_login_is_linked_while_the_first_needs_a_sign_in(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        connection_id = link_one(keyed)
        plaid.answer("/item/get", fake.item_body(error_code="ITEM_LOGIN_REQUIRED"))
        assert keyed.post(f"/connections/{connection_id}/sync").status_code == 200
        self._second_login(plaid)
        started = start(keyed)
        assert keyed.post(f"/plaid/links/{started['id']}/poll").json()["state"] == "linked"

    def test_another_login_is_linked_while_the_first_is_healthy(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        connection_id = link_one(keyed)
        assert keyed.post(f"/connections/{connection_id}/sync").status_code == 200
        self._second_login(plaid)
        started = start(keyed)
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "linked" and ended["connection_id"] != connection_id
        assert plaid.count("/item/public_token/exchange") == 2

    def test_the_same_login_is_a_duplicate_while_it_needs_a_sign_in(
        self, keyed: TestClient, plaid: fake.FakePlaid
    ) -> None:
        connection_id = link_one(keyed)
        plaid.answer("/item/get", fake.item_body(error_code="ITEM_LOGIN_REQUIRED"))
        assert keyed.post(f"/connections/{connection_id}/sync").status_code == 200
        started = start(keyed)
        ended = keyed.post(f"/plaid/links/{started['id']}/poll").json()
        assert ended["state"] == "duplicate" and ended["connection_id"] == connection_id
        assert plaid.count("/item/public_token/exchange") == 1

    def test_unknown_accounts_are_never_a_duplicate(
        self, keyed: TestClient, plaid: fake.FakePlaid, db_session: Session
    ) -> None:
        connection_id = link_one(keyed)
        item = db_session.get(PlaidItem, connection_id)
        assert item is not None
        item.accounts = []
        db_session.commit()
        plaid.answer(
            "/item/public_token/exchange",
            {"access_token": "access-sandbox-other", "item_id": f"item-{uuid.uuid4().hex[:8]}"},
        )
        started = start(keyed)
        assert keyed.post(f"/plaid/links/{started['id']}/poll").json()["state"] == "linked"

    def test_a_422_never_echoes_the_secret(self, keyed: TestClient, db_session: Session) -> None:
        resp = keyed.put("/plaid/keys", json={"client_id": "cid-xyz", "secret": "sek-ECHO-123"})
        assert resp.status_code == 422
        assert "sek-ECHO-123" not in resp.text
