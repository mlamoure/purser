"""Forwarded headers are believed only from the proxy FORWARDED_ALLOW_IPS names
(issue #784, DESIGN decision 163).

``purser serve`` used to leave uvicorn's proxy defaults in place: proxy
headers on, trusted from 127.0.0.1 and ::1. A caller whose connection came
from loopback could then pick the key of the sign-in throttle (decision 59)
and of the first-run setup throttle (decision 157) with each request. These
tests take the uvicorn options ``purser serve`` itself passes, serve the app
with them on a real socket and connect from loopback, so the client address
the routes see is the one uvicorn computes from the connection, not one a
test client injects.
"""

import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import structlog
import uvicorn
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from structlog.testing import capture_logs
from typer.testing import CliRunner

from purser.config import get_settings
from purser.models import AuditLog
from tests.conftest import ADMIN_SETUP

WRONG_CODE = "0000-0000-0000-0000"
WRONG_PASSWORD = "not-the-password-7f3a"
PUBLIC = "https://purser.example.com"
# Addresses a caller rotates through, one per request (documentation range).
ROTATING = [f"203.0.113.{n}" for n in range(1, 9)]


@pytest.fixture
def env(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """A clean slate for the variables these tests set; settings re-read.
    ``purser serve`` needs the test database's settings (migrated_engine)."""
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    monkeypatch.setenv("PURSER_DISABLE_SCHEDULER", "true")
    get_settings.cache_clear()
    yield monkeypatch
    monkeypatch.undo()
    get_settings.cache_clear()


def serve_options(env: pytest.MonkeyPatch, logs: list[Any] | None = None) -> dict[str, Any]:
    """Run ``purser serve`` up to the point where it starts uvicorn and
    return what it passes; ``logs`` receives what it logged. Migrations
    already ran for the session; the search cache and logging setup are left
    alone, being process-global."""
    from purser import cli

    captured: dict[str, Any] = {}

    def run(_renewer: object, *, https_port: int, **kwargs: Any) -> list[int]:
        captured.update(kwargs)
        return []

    env.setattr(cli, "_run_migrations_checked", lambda: None)
    env.setattr(cli, "configure_logging", lambda _level: None)
    env.setattr("purser.search.textcache.start_background", lambda: None)
    env.setattr("purser.servers.run", run)
    # The module logger caches its output on first use, and an earlier test's
    # configure_logging may have bound it to a stream since closed (another
    # CliRunner's). A fresh logger under capture_logs writes nowhere.
    env.setattr(cli, "log", structlog.get_logger(cli.__name__))
    get_settings.cache_clear()
    with capture_logs() as captured_logs:
        result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0, (result.output, result.exception)
    if logs is not None:
        logs.extend(captured_logs)
    return captured


class Served:
    """The app served by uvicorn with ``purser serve``'s own options, on a
    free loopback port in a thread."""

    def __init__(self, options: dict[str, Any]) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = int(s.getsockname()[1])
        settings = {k: v for k, v in options.items() if k not in ("app", "host", "port")}
        config = uvicorn.Config(
            options["app"], host="127.0.0.1", port=self.port, log_level="error", **settings
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> httpx.Client:
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("server failed to start")
            time.sleep(0.05)
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=30)
        return self.client

    def __exit__(self, *_exc: object) -> None:
        self.client.close()
        self.server.should_exit = True
        self.thread.join(timeout=10)


def _audit(db_session: Session, action: str) -> list[dict[str, Any]]:
    db_session.expire_all()
    stmt = select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.at, AuditLog.id)
    rows = db_session.execute(stmt).scalars()
    return [row.before_after["after"] for row in rows if row.before_after]


def _wrong_setup(client: httpx.Client, forwarded_for: str) -> int:
    resp = client.post(
        "/auth/setup",
        json={**ADMIN_SETUP, "setup_code": WRONG_CODE},
        headers={"X-Forwarded-For": forwarded_for},
    )
    return resp.status_code


def _wrong_login(client: httpx.Client, n: int, forwarded_for: str) -> int:
    """A failed sign-in for a new email each time, so only the per-address
    count can refuse it."""
    resp = client.post(
        "/auth/login",
        json={"email": f"guess{n}@example.com", "password": WRONG_PASSWORD},
        headers={"X-Forwarded-For": forwarded_for},
    )
    return resp.status_code


class TestServeOptions:
    """What ``purser serve`` hands uvicorn, and what it says at start."""

    @pytest.mark.parametrize("value", [None, "", "172.30.80.1"])
    def test_uvicorn_never_applies_forwarded_headers_itself(
        self, env: pytest.MonkeyPatch, value: str | None
    ) -> None:
        """The app does (ForwardedHeaders): uvicorn's own default would
        believe 127.0.0.1 and ::1 whatever the variable says."""
        if value is not None:
            env.setenv("FORWARDED_ALLOW_IPS", value)
        options = serve_options(env)
        assert options["proxy_headers"] is False
        assert "forwarded_allow_ips" not in options
        # The rest is as before: one app, built by the server (#1332 serves
        # it on the HTTPS port too, purser.servers).
        assert options["factory"] is True
        assert options["app"]() is options["app"]()

    def test_the_start_says_which(self, env: pytest.MonkeyPatch) -> None:
        logs: list[Any] = []
        serve_options(env, logs)
        events = [e for e in logs if e["event"].startswith("forwarded headers")]
        assert [e["event"] for e in events] == ["forwarded headers not trusted"]
        env.setenv("FORWARDED_ALLOW_IPS", "172.30.80.1")
        logs.clear()
        serve_options(env, logs)
        events = [e for e in logs if e["event"].startswith("forwarded headers")]
        assert [(e["event"], e["log_level"]) for e in events] == [
            ("forwarded headers trusted", "info")
        ]
        assert events[0]["from_addresses"] == "172.30.80.1"

    @pytest.mark.parametrize("value", ["*", " * ", "0.0.0.0/0", "::/0", "172.30.80.1,::/0"])
    def test_a_list_that_trusts_everyone_is_a_warning(
        self, env: pytest.MonkeyPatch, value: str
    ) -> None:
        """#784 review: allowed, since a person may mean it, but never with
        only the routine line: it reopens the hole for every client."""
        env.setenv("FORWARDED_ALLOW_IPS", value)
        logs: list[Any] = []
        serve_options(env, logs)
        events = [e for e in logs if e["event"].startswith("forwarded headers")]
        assert [(e["event"], e["log_level"]) for e in events] == [
            ("forwarded headers trusted from every address", "warning")
        ]
        assert "any client can choose the address" in events[0]["consequence"]
        assert events[0]["from_addresses"] == value.strip()


@pytest.mark.usefixtures("clean_db")
class TestNoProxyNamed:
    """FORWARDED_ALLOW_IPS unset: a caller on loopback cannot choose its key."""

    def test_rotating_forwarded_for_does_not_change_the_setup_throttle_key(
        self, env: pytest.MonkeyPatch, db_session: Session
    ) -> None:
        with Served(serve_options(env)) as client:
            codes = [_wrong_setup(client, address) for address in ROTATING]
        # Five wrong codes from one address, then the lockout (decision 157).
        assert codes == [403] * 5 + [429] * 3
        failed = _audit(db_session, "auth.setup_failed")
        assert [row["ip"] for row in failed] == ["127.0.0.1"] * 5
        # The first refusal of the lockout only (#752): a caller on loopback
        # cannot write audit rows at will either.
        throttled = _audit(db_session, "auth.setup_throttled")
        assert [row["ip"] for row in throttled] == ["127.0.0.1"]

    def test_rotating_forwarded_for_does_not_change_the_sign_in_throttle_key(
        self, env: pytest.MonkeyPatch, db_session: Session
    ) -> None:
        env.setenv("PURSER_LOGIN_IP_MAX_FAILURES", "3")
        with Served(serve_options(env)) as client:
            codes = [_wrong_login(client, n, address) for n, address in enumerate(ROTATING[:5])]
        assert codes == [401] * 3 + [429] * 2
        failed = _audit(db_session, "auth.login_failed")
        assert {row["ip"] for row in failed} == {"127.0.0.1"}
        throttled = _audit(db_session, "auth.login_throttled")
        assert [row["limited_by"] for row in throttled] == [["ip"], ["ip"]]

    def test_an_untrusted_tls_proxy_keeps_secure_cookies_and_browser_writes(
        self, env: pytest.MonkeyPatch
    ) -> None:
        """Behind a proxy that terminates TLS and is not trusted, the scheme
        Purser sees is http. Nothing that matters reads it: the cookie's
        Secure flag follows PURSER_PUBLIC_URL, and a browser write through
        the proxy names Purser's public address as its origin."""
        env.setenv("PURSER_PUBLIC_URL", PUBLIC)
        proxied = {
            "Host": "purser.example.com",
            "X-Forwarded-For": "198.51.100.7",
            "X-Forwarded-Proto": "https",
        }
        with Served(serve_options(env)) as client:
            created = client.post("/auth/setup", json=ADMIN_SETUP, headers=proxied)
            assert created.status_code == 201, created.text
            cookie = created.headers["set-cookie"]
            assert "Secure" in cookie
            session = cookie.split(";", 1)[0]
            accounts = (("Checking", "checking"), ("Savings", "savings"))
            browsers = ({"Sec-Fetch-Site": "same-origin"}, {"Origin": PUBLIC})
            for (name, kind), browser in zip(accounts, browsers, strict=True):
                resp = client.post(
                    "/accounts",
                    json={"name": name, "type": kind, "path": f"assets.{kind}"},
                    headers={**proxied, **browser, "Cookie": session},
                )
                assert resp.status_code == 201, (browser, resp.text)

    def test_a_request_with_ignored_forwarded_headers_is_said_once(
        self, env: pytest.MonkeyPatch
    ) -> None:
        # Captured once serving: create_app configures logging when it starts.
        with Served(serve_options(env)) as client, capture_logs() as logs:
            client.get("/healthz")
            for address in ROTATING[:3]:
                client.get("/healthz", headers={"X-Forwarded-For": address})
        notices = [e for e in logs if e["event"] == "forwarded headers ignored"]
        assert len(notices) == 1
        assert "FORWARDED_ALLOW_IPS is not set" in notices[0]["reason"]
        # No address of any kind: the caller may be a client, not a proxy.
        text = repr(notices[0])
        assert "127.0.0.1" not in text
        assert not any(address in text for address in ROTATING)


@pytest.mark.usefixtures("clean_db")
class TestProxyNamed:
    """FORWARDED_ALLOW_IPS naming the proxy: the forwarded client address is
    used, as before #784."""

    def test_each_forwarded_client_has_its_own_setup_throttle(
        self, env: pytest.MonkeyPatch, db_session: Session
    ) -> None:
        env.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
        with Served(serve_options(env)) as client:
            rotating = [_wrong_setup(client, address) for address in ROTATING]
            repeated = [_wrong_setup(client, "198.51.100.7") for _ in range(6)]
        assert rotating == [403] * 8
        assert repeated == [403] * 5 + [429]
        failed = _audit(db_session, "auth.setup_failed")
        assert [row["ip"] for row in failed] == ROTATING + ["198.51.100.7"] * 5

    def test_each_forwarded_client_has_its_own_sign_in_count(
        self, env: pytest.MonkeyPatch, db_session: Session
    ) -> None:
        env.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
        env.setenv("PURSER_LOGIN_IP_MAX_FAILURES", "3")
        with Served(serve_options(env)) as client:
            rotating = [_wrong_login(client, n, a) for n, a in enumerate(ROTATING[:5])]
            repeated = [_wrong_login(client, 10 + n, "198.51.100.7") for n in range(4)]
        assert rotating == [401] * 5
        assert repeated == [401] * 3 + [429]
        failed = _audit(db_session, "auth.login_failed")
        assert [row["ip"] for row in failed] == ROTATING[:5] + ["198.51.100.7"] * 3

    def test_a_peer_off_the_list_is_ignored_and_said(
        self, env: pytest.MonkeyPatch, db_session: Session
    ) -> None:
        """#784 review: the list names another proxy; requests from loopback
        carrying 127.0.0.1 in X-Forwarded-For are still the peer's own, they
        are throttled together, and the log says so once."""
        env.setenv("FORWARDED_ALLOW_IPS", "172.30.80.1")
        with Served(serve_options(env)) as client, capture_logs() as logs:
            codes = [_wrong_setup(client, f"127.0.0.1, {address}") for address in ROTATING]
        assert codes == [403] * 5 + [429] * 3
        assert {row["ip"] for row in _audit(db_session, "auth.setup_failed")} == {"127.0.0.1"}
        notices = [e for e in logs if e["event"] == "forwarded headers ignored"]
        assert len(notices) == 1
        assert "did not come from an address in FORWARDED_ALLOW_IPS" in notices[0]["reason"]

    def test_forwarded_proto_is_applied_only_from_a_named_proxy(
        self, env: pytest.MonkeyPatch
    ) -> None:
        """X-Forwarded-Proto follows the same switch. The visible effect: a
        browser without Sec-Fetch-Site, at a name Purser was not given, is
        judged by the address it used; with the proxy trusted that address
        is https, as the browser's Origin says."""
        env.setenv("PURSER_PUBLIC_URL", PUBLIC)
        other = "https://purser.internal.example.com"
        proxied = {
            "Host": "purser.internal.example.com",
            "X-Forwarded-For": "198.51.100.7",
            "X-Forwarded-Proto": "https",
        }
        results = {}
        for trusted in (None, "127.0.0.1"):
            if trusted:
                env.setenv("FORWARDED_ALLOW_IPS", trusted)
            from tests.conftest import reset_db

            reset_db(_engine())
            with Served(serve_options(env)) as client:
                created = client.post("/auth/setup", json=ADMIN_SETUP, headers=proxied)
                assert created.status_code == 201, created.text
                session = created.headers["set-cookie"].split(";", 1)[0]
                resp = client.post(
                    "/accounts",
                    json={"name": "Checking", "type": "checking", "path": "assets.checking"},
                    headers={**proxied, "Origin": other, "Cookie": session},
                )
                results[trusted] = resp.status_code
        assert results == {None: 403, "127.0.0.1": 201}


def _engine() -> Engine:
    import purser.db

    return purser.db.get_engine()
