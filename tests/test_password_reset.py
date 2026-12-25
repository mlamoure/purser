"""Changing and resetting passwords (#785, #1556; DESIGN decisions 164 and 423).

A signed-in person changes their own password; an administrator issues a
one-time reset code for another user, or adds one, who gets the same kind of
code; ``purser reset-password`` issues one on the host for anyone, a sole
administrator included. Issuing ends the old password. The person always types
the new password into Purser's own page. These tests cover every path and
refusal, the sessions each one ends and keeps, the API tokens they keep,
throttling, the absence of an email or code oracle, and that no password or
code leaves Purser in a response (but the one issuing response), a log line
or an audit row.
"""

import json
import logging
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect
from typer.testing import CliRunner

from purser.admin import password, routes, setup_code
from purser.admin.throttle import RESET_IP_MAX_FAILURES, LoginThrottle
from purser.models import AuditLog, PasswordReset, User
from tests.conftest import ADMIN_CREDENTIALS, ADMIN_SETUP, now
from tests.people import add_person
from tests.test_agent_ui_live import _browser
from tests.test_login_throttle import FakeClock

MEMBER = {"email": "member@example.com", "password": "member-horse-battery"}
NEW_PASSWORD = "a-brand-new-passphrase"
WRONG_CODE = "0000-0000-0000-0000"


def _audit(db: Session, action: str) -> list[AuditLog]:
    db.expire_all()
    stmt = select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.at, AuditLog.id)
    return list(db.execute(stmt).scalars())


def _user(db: Session, email: str) -> User:
    db.expire_all()
    return db.execute(select(User).where(User.email == email)).scalar_one()


def _login(client: TestClient, email: str, pw: str) -> Response:
    return client.post("/auth/login", json={"email": email, "password": pw})


def _change(client: TestClient, current: str, new: str = NEW_PASSWORD) -> Response:
    return client.post("/auth/password", json={"current_password": current, "new_password": new})


def _redeem(client: TestClient, email: str, code: str, new: str = NEW_PASSWORD) -> Response:
    return client.post(
        "/auth/password/reset", json={"email": email, "code": code, "new_password": new}
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def app(clean_db: None, migrated_engine: Engine, clock: FakeClock) -> FastAPI:
    from purser.api.app import create_app

    app = create_app()
    app.state.login_throttle = LoginThrottle(
        max_failures=3, ip_max_failures=6, backoff_seconds=30, clock=clock
    )
    app.state.reset_throttle = LoginThrottle(
        max_failures=0, ip_max_failures=6, backoff_seconds=30, clock=clock
    )
    return app


@pytest.fixture
def admin(app: FastAPI) -> Iterator[TestClient]:
    """The first-run admin, signed in, and a member with a password."""
    with TestClient(app) as c:
        assert c.post("/auth/setup", json=ADMIN_SETUP).status_code == 201
        add_person(**MEMBER)
        yield c


def _client(app: FastAPI, address: str = "testclient") -> TestClient:
    return TestClient(app, client=(address, 50000))


ELSEWHERE = "198.51.100.20"  # a client address other than the test client's


def _issue(admin: TestClient, db: Session, email: str) -> Response:
    return admin.post(f"/users/{_user(db, email).id}/password-reset")


# --------------------------------------------------------------------------
# Change my password
# --------------------------------------------------------------------------


class TestChange:
    def test_change_ends_other_sessions_and_renews_this_one(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        with _client(app) as laptop, _client(app) as phone, _client(app) as copier:
            assert _login(laptop, **_creds(MEMBER)).status_code == 200
            assert _login(phone, **_creds(MEMBER)).status_code == 200
            old_cookie = laptop.cookies["purser_session"]
            copier.cookies.set("purser_session", old_cookie)
            assert copier.get("/auth/me").status_code == 200
            resp = _change(laptop, MEMBER["password"])
            assert resp.status_code == 200, resp.text
            assert resp.json() == {"sessions_ended": 1}
            # This browser carries on with a fresh cookie; a copy of its old
            # one is dead, like the other browser's session.
            assert laptop.cookies["purser_session"] != old_cookie
            assert laptop.get("/auth/me").status_code == 200
            assert copier.get("/auth/me").status_code == 401
            assert phone.get("/auth/me").status_code == 401
        with _client(app) as fresh:
            assert _login(fresh, MEMBER["email"], MEMBER["password"]).status_code == 401
            assert _login(fresh, MEMBER["email"], NEW_PASSWORD).status_code == 200
        (row,) = _audit(db_session, "user.password_change")
        assert row.entity_id == _user(db_session, MEMBER["email"]).id
        assert row.actor_token_id is not None
        assert row.before_after == {
            "before": None,
            "after": {"sessions_ended": 1, "session_replaced": True},
        }

    def test_api_tokens_survive_a_change(self, admin: TestClient) -> None:
        minted = admin.post("/tokens", json={"name": "my-agent"}).json()["token"]
        assert _change(admin, ADMIN_CREDENTIALS["password"]).status_code == 200
        agent = admin.get("/auth/me", headers={"Authorization": f"Bearer {minted}"})
        assert agent.status_code == 200

    def test_an_api_token_cannot_change_a_password(self, admin: TestClient) -> None:
        minted = admin.post(
            "/tokens", json={"name": "my-agent", "scopes": ["read", "write", "admin"]}
        ).json()["token"]
        with TestClient(admin.app) as agent:
            resp = agent.post(
                "/auth/password",
                json={
                    "current_password": ADMIN_CREDENTIALS["password"],
                    "new_password": NEW_PASSWORD,
                },
                headers={"Authorization": f"Bearer {minted}"},
            )
        assert resp.status_code == 403
        assert "API token" in resp.json()["detail"]

    def test_unauthenticated_change_is_401(self, app: FastAPI, admin: TestClient) -> None:
        with _client(app) as nobody:
            assert _change(nobody, ADMIN_CREDENTIALS["password"]).status_code == 401

    def test_wrong_current_password_is_refused_and_audited(
        self, admin: TestClient, db_session: Session
    ) -> None:
        resp = _change(admin, "not-the-password")
        assert resp.status_code == 403
        assert resp.json()["detail"] == password.WRONG_CURRENT
        assert _login(admin, ADMIN_CREDENTIALS["email"], ADMIN_CREDENTIALS["password"]).is_success
        (row,) = _audit(db_session, "auth.password_change_failed")
        assert set(row.before_after["after"]) == {"ip"}  # type: ignore[index]

    def test_the_new_password_meets_the_creation_rule(self, admin: TestClient) -> None:
        assert _change(admin, ADMIN_CREDENTIALS["password"], "short").status_code == 422

    def test_wrong_current_passwords_are_throttled_like_sign_in(
        self, admin: TestClient, clock: FakeClock, db_session: Session
    ) -> None:
        for _ in range(3):
            assert _change(admin, "not-the-password").status_code == 403
        resp = _change(admin, ADMIN_CREDENTIALS["password"])
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "30"
        assert _audit(db_session, "auth.password_change_throttled")
        # The same counts as sign-in: the email is locked there too.
        assert (
            _login(admin, ADMIN_CREDENTIALS["email"], ADMIN_CREDENTIALS["password"]).status_code
            == 429
        )
        clock.advance(30)
        assert _change(admin, ADMIN_CREDENTIALS["password"]).status_code == 200

    def test_sso_only_user_has_nothing_to_change(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        sso = _sso_session(app, db_session)
        resp = _change(sso, "anything-at-all")
        assert resp.status_code == 409
        assert resp.json()["detail"] == password.NO_PASSWORD
        assert _user(db_session, "sso@example.com").password_hash is None
        sso.close()

    def test_nobody_changes_a_password_while_a_code_is_outstanding(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        """Issuing ended the old password, so even a sign-in made without it
        (a linked SSO identity) cannot change it: the code sets the next one."""
        from purser.admin import service

        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        raw = service._mint_session(db_session, _user(db_session, MEMBER["email"]), "oidc")
        db_session.commit()
        with _client(app) as sso, _client(app) as person:
            sso.cookies.set("purser_session", raw)
            assert _change(sso, MEMBER["password"]).status_code == 403
            assert sso.get("/auth/me").status_code == 200
            assert _redeem(person, MEMBER["email"], code).status_code == 200


def _creds(user: dict[str, str]) -> dict[str, str]:
    return {"email": user["email"], "pw": user["password"]}


def _sso_session(app: FastAPI, db: Session) -> TestClient:
    """A signed-in user who has no password (SSO only)."""
    from purser.admin import service

    user = service.create_user(
        db,
        email="sso@example.com",
        password=None,
        oidc_issuer="https://idp.example.com",
        oidc_subject="sub-1",
        actor_token_id=None,
    )
    raw = service._mint_session(db, user, "oidc")
    db.commit()
    c = TestClient(app)
    c.cookies.set("purser_session", raw)
    return c


# --------------------------------------------------------------------------
# An administrator issues a reset code
# --------------------------------------------------------------------------


class TestAdminIssues:
    def test_the_code_is_shown_once_and_only_a_digest_is_kept(
        self, admin: TestClient, db_session: Session
    ) -> None:
        resp = _issue(admin, db_session, MEMBER["email"])
        assert resp.status_code == 201, resp.text
        body = resp.json()
        code = body["reset_code"]
        assert setup_code.normalize(code) and len(setup_code.normalize(code)) == 16
        assert body["reset_url"].endswith("/reset-password")
        (row,) = db_session.execute(select(PasswordReset)).scalars()
        assert row.code_hash == password.code_hash(code) != code
        assert row.issued_via == "admin"
        assert row.expires_at - now() == password.RESET_TTL["admin"] or abs(
            (row.expires_at - now()) - password.RESET_TTL["admin"]
        ) < timedelta(minutes=1)
        users = {u["email"]: u for u in admin.get("/users").json()}
        assert users[MEMBER["email"]]["password_reset_expires_at"] is not None
        assert users[ADMIN_CREDENTIALS["email"]]["password_reset_expires_at"] is None

    def test_issuing_ends_the_sessions_and_the_old_password(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        with _client(app) as member, _client(app, ELSEWHERE) as stranger:
            assert _login(member, **_creds(MEMBER)).status_code == 200
            body = _issue(admin, db_session, MEMBER["email"]).json()
            assert body["sessions_ended"] == 1
            assert member.get("/auth/me").status_code == 401
            old = _login(member, **_creds(MEMBER))
            assert old.status_code == 401
            # The ordinary refusal: nothing in it says a reset is under way.
            assert old.text == _login(stranger, "nobody@example.com", "a-wrong-guess").text
        # Still an account with a password, so another code can be issued.
        users = {u["email"]: u for u in admin.get("/users").json()}
        assert users[MEMBER["email"]]["has_password"] is True
        assert _issue(admin, db_session, MEMBER["email"]).status_code == 201
        (row, _again) = _audit(db_session, "user.password_reset_issued")
        after = row.before_after["after"]  # type: ignore[index]
        assert after["via"] == "admin" and after["sessions_ended"] == 1
        assert row.actor_token_id is not None

    def test_the_old_password_stays_ended_when_the_code_lapses(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        _issue(admin, db_session, MEMBER["email"])
        db_session.execute(update(PasswordReset).values(expires_at=now() - timedelta(seconds=1)))
        db_session.commit()
        with _client(app) as member:
            assert _login(member, **_creds(MEMBER)).status_code == 401
            again = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
            assert _redeem(member, MEMBER["email"], again).status_code == 200

    def test_api_tokens_and_a_linked_sso_sign_in_survive_a_reset(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        from purser.admin import service

        member = _user(db_session, MEMBER["email"])
        member.oidc_issuer, member.oidc_subject = "https://idp.example.com", "sub-2"
        _, token = service.create_token(
            db_session, user=member, name="my-agent", scopes=["read"], actor_token_id=None
        )
        db_session.commit()
        assert _issue(admin, db_session, MEMBER["email"]).status_code == 201
        with _client(app) as agent, _client(app) as browser:
            bearer = {"Authorization": f"Bearer {token}"}
            assert agent.get("/auth/me", headers=bearer).status_code == 200
            _, raw = service.login_with_oidc(
                db_session,
                issuer="https://idp.example.com",
                subject="sub-2",
                email=MEMBER["email"],
                email_verified=True,
                display_name=None,
                allow_provision=False,
            )
            db_session.commit()
            browser.cookies.set("purser_session", raw)
            assert browser.get("/auth/me").status_code == 200

    def test_issuing_closes_the_members_open_live_socket(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        """An open page returns to sign-in on this close, without a click."""
        with _client(app) as member:
            assert _login(member, **_creds(MEMBER)).status_code == 200
            with member.websocket_connect("/live", headers=_browser(member)) as socket:
                assert socket.receive_json()["type"] == "ready"
                assert _issue(admin, db_session, MEMBER["email"]).status_code == 201
                with pytest.raises(WebSocketDisconnect) as closed:
                    for _ in range(50):
                        socket.receive_json()
                assert closed.value.code == 4401

    def test_redeeming_ends_the_session_the_browser_was_signed_in_with(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        """The browser becomes the code's account, so another tab must not go
        on as the previous one while its writes carry the new cookie."""
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        before = _browser(admin)
        with admin.websocket_connect("/live", headers=before) as socket:
            assert socket.receive_json()["type"] == "ready"
            assert _redeem(admin, MEMBER["email"], code).status_code == 200
            with pytest.raises(WebSocketDisconnect) as closed:
                for _ in range(50):
                    socket.receive_json()
            assert closed.value.code == 4401
        assert admin.get("/auth/me").json()["user"]["email"] == MEMBER["email"]
        with _client(app) as other:
            assert other.get("/auth/me", headers=before).status_code == 401
            # Only that sign-in ended, not the previous account's password.
            assert _login(other, **_creds(ADMIN_CREDENTIALS)).status_code == 200

    def test_a_refused_code_ends_nothing(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        _issue(admin, db_session, MEMBER["email"])
        assert _redeem(admin, MEMBER["email"], "0000-0000-0000-0000").status_code == 403
        assert admin.get("/auth/me").json()["user"]["email"] == ADMIN_CREDENTIALS["email"]

    @pytest.mark.parametrize("carried", ["bearer", "cookie"])
    def test_redeeming_never_ends_an_api_token(
        self, app: FastAPI, admin: TestClient, db_session: Session, carried: str
    ) -> None:
        from purser.admin import service

        owner = _user(db_session, ADMIN_CREDENTIALS["email"])
        _, token = service.create_token(
            db_session, user=owner, name="my-agent", scopes=["read"], actor_token_id=None
        )
        db_session.commit()
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        bearer = {"Authorization": f"Bearer {token}"}
        headers = bearer if carried == "bearer" else {"Cookie": f"purser_session={token}"}
        body = {"email": MEMBER["email"], "code": code, "new_password": NEW_PASSWORD}
        with _client(app) as sender, _client(app) as agent:
            sent = sender.post("/auth/password/reset", json=body, headers=headers)
            assert sent.status_code == 200
            assert agent.get("/auth/me", headers=bearer).status_code == 200

    def test_a_lapsed_code_stays_on_the_users_list_until_replaced_and_used(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        def listed() -> str | None:
            users = {u["email"]: u for u in admin.get("/users").json()}
            expires: str | None = users[MEMBER["email"]]["password_reset_expires_at"]
            return expires

        assert listed() is None
        _issue(admin, db_session, MEMBER["email"])
        db_session.execute(update(PasswordReset).values(expires_at=now() - timedelta(minutes=1)))
        db_session.commit()
        lapsed = listed()
        assert lapsed is not None and datetime.fromisoformat(lapsed) < now()
        again = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        with _client(app) as person:
            assert _redeem(person, MEMBER["email"], again).status_code == 200
        assert listed() is None

    def test_redeeming_sets_the_password_ends_sessions_and_signs_in(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        with _client(app) as old, _client(app) as person:
            # Typed the way a person types it.
            resp = _redeem(person, "MEMBER@example.com", code.lower().replace("-", " "))
            assert resp.status_code == 200, resp.text
            assert resp.json()["email"] == MEMBER["email"]
            assert person.get("/auth/me").status_code == 200
            assert _login(old, **_creds(MEMBER)).status_code == 401
            assert _login(old, MEMBER["email"], NEW_PASSWORD).status_code == 200
            # Spent.
            assert _redeem(person, MEMBER["email"], code, "yet-another-one").status_code == 403
        assert not db_session.execute(select(PasswordReset)).first()
        (row,) = _audit(db_session, "user.password_reset")
        assert row.actor_token_id is None
        assert row.before_after["after"] == {  # type: ignore[index]
            "issued_via": "admin",
            "sessions_ended": 0,
        }

    def test_a_new_code_replaces_the_old_one(self, admin: TestClient, db_session: Session) -> None:
        first = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        second = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        assert first != second
        with _client(admin.app) as person:  # type: ignore[arg-type]
            assert _redeem(person, MEMBER["email"], first).status_code == 403
            assert _redeem(person, MEMBER["email"], second).status_code == 200

    def test_an_expired_code_is_refused_like_a_wrong_one(
        self, admin: TestClient, db_session: Session
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        db_session.execute(update(PasswordReset).values(expires_at=now() - timedelta(seconds=1)))
        db_session.commit()
        with _client(admin.app) as person:  # type: ignore[arg-type]
            resp = _redeem(person, MEMBER["email"], code)
        assert resp.status_code == 403
        assert resp.json()["detail"] == password.REFUSED

    def test_refusals(self, app: FastAPI, admin: TestClient, db_session: Session) -> None:
        import uuid

        assert admin.post(f"/users/{uuid.uuid4()}/password-reset").status_code == 404
        me = _user(db_session, ADMIN_CREDENTIALS["email"])
        own = admin.post(f"/users/{me.id}/password-reset")
        assert own.status_code == 409 and own.json()["detail"] == password.OWN_ACCOUNT
        _sso_session(app, db_session).close()
        sso = _user(db_session, "sso@example.com")
        resp = admin.post(f"/users/{sso.id}/password-reset")
        assert resp.status_code == 409
        assert "only through SSO" in resp.json()["detail"]
        assert _user(db_session, "sso@example.com").password_hash is None
        assert not db_session.execute(select(PasswordReset)).first()

    def test_a_code_is_never_cancelled_only_replaced(
        self, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        member = _user(db_session, MEMBER["email"])
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        assert admin.delete(f"/users/{member.id}/password-reset").status_code == 405
        assert _run_cli("reset-password", MEMBER["email"], "--cancel").exit_code == 2
        with _client(admin.app) as person:  # type: ignore[arg-type]
            assert _redeem(person, MEMBER["email"], code).status_code == 200

    def test_an_administrator_resets_another_whose_old_password_is_known(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        second = {"email": "second-admin@example.com", "password": "second-admin-pass"}
        add_person(**second, role="admin")
        me = _user(db_session, ADMIN_CREDENTIALS["email"])
        with _client(app) as other, _client(app, ELSEWHERE) as someone:
            assert _login(other, **_creds(second)).status_code == 200
            code = other.post(f"/users/{me.id}/password-reset").json()["reset_code"]
            listed = {u["email"]: u for u in other.get("/users").json()}
            assert listed[ADMIN_CREDENTIALS["email"]]["password_reset_expires_at"] is not None
            # Whoever knows the old password has nothing left to sign in with.
            assert admin.get("/auth/me").status_code == 401
            assert _login(someone, **_creds(ADMIN_CREDENTIALS)).status_code == 401
        with _client(app) as owner:
            assert _redeem(owner, ADMIN_CREDENTIALS["email"], code).status_code == 200
            assert owner.get("/auth/me").status_code == 200

    def test_no_administrator_replaces_a_host_code(
        self, app: FastAPI, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        """A second administrator, made from an account someone else got
        into, cannot put a code of its own over the one the owner issued on
        the host, which it would redeem to take the account (#870)."""
        puppet = {"email": "helper@example.com", "password": "puppet-admin-passphrase"}
        add_person(**puppet, role="admin")
        code = _host_code(ADMIN_CREDENTIALS["email"])
        me = _user(db_session, ADMIN_CREDENTIALS["email"])
        with _client(app, ELSEWHERE) as made:
            assert _login(made, **_creds(puppet)).status_code == 200
            resp = made.post(f"/users/{me.id}/password-reset")
        assert resp.status_code == 409
        assert resp.json()["detail"] == password.HOST_CODE.format(email=me.email)
        (row,) = db_session.execute(select(PasswordReset)).scalars()
        assert row.issued_via == "host" and row.code_hash == password.code_hash(code)
        assert len(_audit(db_session, "user.password_reset_issued")) == 1
        with _client(app, "203.0.113.5") as owner:
            assert _redeem(owner, me.email, code).status_code == 200

    def test_the_host_replaces_any_code(
        self, app: FastAPI, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        from_admin = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        first = _host_code(MEMBER["email"])
        second = _host_code(MEMBER["email"])
        with _client(app) as person:
            assert _redeem(person, MEMBER["email"], from_admin).status_code == 403
            assert _redeem(person, MEMBER["email"], first).status_code == 403
            assert _redeem(person, MEMBER["email"], second).status_code == 200

    def test_a_lapsed_host_code_no_longer_blocks_an_administrator(
        self, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        member = _user(db_session, MEMBER["email"])
        _host_code(MEMBER["email"])
        db_session.execute(
            update(PasswordReset).values(expires_at=func.now() - timedelta(minutes=1))
        )
        db_session.commit()
        assert admin.post(f"/users/{member.id}/password-reset").status_code == 201

    def test_a_member_cannot_issue(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        me = _user(db_session, ADMIN_CREDENTIALS["email"])
        with _client(app) as member:
            assert _login(member, **_creds(MEMBER)).status_code == 200
            assert member.post(f"/users/{me.id}/password-reset").status_code == 403

    def test_an_admin_api_token_cannot_issue(self, admin: TestClient, db_session: Session) -> None:
        """An agent's token, even with admin scope, never handles a reset code:
        it would let an agent sign in as a person."""
        minted = admin.post(
            "/tokens", json={"name": "my-agent", "scopes": ["read", "write", "admin"]}
        ).json()["token"]
        member = _user(db_session, MEMBER["email"])
        with TestClient(admin.app) as agent:
            headers = {"Authorization": f"Bearer {minted}"}
            assert (
                agent.post(f"/users/{member.id}/password-reset", headers=headers).status_code == 403
            )
        assert not db_session.execute(select(PasswordReset)).first()


# --------------------------------------------------------------------------
# Adding a user: they choose their own password with a code (#1556)
# --------------------------------------------------------------------------


class TestNewUser:
    NEW = "newcomer@example.com"

    def test_a_new_user_chooses_their_password_with_the_code(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        resp = admin.post("/users", json={"email": self.NEW, "display_name": "New Person"})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["email"] == self.NEW and body["role"] == "member"
        assert body["has_password"] is True
        assert body["reset_url"].endswith("/reset-password")
        (row,) = db_session.execute(select(PasswordReset)).scalars()
        assert row.code_hash == password.code_hash(body["reset_code"])
        assert row.issued_via == "admin"
        assert abs((row.expires_at - now()) - password.RESET_TTL["admin"]) < timedelta(minutes=1)
        users = {u["email"]: u for u in admin.get("/users").json()}
        assert users[self.NEW]["password_reset_expires_at"] is not None
        assert "reset_code" not in users[self.NEW]
        with _client(app) as person:
            assert _redeem(person, self.NEW, body["reset_code"]).status_code == 200
            assert person.get("/auth/me").json()["user"]["email"] == self.NEW
            assert _login(person, self.NEW, NEW_PASSWORD).status_code == 200

    def test_both_the_creation_and_the_code_are_audited(
        self, admin: TestClient, db_session: Session
    ) -> None:
        body = admin.post("/users", json={"email": self.NEW}).json()
        user_id = _user(db_session, self.NEW).id
        (issued,) = _audit(db_session, "user.password_reset_issued")
        (created,) = [r for r in _audit(db_session, "user.create") if r.entity_id == user_id]
        assert issued.entity_id == user_id
        assert issued.actor_token_id == created.actor_token_id is not None
        after = issued.before_after["after"]  # type: ignore[index]
        assert after["via"] == "admin" and after["sessions_ended"] == 0
        assert body["reset_code"] not in json.dumps([issued.before_after, created.before_after])

    def test_a_lost_code_is_replaced_by_another(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        first = admin.post("/users", json={"email": self.NEW}).json()["reset_code"]
        second = _issue(admin, db_session, self.NEW).json()["reset_code"]
        with _client(app) as person:
            assert _redeem(person, self.NEW, first).status_code == 403
            assert _redeem(person, self.NEW, second).status_code == 200

    def test_a_password_in_the_request_is_refused_not_ignored(
        self, admin: TestClient, db_session: Session
    ) -> None:
        resp = admin.post("/users", json={"email": self.NEW, "password": "chosen-for-them"})
        assert resp.status_code == 422
        assert not db_session.execute(select(User).where(User.email == self.NEW)).first()

    def test_sso_only_creates_no_password_and_no_code(
        self, admin: TestClient, db_session: Session
    ) -> None:
        body = admin.post("/users", json={"email": self.NEW, "sso_only": True}).json()
        assert body["has_password"] is False
        assert body["reset_code"] is body["expires_at"] is body["reset_url"] is None
        assert _user(db_session, self.NEW).password_hash is None
        assert not db_session.execute(select(PasswordReset)).first()
        assert _issue(admin, db_session, self.NEW).status_code == 409


# --------------------------------------------------------------------------
# Redeeming: no oracle, throttled
# --------------------------------------------------------------------------


class TestRedeemRefusals:
    def test_every_refusal_is_the_same_answer(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        other = {"email": "other@example.com", "password": "other-horse-battery"}
        add_person(**other)
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        lapsed = _issue(admin, db_session, other["email"]).json()["reset_code"]
        db_session.execute(
            update(PasswordReset)
            .where(PasswordReset.user_id == _user(db_session, other["email"]).id)
            .values(expires_at=now() - timedelta(seconds=1))
        )
        db_session.commit()
        with _client(app) as nobody, _client(app, ELSEWHERE) as person:
            answers = [
                _redeem(nobody, "nobody@example.com", code),  # unknown email
                _redeem(nobody, ADMIN_CREDENTIALS["email"], code),  # no code for this email
                _redeem(nobody, MEMBER["email"], WRONG_CODE),  # wrong code
                _redeem(nobody, other["email"], lapsed),  # expired code
            ]
            assert _redeem(person, MEMBER["email"], code).status_code == 200
            answers.append(_redeem(nobody, MEMBER["email"], code, "a-second-try"))  # used code
        assert {r.status_code for r in answers} == {403}
        assert {r.text for r in answers} == {
            json.dumps({"detail": password.REFUSED}, separators=(",", ":"))
        }
        assert len({tuple(sorted(r.headers.keys())) for r in answers}) == 1
        assert all("set-cookie" not in r.headers for r in answers)
        rows = _audit(db_session, "auth.password_reset_failed")
        assert [r.before_after["after"]["email"] for r in rows] == [  # type: ignore[index]
            "nobody@example.com",
            ADMIN_CREDENTIALS["email"],
            MEMBER["email"],
            other["email"],
            MEMBER["email"],
        ]
        # The used code set the person's password once, and only theirs.
        with _client(app) as check:
            assert _login(check, MEMBER["email"], NEW_PASSWORD).status_code == 200
            assert _login(check, other["email"], NEW_PASSWORD).status_code == 401

    def test_each_refusal_compares_once_in_constant_time(
        self, app: FastAPI, admin: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _issue(admin, db_session, MEMBER["email"])
        calls: list[int] = []
        real = password.hmac.compare_digest

        def spy(a: bytes, b: bytes) -> bool:
            calls.append(1)
            return real(a, b)

        monkeypatch.setattr(password.hmac, "compare_digest", spy)
        with _client(app) as nobody:
            _redeem(nobody, "nobody@example.com", WRONG_CODE)
            _redeem(nobody, MEMBER["email"], WRONG_CODE)
        assert len(calls) == 2

    def test_wrong_codes_are_throttled_per_address(
        self, app: FastAPI, admin: TestClient, db_session: Session, clock: FakeClock
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        with _client(app) as guesser:
            for _ in range(6):
                assert _redeem(guesser, MEMBER["email"], WRONG_CODE).status_code == 403
            locked = _redeem(guesser, MEMBER["email"], code)
            assert locked.status_code == 429
            assert locked.headers["Retry-After"] == "30"
            # Knocking on during the lockout writes no more rows.
            assert _redeem(guesser, "nobody@example.com", code).status_code == 429
        assert len(_audit(db_session, "auth.password_reset_throttled")) == 1
        # Sign-in has its own counts: failed codes lock nobody out of sign-in.
        assert _login(admin, **_creds(ADMIN_CREDENTIALS)).status_code == 200
        clock.advance(30)
        with _client(app) as same_address:
            assert _redeem(same_address, MEMBER["email"], code).status_code == 200

    def test_wrong_codes_for_an_email_do_not_block_its_owner(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        """No per-email count: someone who knows the email can lock only
        their own address out, never the person's recovery."""
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        with _client(app) as guesser, _client(app, ELSEWHERE) as person:
            for _ in range(7):
                _redeem(guesser, MEMBER["email"], WRONG_CODE)
            assert _redeem(guesser, MEMBER["email"], WRONG_CODE).status_code == 429
            assert _redeem(person, MEMBER["email"], code).status_code == 200

    def test_requests_without_a_client_address_are_still_throttled(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        """Behind a unix socket or another ASGI server a request can carry no
        client address; with no per-email count it must still be limited."""

        async def no_client(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http":
                scope = {**scope, "client": None}
            await app(scope, receive, send)

        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        with TestClient(no_client) as anonymous:  # type: ignore[arg-type]
            for _ in range(6):
                assert _redeem(anonymous, MEMBER["email"], WRONG_CODE).status_code == 403
            assert _redeem(anonymous, MEMBER["email"], code).status_code == 429
            # The change route keys such a request the same way.
            assert _login(anonymous, **_creds(ADMIN_CREDENTIALS)).status_code == 200
            for _ in range(3):
                assert _change(anonymous, "not-the-password").status_code == 403
            assert _change(anonymous, ADMIN_CREDENTIALS["password"]).status_code == 429
        rows = _audit(db_session, "auth.password_reset_failed")
        assert rows and all(r.before_after["after"]["ip"] is None for r in rows)  # type: ignore[index]

    def test_sign_in_failures_do_not_block_a_reset(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        with _client(app) as person:
            for _ in range(3):
                _login(person, MEMBER["email"], "old-guess-1")
            assert _login(person, **_creds(MEMBER)).status_code == 429
            assert _redeem(person, MEMBER["email"], code).status_code == 200

    def test_the_production_limits_are_fixed(self) -> None:
        from purser.config import Settings

        settings = Settings(login_max_failures=0, login_ip_max_failures=0)  # type: ignore[call-arg]
        throttle = LoginThrottle.for_password_reset(settings)
        assert throttle._limits == {"email": 0, "ip": RESET_IP_MAX_FAILURES}

    def test_a_short_new_password_is_refused_before_anything(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        with _client(app) as person:
            assert _redeem(person, MEMBER["email"], code, "short").status_code == 422
            assert _redeem(person, MEMBER["email"], code).status_code == 200


# --------------------------------------------------------------------------
# The host command
# --------------------------------------------------------------------------


def _host_code(email: str) -> str:
    """Run ``purser reset-password`` and return the code it printed."""
    result = _run_cli("reset-password", email)
    assert result.exit_code == 0, result.output
    line = next(x for x in result.output.splitlines() if x.startswith("Reset code for"))
    return str(line.rsplit(": ", 1)[1])


def _run_cli(*args: str) -> Any:
    from purser.cli import app as cli_app

    return CliRunner().invoke(cli_app, list(args))


@pytest.fixture
def no_migrate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test database is migrated already; the command's own migration
    step runs against the configured URL, which tests point elsewhere."""
    import purser.cli

    monkeypatch.setattr(purser.cli, "_run_migrations_checked", lambda: None)
    monkeypatch.setattr(purser.cli, "configure_logging", lambda *_a, **_k: None)


class TestHostCommand:
    def test_a_sole_admin_regains_access(
        self, app: FastAPI, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        """Nobody can sign in: the host command prints a code, the person
        redeems it on the reset page, and the key is never touched."""
        from purser.config import get_settings

        key_before = get_settings().encryption_key
        result = _run_cli("reset-password", ADMIN_CREDENTIALS["email"])
        assert result.exit_code == 0, result.output
        line = next(x for x in result.output.splitlines() if x.startswith("Reset code for"))
        code = line.rsplit(": ", 1)[1]
        assert setup_code.normalize(code) and len(code) == 19
        assert "/reset-password" in result.output
        assert "API tokens keep working" in result.output
        # The admin's own session and password ended.
        assert admin.get("/auth/me").status_code == 401
        with _client(app) as person:
            assert _login(person, **_creds(ADMIN_CREDENTIALS)).status_code == 401
            assert _redeem(person, ADMIN_CREDENTIALS["email"], code).status_code == 200
            assert person.get("/auth/me").json()["user"]["role"] == "admin"
        assert get_settings().encryption_key == key_before
        (issued,) = _audit(db_session, "user.password_reset_issued")
        assert issued.actor_token_id is None
        after = issued.before_after["after"]  # type: ignore[index]
        assert after["via"] == "host" and after["command"] == "purser reset-password"
        assert not db_session.execute(select(PasswordReset)).first()
        (redeemed,) = _audit(db_session, "user.password_reset")
        assert redeemed.before_after["after"]["issued_via"] == "host"  # type: ignore[index]

    def test_the_host_code_lapses_after_an_hour(
        self, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        assert _run_cli("reset-password", ADMIN_CREDENTIALS["email"]).exit_code == 0
        row = db_session.execute(select(PasswordReset)).scalar_one()
        assert row.issued_via == "host"
        assert abs((row.expires_at - now()) - timedelta(hours=1)) < timedelta(minutes=1)

    def test_unknown_email_lists_users_with_a_password(
        self, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        result = _run_cli("reset-password", "who@example.com")
        assert result.exit_code == 1
        assert "no user has the email who@example.com" in result.output
        assert f"{ADMIN_CREDENTIALS['email']} (admin)" in result.output
        assert f"{MEMBER['email']} (member)" in result.output
        assert not db_session.execute(select(PasswordReset)).first()

    def test_sso_only_user_is_refused_and_nothing_changes(
        self, app: FastAPI, admin: TestClient, db_session: Session, no_migrate: None
    ) -> None:
        sso = _sso_session(app, db_session)
        result = _run_cli("reset-password", "sso@example.com")
        assert result.exit_code == 1
        assert "only through SSO" in result.output and "Nothing was changed" in result.output
        assert sso.get("/auth/me").status_code == 200  # the session was not ended
        assert _user(db_session, "sso@example.com").password_hash is None
        assert not db_session.execute(select(PasswordReset)).first()
        sso.close()

    def test_the_command_takes_no_password(self) -> None:
        result = _run_cli("reset-password", "--help")
        assert "--password" not in result.output


# --------------------------------------------------------------------------
# Nothing leaks
# --------------------------------------------------------------------------


class TestNoLeak:
    def test_no_password_or_code_in_responses_logs_or_audit(
        self,
        app: FastAPI,
        admin: TestClient,
        db_session: Session,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
        no_migrate: None,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        said: list[str] = []
        issued = _issue(admin, db_session, MEMBER["email"])
        admin_code = issued.json()["reset_code"]
        host = _run_cli("reset-password", ADMIN_CREDENTIALS["email"])
        host_code = next(
            x for x in host.output.splitlines() if x.startswith("Reset code for")
        ).rsplit(": ", 1)[1]
        with _client(app) as person, _client(app) as other:
            for resp in (
                _redeem(other, MEMBER["email"], WRONG_CODE),
                _redeem(person, MEMBER["email"], admin_code),
                _change(person, "wrong-current-password"),
                _change(person, NEW_PASSWORD, "the-third-password"),
                _redeem(other, ADMIN_CREDENTIALS["email"], host_code, "admin-new-password"),
                other.get("/users"),
                other.get("/audit?limit=500"),
                other.get("/openapi.json"),
            ):
                said.append(resp.text + json.dumps(dict(resp.headers)))
        captured = capsys.readouterr()
        logged = caplog.text + captured.err + captured.out.replace(host.output, "")
        db_session.expire_all()
        stored = json.dumps(
            [
                [row.action, row.before_after, row.detail]
                for row in db_session.execute(select(AuditLog)).scalars()
            ],
            default=str,
        )
        secrets_ = [
            NEW_PASSWORD,
            "the-third-password",
            "admin-new-password",
            "wrong-current-password",
            MEMBER["password"],
            ADMIN_CREDENTIALS["password"],
        ]
        for code in (admin_code, host_code):
            secrets_ += [code, setup_code.normalize(code)]
        for secret in secrets_:
            assert secret not in "".join(said), secret
            assert secret not in logged, secret
            assert secret not in stored, secret
        assert WRONG_CODE not in stored
        # The issuing response is the one place a code appears.
        assert admin_code in issued.text

    def test_the_table_holds_a_digest_not_the_code(
        self, admin: TestClient, db_session: Session
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        rows = db_session.execute(text("SELECT row_to_json(p)::text FROM password_resets p"))
        stored = " ".join(r[0] for r in rows)
        assert password.code_hash(code) in stored
        assert code not in stored and setup_code.normalize(code) not in stored


def test_the_reset_route_is_the_one_new_unauthenticated_write() -> None:
    from tests.test_setup_code import UNAUTHENTICATED_ROUTES

    assert ("POST", "/auth/password/reset") in UNAUTHENTICATED_ROUTES
    assert ("POST", "/auth/password") not in UNAUTHENTICATED_ROUTES


def test_sign_in_page_probe_names_the_docs_page(client: TestClient) -> None:
    body = client.get("/auth/methods").json()
    assert body["forgot_password_url"].endswith("/how-to/forgot-password/")
    assert set(body) == {"password", "oidc", "forgot_password_url"}


class TestDocs:
    DOCS = Path(__file__).resolve().parents[1] / "docs/src/content/docs"

    def test_the_pages_point_a_forgotten_password_at_the_host_command(self) -> None:
        page = (self.DOCS / "how-to/forgot-password.md").read_text()
        assert (
            "```bash\ndocker compose exec purser purser reset-password you@example.com\n```" in page
        )
        assert "kubectl exec deploy/purser-api -- purser reset-password" in page
        for linking in ("tutorials/ai-setup.md", "how-to/docker-compose.md"):
            text = (self.DOCS / linking).read_text()
            assert "forgot-password/" in text, linking
            assert "is not this case" in text or "is not this\ncase" in text, linking

    def test_the_example_output_is_what_the_command_prints(
        self, admin: TestClient, no_migrate: None
    ) -> None:
        page = (self.DOCS / "how-to/forgot-password.md").read_text()
        printed = _run_cli("reset-password", ADMIN_CREDENTIALS["email"]).output.splitlines()
        example = page.split("```text\n", 1)[1].split("```", 1)[0].splitlines()
        assert len(example) == len(printed) == 3
        for shown, real in zip(example, printed, strict=True):
            # The example's address, code, email and count are illustrative.
            assert (
                shown.split(":", 1)[0].split(" for ")[0] == real.split(":", 1)[0].split(" for ")[0]
            )


# --------------------------------------------------------------------------
# Races: a code is spent once, and a replaced one not at all
# --------------------------------------------------------------------------


def _racing(first: Session, second: Any) -> dict[str, Any]:
    """Run ``second`` in another thread with its own database session while
    ``first`` holds its uncommitted change, check that it waits, then commit
    ``first`` and return what ``second`` produced."""
    import threading

    import purser.db

    out: dict[str, Any] = {}

    def run() -> None:
        with purser.db.get_sessionmaker()() as other:
            try:
                out["result"] = second(other)
                other.commit()
            except Exception as exc:
                out["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=1.5)
    out["waited"] = thread.is_alive()
    first.commit()
    first.close()
    thread.join(timeout=30)
    assert not thread.is_alive(), "the second session never finished"
    return out


class TestRaces:
    def _new_session(self) -> Session:
        import purser.db

        return purser.db.get_sessionmaker()()

    def test_two_racing_redemptions_spend_the_code_once(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        first = self._new_session()
        assert password.redeem(
            first, email=MEMBER["email"], code=code, new_password="first-racer-pass"
        )
        out = _racing(
            first,
            lambda s: password.redeem(
                s, email=MEMBER["email"], code=code, new_password="second-racer-pass"
            ),
        )
        assert out["waited"] and "error" not in out
        assert out["result"] is None
        assert len(_audit(db_session, "user.password_reset")) == 1
        with _client(app) as check:
            assert _login(check, MEMBER["email"], "first-racer-pass").status_code == 200
            assert _login(check, MEMBER["email"], "second-racer-pass").status_code == 401

    def test_a_code_replaced_during_a_redemption_sets_nothing(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        member_id = _user(db_session, MEMBER["email"]).id
        first = self._new_session()
        member = first.get(User, member_id)
        assert member is not None
        replacement = password.issue_reset(first, user=member, via="host", actor_token_id=None)
        out = _racing(
            first,
            lambda s: password.redeem(
                s, email=MEMBER["email"], code=code, new_password=NEW_PASSWORD
            ),
        )
        assert out["waited"] and "error" not in out
        assert out["result"] is None
        with _client(app) as person:
            assert _redeem(person, MEMBER["email"], replacement.code).status_code == 200

    def test_two_racing_issues_replace_cleanly(
        self, admin: TestClient, db_session: Session
    ) -> None:
        member_id = _user(db_session, MEMBER["email"]).id
        first = self._new_session()
        member = first.get(User, member_id)
        assert member is not None
        password.issue_reset(first, user=member, via="admin", actor_token_id=None)

        def second(s: Session) -> str:
            again = s.get(User, member_id)
            assert again is not None
            return password.issue_reset(s, user=again, via="host", actor_token_id=None).code

        out = _racing(first, second)
        assert out["waited"] and "error" not in out
        db_session.expire_all()
        (row,) = db_session.execute(select(PasswordReset)).scalars()
        assert row.code_hash == password.code_hash(out["result"])
        assert row.issued_via == "host"


# --------------------------------------------------------------------------
# Serialized with what is in flight (#870): a sign-in or a change that
# verified the old password never outlives a change, a reset or an issued code
# --------------------------------------------------------------------------


class _HeldVerification:
    """Hold the first argon2 verification of ``password`` that succeeds,
    after it has verified, until ``release`` is set: the interleaving a slow
    hash gives a request in flight when the person changes or resets the
    password. No lock is held while it waits (verification takes none), so
    the person's request runs to its commit meanwhile; a lock held across
    verification would make that request wait here instead, and the test
    fail on the 30-second bound rather than hang."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, password: str) -> None:
        import threading

        from purser.admin import security

        self.held = threading.Event()
        self.release = threading.Event()
        self._taken = threading.Lock()
        real = security.verify_password

        def verify(password_hash: str, candidate: str) -> bool:
            ok = real(password_hash, candidate)
            if ok and candidate == password and self._taken.acquire(blocking=False):
                self.held.set()
                assert self.release.wait(30), "the held verification was never released"
            return ok

        monkeypatch.setattr(security, "verify_password", verify)


def _in_thread(fn: Any) -> tuple[Any, dict[str, Any]]:
    """Start ``fn`` in another thread; ``out`` gets its result or error and
    ``out["done"]`` is set when it returns."""
    import threading

    out: dict[str, Any] = {"done": threading.Event()}

    def run() -> None:
        try:
            out["result"] = fn()
        except Exception as exc:  # surfaced by the test's assertions
            out["error"] = exc
        finally:
            out["done"].set()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, out


def _blocked_on_a_lock_or_done(done: Any) -> bool:
    """Wait until some connection to the test database is waiting for a
    lock (True) or ``done`` is set (False). An observed state, not a timing
    guess; the 30-second deadline only turns a hang into a failure."""
    import time

    import purser.db

    deadline = time.monotonic() + 30
    query = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE wait_event_type = 'Lock' AND datname = current_database()"
    )
    with purser.db.get_engine().connect() as conn:
        while time.monotonic() < deadline:
            waiting = conn.execute(query).scalar_one()
            conn.rollback()  # pg_stat_activity is read once per transaction
            if waiting:
                return True
            if done.wait(0.01):
                return False
    raise AssertionError("neither blocked on a lock nor finished within 30 seconds")


class TestSerialization:
    def test_a_sign_in_in_flight_during_a_change_gets_no_session(
        self, app: FastAPI, admin: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _client(app) as person:
            assert _login(person, **_creds(MEMBER)).status_code == 200
            held = _HeldVerification(monkeypatch, MEMBER["password"])
            someone = _client(app, ELSEWHERE)
            thread, out = _in_thread(lambda: _login(someone, **_creds(MEMBER)))
            assert held.held.wait(30)  # verified the old password, not yet signed in
            resp = _change(person, MEMBER["password"])
            assert resp.status_code == 200, resp.text
            held.release.set()
            thread.join(30)
            assert "error" not in out
            # Refused like a wrong password: no session from the old password.
            assert out["result"].status_code == 401
            assert someone.get("/auth/me").status_code == 401
            assert person.get("/auth/me").status_code == 200
            someone.close()

    def test_a_sign_in_in_flight_when_a_code_is_issued_gets_no_session(
        self, app: FastAPI, admin: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held = _HeldVerification(monkeypatch, MEMBER["password"])
        someone = _client(app, ELSEWHERE)
        thread, out = _in_thread(lambda: _login(someone, **_creds(MEMBER)))
        assert held.held.wait(30)  # verified the old password, not yet signed in
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        held.release.set()
        thread.join(30)
        assert "error" not in out
        assert out["result"].status_code == 401
        assert someone.get("/auth/me").status_code == 401
        with _client(app) as person:
            assert _redeem(person, MEMBER["email"], code).status_code == 200
        someone.close()

    def test_a_change_in_flight_when_a_code_is_issued_changes_nothing(
        self, app: FastAPI, admin: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issuing a code ends the sessions at once, a change already
        verifying with one of them included."""
        chosen = "chosen-by-someone-else"
        someone = _client(app, ELSEWHERE)
        assert _login(someone, **_creds(MEMBER)).status_code == 200
        held = _HeldVerification(monkeypatch, MEMBER["password"])
        thread, out = _in_thread(lambda: _change(someone, MEMBER["password"], chosen))
        assert held.held.wait(30)
        code = _issue(admin, db_session, MEMBER["email"]).json()["reset_code"]
        held.release.set()
        thread.join(30)
        assert "error" not in out
        assert out["result"].status_code == 401
        with _client(app, "203.0.113.9") as check:
            assert _login(check, MEMBER["email"], chosen).status_code == 401
            assert _login(check, **_creds(MEMBER)).status_code == 401
        with _client(app) as person:
            assert _redeem(person, MEMBER["email"], code).status_code == 200
        someone.close()

    @pytest.mark.parametrize("writer", ["change", "issue"])
    def test_a_sign_in_that_locked_the_row_first_is_ended(
        self, writer: str, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        """The other order: the sign-in has checked the hash and holds its
        share lock, uncommitted. The change or the issued code waits for it,
        then ends the session it committed."""
        import purser.db
        from purser.admin import service

        member = _user(db_session, MEMBER["email"])
        person = _client(app)
        if writer == "change":
            assert _login(person, **_creds(MEMBER)).status_code == 200
        first = purser.db.get_sessionmaker()()
        try:
            login = service.login_with_password(
                first, email=MEMBER["email"], password=MEMBER["password"]
            )
            assert login is not None
            if writer == "change":
                thread, out = _in_thread(lambda: _change(person, MEMBER["password"]))
            else:
                thread, out = _in_thread(lambda: admin.post(f"/users/{member.id}/password-reset"))
            waited = _blocked_on_a_lock_or_done(out["done"])
            first.commit()
        finally:
            first.close()  # never leave the share lock to the next test's reset
        thread.join(30)
        assert waited, f"the {writer} did not wait for the sign-in holding the row"
        assert "error" not in out and out["result"].status_code in (200, 201)
        with _client(app) as early:
            early.cookies.set("purser_session", login[1])
            assert early.get("/auth/me").status_code == 401
        person.close()

    def test_sign_ins_do_not_wait_for_each_other(self, app: FastAPI, admin: TestClient) -> None:
        """The share lock a sign-in holds until it commits blocks no other
        sign-in to the same account."""
        import purser.db
        from purser.admin import service

        first = purser.db.get_sessionmaker()()
        assert service.login_with_password(
            first, email=MEMBER["email"], password=MEMBER["password"]
        )
        other = _client(app, ELSEWHERE)
        thread, out = _in_thread(lambda: _login(other, **_creds(MEMBER)))
        try:
            assert out["done"].wait(30), "a sign-in waited for another one's commit"
            assert "error" not in out and out["result"].status_code == 200
        finally:
            first.commit()
            first.close()
            thread.join(30)
            other.close()

    @pytest.mark.parametrize("writer", ["change", "issue"])
    def test_a_writer_queued_before_the_sign_in_inserts_its_session_ends_it(
        self,
        writer: str,
        app: FastAPI,
        admin: TestClient,
        db_session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The second lock order: the sign-in holds its share lock and has not
        inserted its session yet when the writer queues behind it. Released,
        the sign-in commits, then the writer runs and ends that session; no
        deadlock either way."""
        import threading

        from purser.admin import service

        member = _user(db_session, MEMBER["email"])
        person = _client(app)
        if writer == "change":
            assert _login(person, **_creds(MEMBER)).status_code == 200

        held, release = threading.Event(), threading.Event()
        taken = threading.Lock()
        real_mint = service._mint_session

        def mint(session: Session, user: User, method: str, **kwargs: Any) -> str:
            # The first session minted after this point is the sign-in's: hold
            # it after its lock and hash check, before the insert.
            if taken.acquire(blocking=False):
                held.set()
                assert release.wait(30), "the held sign-in was never released"
            return real_mint(session, user, method, **kwargs)

        monkeypatch.setattr(service, "_mint_session", mint)
        someone = _client(app, ELSEWHERE)
        signing_in, sign_in = _in_thread(lambda: _login(someone, **_creds(MEMBER)))
        try:
            assert held.wait(30)
            if writer == "change":
                writing, out = _in_thread(lambda: _change(person, MEMBER["password"]))
            else:
                writing, out = _in_thread(lambda: admin.post(f"/users/{member.id}/password-reset"))
            waited = _blocked_on_a_lock_or_done(out["done"])
        finally:
            release.set()
        signing_in.join(30)
        writing.join(30)
        assert not signing_in.is_alive() and not writing.is_alive(), "deadlock or hang"
        assert waited, f"the {writer} did not wait for the sign-in holding the row"
        assert "error" not in sign_in and sign_in["result"].status_code == 200
        assert "error" not in out and out["result"].status_code in (200, 201)
        assert someone.get("/auth/me").status_code == 401
        someone.close()
        person.close()

    def test_a_change_whose_verified_password_was_replaced_writes_nothing(
        self, app: FastAPI, admin: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The hash re-check, apart from the session check: the stored hash
        is replaced while the change verifies, by a writer that leaves the
        change's session alive (none does today; the check is what keeps a
        future one safe). The change is refused as a wrong password."""
        chosen = "chosen-by-someone-else"
        with _client(app) as someone:
            assert _login(someone, **_creds(MEMBER)).status_code == 200
            held = _HeldVerification(monkeypatch, MEMBER["password"])
            thread, out = _in_thread(lambda: _change(someone, MEMBER["password"], chosen))
            assert held.held.wait(30)
            from purser.admin import security

            replaced = security.hash_password("replaced-meanwhile")
            db_session.execute(
                update(User).where(User.email == MEMBER["email"]).values(password_hash=replaced)
            )
            db_session.commit()
            held.release.set()
            thread.join(30)
            assert "error" not in out
            assert out["result"].status_code == 403
            assert out["result"].json()["detail"] == password.WRONG_CURRENT
            assert someone.get("/auth/me").status_code == 200  # its session was not ended
        assert _user(db_session, MEMBER["email"]).password_hash == replaced
        assert not _audit(db_session, "user.password_change")
        assert len(_audit(db_session, "auth.password_change_failed")) == 1


# --------------------------------------------------------------------------
# An admin API token cannot make an administrator, so it cannot reach one
# --------------------------------------------------------------------------


class TestAdminTokenReach:
    def _admin_token(self, admin: TestClient) -> dict[str, str]:
        minted = admin.post(
            "/tokens", json={"name": "my-agent", "scopes": ["read", "write", "admin"]}
        ).json()["token"]
        return {"Authorization": f"Bearer {minted}"}

    def test_a_token_cannot_create_an_administrator(
        self, admin: TestClient, db_session: Session
    ) -> None:
        headers = self._admin_token(admin)
        with TestClient(admin.app) as agent:
            resp = agent.post(
                "/users",
                json={"email": "new-admin@example.com", "role": "admin"},
                headers=headers,
            )
        assert resp.status_code == 403
        assert resp.json()["detail"] == routes.ADMIN_NEEDS_SESSION
        assert not db_session.execute(
            select(User).where(User.email == "new-admin@example.com")
        ).first()

    def test_an_administrators_session_still_can(self, admin: TestClient) -> None:
        resp = admin.post("/users", json={"email": "second-admin@example.com", "role": "admin"})
        assert resp.status_code == 201 and resp.json()["role"] == "admin"

    def test_the_takeover_chain_is_closed(
        self, app: FastAPI, admin: TestClient, db_session: Session
    ) -> None:
        """Token -> a member whose code it got and used -> signed in as that
        member: still no code for anyone else, and no way to an
        administrator's account."""
        headers = self._admin_token(admin)
        planted = "planted@example.com"
        with TestClient(admin.app) as agent:
            made = agent.post("/users", json={"email": planted}, headers=headers)
            assert made.status_code == 201
        real_admin = _user(db_session, ADMIN_CREDENTIALS["email"])
        with _client(app) as puppet:
            assert _redeem(puppet, planted, made.json()["reset_code"]).status_code == 200
            assert puppet.post(f"/users/{real_admin.id}/password-reset").status_code == 403
            assert (
                puppet.post("/users", json={"email": "x@example.com", "role": "admin"}).status_code
                == 403
            )
            assert puppet.get("/users").status_code == 403
        assert not db_session.execute(select(PasswordReset)).first()
        (issued,) = _audit(db_session, "user.password_reset_issued")
        assert issued.entity_id == _user(db_session, planted).id
