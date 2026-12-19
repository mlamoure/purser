"""The one-time setup code on first-run setup (issue #657, DESIGN decision 157).

``POST /auth/setup`` is the one write that needs no credential, so it needs
the code Purser prints to its log. These tests cover the code's lifecycle
(issued once, the same code at every start and in every process, spent by
setup), the refusals, guess limiting, and that the code leaves Purser only
through the one log line.
"""

import json
import logging
import re
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import structlog.testing
from fastapi import FastAPI, routing
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

import purser.db
from purser.admin import auth, setup_code
from purser.admin.throttle import SETUP_MAX_FAILURES, LoginThrottle
from purser.models import AuditLog, SetupCode
from tests.conftest import ADMIN_CREDENTIALS, ADMIN_SETUP, TEST_SETUP_CODE
from tests.test_login_throttle import FakeClock

WRONG_CODE = "0000-0000-0000-0000"
OTHER_ADDRESS = "198.51.100.7"


def _setup(client: TestClient, **changes: Any) -> Any:
    return client.post("/auth/setup", json={**ADMIN_SETUP, **changes})


def _users(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM users")).scalar_one())


def _code_rows(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM setup_code")).scalar_one())


def _audit_rows(db_session: Session, action: str) -> list[AuditLog]:
    stmt = select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.at, AuditLog.id)
    return list(db_session.execute(stmt).scalars())


@pytest.fixture
def no_code(clean_db: None, migrated_engine: Engine) -> None:
    """A database no ``purser serve`` has started on yet: no user, no code."""
    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM setup_code"))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def app(clean_db: None, migrated_engine: Engine, clock: FakeClock) -> FastAPI:
    from purser.api.app import create_app

    app = create_app()
    app.state.setup_throttle = LoginThrottle(
        max_failures=0,
        ip_max_failures=3,
        backoff_seconds=30,
        backoff_max_seconds=120,
        reset_seconds=600,
        clock=clock,
    )
    return app


@pytest.fixture
def throttled_client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


class TestTheCode:
    def test_format_is_four_groups_from_an_unambiguous_alphabet(self) -> None:
        codes = {setup_code.generate() for _ in range(200)}
        assert len(codes) == 200  # 80 random bits: no repeats
        for code in codes:
            groups = code.split("-")
            assert [len(g) for g in groups] == [4, 4, 4, 4]
            assert set("".join(groups)) <= set(setup_code.ALPHABET)
        assert len(setup_code.ALPHABET) == 32
        assert not set("ILOU") & set(setup_code.ALPHABET)

    @pytest.mark.parametrize(
        "typed",
        [
            "k7qm-2xpa-9tdw-4hrc",
            "K7QM2XPA9TDW4HRC",
            "  K7QM 2XPA 9TDW 4HRC  ",
            "k7qm_2xpa.9tdw/4hrc",
        ],
    )
    def test_case_spaces_and_separators_are_not_part_of_the_code(self, typed: str) -> None:
        assert setup_code.normalize(typed) == "K7QM2XPA9TDW4HRC"

    def test_look_alike_letters_are_read_as_the_digits_they_resemble(self) -> None:
        assert setup_code.normalize("O0Il-1LoO") == "00111100"


class TestIssuing:
    def test_a_code_is_issued_once_while_no_user_exists(
        self, no_code: None, db_session: Session, migrated_engine: Engine
    ) -> None:
        first = setup_code.ensure(db_session)
        db_session.commit()
        assert first is not None
        assert setup_code.normalize(first) == first.replace("-", "")
        assert _code_rows(migrated_engine) == 1
        assert [r.entity_type for r in _audit_rows(db_session, "auth.setup_code_issued")] == [
            "system"
        ]

    def test_a_restart_before_setup_gets_the_same_code(
        self, no_code: None, migrated_engine: Engine
    ) -> None:
        """A hash could not be printed again; a new code would change it
        under a person who is about to type the old one."""
        codes = []
        for _ in range(3):  # three starts of `purser serve`
            with purser.db.get_sessionmaker()() as session:
                codes.append(setup_code.ensure(session))
                session.commit()
        assert codes[0] is not None
        assert codes == [codes[0]] * 3
        assert _code_rows(migrated_engine) == 1

    def test_processes_starting_together_agree_on_one_code(
        self, no_code: None, migrated_engine: Engine
    ) -> None:
        """Several API replicas (or serve beside another serve) share the
        database, not memory: each takes the bootstrap lock, the first creates
        the row and the others read it."""

        def start() -> str | None:
            with purser.db.get_sessionmaker()() as session:
                code = setup_code.ensure(session)
                session.commit()
                return code

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = [f.result(timeout=30) for f in [pool.submit(start) for _ in range(6)]]
        assert codes[0] is not None
        assert set(codes) == {codes[0]}
        assert _code_rows(migrated_engine) == 1

    def test_no_code_once_a_user_exists(
        self, admin_client: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        assert setup_code.ensure(db_session) is None
        db_session.commit()
        assert _code_rows(migrated_engine) == 0

    def test_a_member_provisioned_by_sso_before_setup_ends_the_code_too(
        self, clean_db: None, client: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        """With single sign-on configured by environment and provisioning on,
        the provider's user can arrive before the wizard. That user is a
        member; setup is then closed, and no code is left behind."""
        from purser.admin import service

        user, _session = service.login_with_oidc(
            db_session,
            issuer="https://sso.example.com",
            subject="synthetic-subject",
            email="member@example.com",
            email_verified=True,
            display_name=None,
            allow_provision=True,
        )
        db_session.commit()
        assert user.role == "member"
        assert _code_rows(migrated_engine) == 0
        assert _setup(client).status_code == 409
        assert setup_code.ensure(db_session) is None

    def test_the_stored_code_is_ciphertext_that_key_rotation_covers(
        self, clean_db: None, migrated_engine: Engine
    ) -> None:
        from purser import crypto
        from purser.admin.rotate_key import fernet_columns

        with migrated_engine.connect() as conn:
            stored = bytes(conn.execute(text("SELECT code_enc FROM setup_code")).scalar_one())
        assert TEST_SETUP_CODE.encode() not in stored
        assert crypto.decrypt(stored) == TEST_SETUP_CODE
        assert ("setup_code", "code_enc", "id") in fernet_columns()


class TestSetupRoute:
    def test_the_right_code_creates_the_admin(
        self, clean_db: None, client: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        resp = _setup(client)
        assert resp.status_code == 201, resp.text
        assert client.get("/auth/me").json()["user"]["role"] == "admin"
        assert _code_rows(migrated_engine) == 0  # spent in the same transaction
        (row,) = _audit_rows(db_session, "auth.setup")
        assert row.actor_token_id is None
        assert row.before_after is not None
        assert row.before_after["after"]["email"] == ADMIN_CREDENTIALS["email"]

    def test_the_code_as_a_person_types_it(self, clean_db: None, client: TestClient) -> None:
        typed = " " + TEST_SETUP_CODE.lower().replace("-", " ") + " "
        assert _setup(client, setup_code=typed).status_code == 201

    def test_refused_without_a_code(
        self, clean_db: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        resp = client.post("/auth/setup", json=ADMIN_CREDENTIALS)
        assert resp.status_code == 422
        assert ["body", "setup_code"] in [e["loc"] for e in resp.json()["detail"]]
        assert _setup(client, setup_code="").status_code == 422
        assert _setup(client, setup_code=None).status_code == 422
        assert _users(migrated_engine) == 0
        assert client.get("/auth/setup/status").json() == {"setup_needed": True}

    def test_refused_with_a_wrong_code(
        self, clean_db: None, client: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        resp = _setup(client, setup_code=WRONG_CODE)
        assert resp.status_code == 403
        assert resp.json() == {"detail": setup_code.WRONG_CODE}
        assert "set-cookie" not in resp.headers
        assert _users(migrated_engine) == 0
        assert _code_rows(migrated_engine) == 1  # a wrong guess spends nothing
        (row,) = _audit_rows(db_session, "auth.setup_failed")
        assert row.actor_token_id is None and row.entity_type == "system"
        assert row.before_after == {
            "before": None,
            "after": {"ip": "testclient", "reason": "wrong_code"},
        }
        # The right code still works afterwards.
        assert _setup(client).status_code == 201

    def test_near_misses_are_wrong(
        self, clean_db: None, client: TestClient, migrated_engine: Engine
    ) -> None:
        last = TEST_SETUP_CODE[-1]
        for guess in (
            TEST_SETUP_CODE[:-1],  # one symbol short
            TEST_SETUP_CODE + "0",  # one symbol long
            TEST_SETUP_CODE[:-1] + ("2" if last != "2" else "3"),  # last symbol changed
            "-",  # nothing left after normalizing
            "\u00e9" * 16,  # not ASCII
        ):
            assert _setup(client, setup_code=guess).status_code == 403, guess  # five: the limit
        assert _users(migrated_engine) == 0

    def test_refused_with_the_code_after_an_admin_exists(
        self, admin_client: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        """The code is not reusable: setup is closed, and the code is gone."""
        admin_client.cookies.clear()
        resp = _setup(admin_client, email="second@example.com")
        assert resp.status_code == 409
        assert resp.json() == {"detail": "setup already completed"}
        assert _users(migrated_engine) == 1
        # Closed says nothing about the code: a wrong one gets the same answer,
        # and neither is counted or audited as a guess.
        again = _setup(admin_client, email="second@example.com", setup_code=WRONG_CODE)
        assert (again.status_code, again.json()) == (resp.status_code, resp.json())
        assert _audit_rows(db_session, "auth.setup_failed") == []

    def test_a_spent_code_does_not_reopen_setup(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        """Even on a database whose users were removed by hand, the old code
        is dead: setup then waits for the code the next start issues."""
        admin_client.cookies.clear()
        with migrated_engine.begin() as conn:
            conn.execute(text("TRUNCATE users CASCADE"))
        resp = _setup(admin_client)
        assert resp.status_code == 403
        assert resp.json() == {"detail": setup_code.NO_CODE_ISSUED}
        assert _users(migrated_engine) == 0

    def test_refused_when_no_code_was_issued(
        self, no_code: None, client: TestClient, db_session: Session, migrated_engine: Engine
    ) -> None:
        """Fails closed: a process that never ran `purser serve`'s start has
        no code, and no value opens setup."""
        for guess in (TEST_SETUP_CODE, WRONG_CODE):
            resp = _setup(client, setup_code=guess)
            assert resp.status_code == 403
            assert resp.json() == {"detail": setup_code.NO_CODE_ISSUED}
        assert _users(migrated_engine) == 0
        rows = _audit_rows(db_session, "auth.setup_failed")
        assert [r.before_after["after"]["reason"] for r in rows if r.before_after] == [
            "no_code_issued",
            "no_code_issued",
        ]

    def test_the_code_is_compared_in_constant_time(
        self, clean_db: None, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import hmac

        seen: list[tuple[bytes, bytes]] = []
        real = hmac.compare_digest

        def spy(a: bytes, b: bytes) -> bool:
            seen.append((a, b))
            return real(a, b)

        monkeypatch.setattr(setup_code.hmac, "compare_digest", spy)
        assert _setup(client, setup_code=WRONG_CODE).status_code == 403
        assert seen == [
            (
                setup_code.normalize(WRONG_CODE).encode(),
                setup_code.normalize(TEST_SETUP_CODE).encode(),
            )
        ]


class TestGuessLimiting:
    def test_wrong_codes_then_429_with_retry_after(
        self, throttled_client: TestClient, clock: FakeClock, db_session: Session
    ) -> None:
        for _ in range(3):
            assert _setup(throttled_client, setup_code=WRONG_CODE).status_code == 403
        # Locked out: even the right code is refused, without being compared.
        resp = _setup(throttled_client)
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "30"
        assert "30 seconds" in resp.json()["detail"]
        assert "set-cookie" not in resp.headers
        (row,) = _audit_rows(db_session, "auth.setup_throttled")
        assert row.before_after == {
            "before": None,
            "after": {"ip": "testclient", "reason": "throttled", "retry_after": 30},
        }

        clock.advance(30)
        assert _setup(throttled_client).status_code == 201

    def test_a_flood_writes_one_audit_row_per_lockout(
        self, throttled_client: TestClient, clock: FakeClock, db_session: Session
    ) -> None:
        """Every refused attempt used to write a row, so an unauthenticated
        caller could grow the audit log at will until setup was done. Wrong
        codes are bounded by the throttle; of the refusals it makes, only
        the first of each lockout is recorded."""
        statuses = [_setup(throttled_client, setup_code=WRONG_CODE).status_code for _ in range(40)]
        assert statuses == [403] * 3 + [429] * 37
        assert len(_audit_rows(db_session, "auth.setup_failed")) == 3
        assert len(_audit_rows(db_session, "auth.setup_throttled")) == 1

        clock.advance(30)  # the lockout ends: one more guess is admitted
        statuses = [_setup(throttled_client, setup_code=WRONG_CODE).status_code for _ in range(10)]
        assert statuses == [403] + [429] * 9
        db_session.expire_all()
        assert len(_audit_rows(db_session, "auth.setup_failed")) == 4
        throttled = _audit_rows(db_session, "auth.setup_throttled")
        assert [r.before_after["after"]["retry_after"] for r in throttled if r.before_after] == [
            30,
            60,
        ]

    def test_the_throttle_says_which_refusal_is_the_first_of_a_lockout(
        self, clock: FakeClock
    ) -> None:
        from purser.admin.throttle import LoginThrottled

        throttle = LoginThrottle(max_failures=0, ip_max_failures=2, backoff_seconds=30, clock=clock)
        throttle.begin("", OTHER_ADDRESS)
        throttle.begin("", OTHER_ADDRESS)
        firsts = []
        for _ in range(3):
            with pytest.raises(LoginThrottled) as refused:
                throttle.begin("", OTHER_ADDRESS)
            firsts.append(refused.value.first_refusal)
        assert firsts == [True, False, False]
        clock.advance(30)
        throttle.begin("", OTHER_ADDRESS)  # admitted, and locks out again
        with pytest.raises(LoginThrottled) as refused:
            throttle.begin("", OTHER_ADDRESS)
        assert refused.value.first_refusal is True

    def test_a_throttled_attempt_never_reaches_the_comparison(
        self, throttled_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for _ in range(3):
            _setup(throttled_client, setup_code=WRONG_CODE)

        def boom(*_: object, **__: object) -> bool:
            raise AssertionError("a throttled attempt compared the code")

        monkeypatch.setattr(setup_code, "matches", boom)
        assert _setup(throttled_client).status_code == 429

    def test_the_lockout_doubles_and_another_address_is_not_locked_out(
        self, app: FastAPI, clock: FakeClock
    ) -> None:
        with TestClient(app) as attacker, TestClient(app, client=(OTHER_ADDRESS, 50000)) as owner:
            for _ in range(3):
                assert _setup(attacker, setup_code=WRONG_CODE).status_code == 403
            assert _setup(attacker, setup_code=WRONG_CODE).headers["Retry-After"] == "30"
            clock.advance(30)
            assert _setup(attacker, setup_code=WRONG_CODE).status_code == 403
            assert _setup(attacker, setup_code=WRONG_CODE).headers["Retry-After"] == "60"
            # Counted per client address: the owner's browser is unaffected.
            assert _setup(owner).status_code == 201

    def test_the_limit_is_fixed_and_not_switched_off_with_sign_in_throttling(
        self, clean_db: None, migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import purser.config

        monkeypatch.setenv("PURSER_LOGIN_MAX_FAILURES", "0")
        monkeypatch.setenv("PURSER_LOGIN_IP_MAX_FAILURES", "0")
        purser.config.get_settings.cache_clear()
        try:
            from purser.api.app import create_app

            with TestClient(create_app()) as client:
                for _ in range(SETUP_MAX_FAILURES):
                    assert _setup(client, setup_code=WRONG_CODE).status_code == 403
                assert _setup(client).status_code == 429
        finally:
            purser.config.get_settings.cache_clear()


class TestNoLeak:
    def test_no_response_and_no_log_line_carries_the_code(
        self,
        clean_db: None,
        client: TestClient,
        db_session: Session,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Everything the API says and logs across a refused and a successful
        setup, and everything it stores in the audit log."""
        caplog.set_level(logging.DEBUG)
        said = []
        for resp in (
            client.get("/auth/setup/status"),
            client.get("/auth/methods"),
            client.post("/auth/setup", json=ADMIN_CREDENTIALS),  # 422
            _setup(client, setup_code=WRONG_CODE),  # 403
            _setup(client, email="not-an-email", setup_code=WRONG_CODE),  # 422
            client.get("/auth/setup/status"),
            _setup(client),  # 201
            client.get("/auth/me"),
            client.get("/auth/encryption-key"),
            client.get("/audit"),
            client.get("/openapi.json"),
        ):
            said.append(resp.text + json.dumps(dict(resp.headers)))
        captured = capsys.readouterr()
        logged = caplog.text + captured.out + captured.err
        stored = json.dumps(
            [
                [row.action, row.before_after, row.detail]
                for row in db_session.execute(select(AuditLog)).scalars()
            ]
        )
        for form in (TEST_SETUP_CODE, setup_code.normalize(TEST_SETUP_CODE)):
            assert form not in "".join(said)
            assert form not in logged
            assert form not in stored
        # The wrong guess is not kept either: an audit row holds no code at all.
        assert WRONG_CODE not in stored

    def test_the_status_probe_says_only_whether_setup_is_needed(
        self, clean_db: None, client: TestClient
    ) -> None:
        """Nothing but the setup call itself tells a caller whether a code is
        right: the probe is the same before and after wrong guesses."""
        before = client.get("/auth/setup/status")
        _setup(client, setup_code=WRONG_CODE)
        after = client.get("/auth/setup/status")
        assert before.json() == after.json() == {"setup_needed": True}

    def test_the_encryption_key_needs_the_admin_session_setup_gives(
        self, clean_db: None, client: TestClient
    ) -> None:
        assert client.get("/auth/encryption-key").status_code == 401
        _setup(client, setup_code=WRONG_CODE)
        assert client.get("/auth/encryption-key").status_code == 401
        assert client.post("/auth/encryption-key/ack").status_code == 401
        assert _setup(client).status_code == 201
        assert client.get("/auth/encryption-key").status_code == 200


# Every route that answers without a token, pinned: a new one must be added
# here on purpose, and none of them but POST /auth/setup writes. Before the
# first administrator exists these are everything a caller can reach.
UNAUTHENTICATED_ROUTES = {
    ("GET", "/auth/setup/status"),  # a boolean
    ("GET", "/auth/methods"),  # booleans
    ("POST", "/auth/setup"),  # needs the setup code
    ("POST", "/auth/login"),  # needs an account's password; none exists yet
    ("POST", "/auth/password/reset"),  # needs a reset code; none exists without a user
    ("GET", "/auth/oidc/login"),  # redirects to the configured provider
    ("GET", "/auth/oidc/callback"),  # needs the provider's signed id_token
    # OAuth for native clients (#1330): metadata; a redirect to the sign-in
    # page; codes and refresh tokens no one has before a user signs in.
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/oauth/authorize"),
    ("POST", "/oauth/token"),
    ("POST", "/oauth/revoke"),
    ("GET", "/llms.txt"),
    ("GET", "/source"),
    ("GET", "/healthz"),
    ("GET", "/mcp"),  # redirects to the mount, which checks the bearer token
    ("POST", "/mcp"),
    ("DELETE", "/mcp"),
}


def test_the_routes_that_answer_without_a_token_are_pinned(client: TestClient) -> None:
    def calls(dependant: Any, found: set[Any]) -> set[Any]:
        for dep in dependant.dependencies:
            found.add(dep.call)
            calls(dep, found)
        return found

    walked = 0
    open_routes = set()
    for route in routing.iter_route_contexts(client.app.routes):  # type: ignore[attr-defined]
        if not route.methods or getattr(route, "dependant", None) is None:
            continue
        walked += 1
        if auth.get_current_token not in calls(route.dependant, set()):
            open_routes |= {(m, route.path) for m in route.methods if m != "HEAD"}
    assert walked > 150  # the walk saw the included routers, not just the app's own
    spa = {r for r in open_routes if r[1] in ("/", "/{spa_path:path}")}  # the built bundle
    assert open_routes - spa == UNAUTHENTICATED_ROUTES


class TestAnnounce:
    def test_serve_prints_the_code_as_one_log_line(
        self, no_code: None, capsys: pytest.CaptureFixture[str]
    ) -> None:
        setup_code.announce()
        (line,) = capsys.readouterr().out.splitlines()
        record = json.loads(line)
        assert record["event"] == setup_code.LOG_EVENT
        assert record["level"] == "info"
        with purser.db.get_sessionmaker()() as session:
            row = session.get(SetupCode, True)
            assert row is not None
            assert record["setup_code"] == row.code
        # What the guides tell people to run finds it.
        assert "setup_code" in line

    def test_every_start_prints_the_same_code_until_setup_is_done(
        self, no_code: None, client: TestClient, capsys: pytest.CaptureFixture[str]
    ) -> None:
        setup_code.announce()
        setup_code.announce()
        first, second = (json.loads(x) for x in capsys.readouterr().out.splitlines())
        assert first["setup_code"] == second["setup_code"]

        assert _setup(client, setup_code=first["setup_code"]).status_code == 201
        setup_code.announce()
        assert capsys.readouterr().out == ""  # an instance with an admin prints nothing

    def test_the_log_level_cannot_hide_the_line(
        self, no_code: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import io
        import types

        from purser.logging import configure_logging

        # Not capsys: configure_logging binds the logger to the stdout of the
        # moment, and a captured one would be closed under later tests.
        out = io.StringIO()
        monkeypatch.setattr(setup_code, "sys", types.SimpleNamespace(stdout=out))
        configure_logging("CRITICAL")
        try:
            setup_code.announce()
        finally:
            configure_logging("INFO")
        assert json.loads(out.getvalue())["setup_code"]

    def test_serve_announces_after_migrating_and_before_serving(
        self, no_code: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from purser import cli, servers

        order: list[str] = []
        monkeypatch.setenv("PURSER_DISABLE_SCHEDULER", "1")
        import purser.config

        purser.config.get_settings.cache_clear()
        # The command's own logging would bind to the runner's stdout.
        monkeypatch.setattr(cli, "configure_logging", lambda _level: None)
        # A structlog-shaped stand-in: the command logs with keywords
        # (reason=...), which a stdlib logger rejects once an earlier test
        # has turned INFO on.
        monkeypatch.setattr(cli, "log", structlog.testing.CapturingLogger())
        monkeypatch.setattr(cli, "_run_migrations_checked", lambda: order.append("migrate"))
        monkeypatch.setattr(setup_code, "announce", lambda: order.append("announce"))
        monkeypatch.setattr(servers, "run", lambda *a, **k: order.append("serve") or [])
        from purser.search import textcache

        monkeypatch.setattr(textcache, "start_background", lambda: None)
        try:
            result = CliRunner().invoke(cli.app, ["serve"])
        finally:
            purser.config.get_settings.cache_clear()
        assert result.exit_code == 0, result.output
        assert order == ["migrate", "announce", "serve"]

    def test_the_worker_issues_no_code(
        self, no_code: None, monkeypatch: pytest.MonkeyPatch, migrated_engine: Engine
    ) -> None:
        """Only the role that serves the wizard announces; a worker starting
        first leaves the code to `serve`."""
        from purser import cli

        monkeypatch.setattr(cli, "configure_logging", lambda _level: None)
        # A structlog-shaped stand-in: the command logs with keywords
        # (reason=...), which a stdlib logger rejects once an earlier test
        # has turned INFO on.
        monkeypatch.setattr(cli, "log", structlog.testing.CapturingLogger())
        monkeypatch.setattr(cli, "_run_migrations_checked", lambda: None)

        class Stop(Exception):
            pass

        def stop(_: float) -> None:
            raise Stop

        class Scheduler:
            def start(self) -> None: ...

        import purser.scheduler

        monkeypatch.setattr(purser.scheduler, "build_scheduler", Scheduler)
        monkeypatch.setattr(cli.time, "sleep", stop)
        result = CliRunner().invoke(cli.app, ["worker"])
        assert isinstance(result.exception, Stop)
        assert _code_rows(migrated_engine) == 0


class TestTheGuidesAgreeWithTheCode:
    """The log line, the wizard and the setup pages name one command; a
    change to the line's shape must not leave the guide reading nothing."""

    ROOT = Path(__file__).resolve().parent.parent
    DOCS = ROOT / "docs/src/content/docs"
    HUMAN_COMMAND = "docker compose logs purser | grep setup_code"

    def _guide_command(self) -> str:
        guide = (self.DOCS / "tutorials/ai-setup.md").read_text()
        (command,) = [line for line in guide.splitlines() if line.startswith("docker compose logs")]
        return command

    def test_the_guides_command_prints_exactly_the_code(
        self, no_code: None, capsys: pytest.CaptureFixture[str]
    ) -> None:
        setup_code.announce()
        setup_code.announce()  # a restart: the guide takes the last line
        log = capsys.readouterr().out
        code = json.loads(log.splitlines()[-1])["setup_code"]
        # As `docker compose logs` shows it, among other lines.
        shown = '{"event": "migrations applied", "level": "info"}\n' + log
        prefix, _, pipeline = self._guide_command().partition(" | ")
        assert prefix == "docker compose logs --no-log-prefix purser"
        result = subprocess.run(
            ["sh", "-c", pipeline], input=shown, capture_output=True, text=True, check=True
        )
        assert result.stdout == code + "\n"

    def test_the_wizard_the_refusal_and_the_pages_name_the_same_command(self) -> None:
        wizard = (self.ROOT / "frontend/src/pages/wizard/CreateAdminStep.tsx").read_text()
        assert f'SETUP_CODE_COMMAND = "{self.HUMAN_COMMAND}"' in wizard
        assert self.HUMAN_COMMAND in setup_code.WRONG_CODE
        for page in (
            "tutorials/quickstart.md",
            "how-to/docker-compose.md",
            "explanation/security.md",
        ):
            text = " ".join((self.DOCS / page).read_text().split())
            assert self.HUMAN_COMMAND in text, page
        # The human command finds the line the code is on.
        assert "setup_code" in json.dumps({"setup_code": "x"})

    def _start_over_blocks(self, page: str) -> list[str]:
        """The bash blocks of a page that belong to starting over: the
        read-only look and the guarded delete."""
        text = (self.DOCS / page).read_text()
        blocks = re.findall(r"```bash\n(.*?)```", text, re.S)
        return [b for b in blocks if "FROM accounts WHERE NOT is_virtual" in b]

    def test_both_setup_pages_give_the_same_start_over_commands(self) -> None:
        guide = self._start_over_blocks("tutorials/ai-setup.md")
        howto = self._start_over_blocks("how-to/docker-compose.md")
        assert len(guide) == 2 and guide == howto
        look, delete = guide
        # Looking changes nothing and is tied to the Purser directory.
        assert look.startswith("grep -q 'image: ghcr.io/mlamoure/purser:' docker-compose.yml && ")
        assert "docker compose exec -T postgres psql -U purser -d purser" in look
        for word in ("down", "rm ", "DELETE", "UPDATE", "DROP", "TRUNCATE"):
            assert word not in look, word
        # Every destructive command sits on one line, behind the directory
        # guard, and after the copy was written and found non-empty.
        (destructive,) = [x for x in delete.splitlines() if "down -v" in x or "rm .env" in x]
        assert destructive.strip() == (
            "&& grep -q 'image: ghcr.io/mlamoure/purser:' docker-compose.yml"
            " && docker compose down -v && rm .env \\"
        )
        order = [
            delete.index(part)
            for part in (
                "STOP: this is not the purser directory",
                "STOP: this installation holds records",
                "pg_dump -U purser --format=custom purser >",
                'cp .env "$KEEP/env"',
                '[ -s "$KEEP/purser.dump" ] && [ -s "$KEEP/env" ]',
                "docker compose down -v",
            )
        ]
        assert order == sorted(order)
        assert 'KEEP="$HOME/purser-discarded-' in delete  # outside the purser directory
        for page in ("tutorials/ai-setup.md", "how-to/docker-compose.md"):
            text = " ".join((self.DOCS / page).read_text().split())
            assert "forgotten password is not this case" in text.replace("*", ""), page

    def _verdict_sql(self) -> str:
        delete = self._start_over_blocks("tutorials/ai-setup.md")[1]
        (sql,) = re.findall(r'-At -c "(SELECT .*?)"\)" != t \]', delete)
        return sql

    @staticmethod
    def _run(engine: Engine, sql: str, *, bank_connections: int = 0) -> Any:
        """One row of ``sql`` on this test's own picture of the database.
        ``connections`` is the one table the pages' queries read that
        ``reset_db`` keeps (feed tests leave rows in it), so the query runs
        against a temporary table of that name, which shadows it for this
        connection only."""
        with engine.connect() as conn:
            conn.execute(text("CREATE TEMP TABLE connections (id int) ON COMMIT DROP"))
            for n in range(bank_connections):
                conn.execute(text("INSERT INTO connections VALUES (:n)"), {"n": n})
            row = conn.execute(text(sql)).one()
            conn.rollback()
            return row

    def test_the_delete_check_passes_only_an_unused_installation_with_a_new_admin(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        """The SQL the pages run before deleting, against real states. The
        first-run seed (categories, equity) is not "records"."""
        sql = self._verdict_sql()

        def verdict(**state: int) -> Any:
            return self._run(migrated_engine, sql, **state)[0]

        def age_admin(interval: str) -> None:
            with migrated_engine.begin() as conn:
                conn.execute(text(f"UPDATE users SET created_at = now() - interval '{interval}'"))

        assert verdict() is True  # set up a moment ago, nothing in it
        assert verdict(bank_connections=1) is False  # someone connected a bank
        age_admin("61 minutes")
        assert verdict() is False  # could be an installation in use
        age_admin("0 minutes")
        assert admin_client.post(
            "/categories",
            json={"name": "Dining", "type": "category_expense", "path": "expenses.dining_out"},
        ).is_success
        assert verdict() is True  # a category is not an account
        assert admin_client.post(
            "/accounts", json={"name": "Checking", "type": "checking", "path": "assets.checking"}
        ).is_success
        assert verdict() is False  # someone's account

    def test_the_delete_check_is_not_true_without_an_admin(
        self, clean_db: None, migrated_engine: Engine
    ) -> None:
        assert self._run(migrated_engine, self._verdict_sql())[0] is None

    def test_the_look_command_reports_the_facts_in_words(
        self, admin_client: TestClient, migrated_engine: Engine
    ) -> None:
        look = self._start_over_blocks("tutorials/ai-setup.md")[0]
        (sql,) = re.findall(r'-c "(SELECT .*)"$', look.strip())
        assert tuple(self._run(migrated_engine, sql, bank_connections=2)) == (
            "accounts", 0, "transactions", 0, "bank_connections", 2,
            "admin_created_minutes_ago", 0,
        )  # fmt: skip
