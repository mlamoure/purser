"""Several ``purser serve`` processes on one pair of ports (#1435, decision 376).

``PURSER_SERVE_PROCESSES`` above 1 binds the HTTP and HTTPS ports once and
serves them from that many spawned processes. These tests start the real
command in a subprocess against the test database: both ports answer, a
``/live`` subscription on one process hears a write committed by another
process, a stop signal ends every process, and a child that dies takes the
rest down so the container restarts them all. The scheduler must be in
``purser worker`` first.
"""

import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from structlog.testing import capture_logs
from typer.testing import CliRunner

from purser import servers
from purser.config import get_settings

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads the process tree from /proc"
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _children(pid: int) -> list[int]:
    """The serve processes ``pid`` spawned (not multiprocessing's resource
    tracker), from /proc."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        parent = int(stat.rsplit(")", 1)[1].split()[1])
        if parent == pid and b"spawn_main" in cmdline:
            found.append(int(entry.name))
    return found


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _get(url: str, context: ssl.SSLContext | None = None) -> int:
    with urllib.request.urlopen(url, timeout=10, context=context) as response:
        return int(response.status)


class Serve:
    """``purser serve`` with two processes, in a subprocess."""

    def __init__(self, http_port: int, https_port: int) -> None:
        self.http_port, self.https_port = http_port, https_port
        env = {
            **os.environ,
            "PURSER_SERVE_PROCESSES": "2",
            "PURSER_DISABLE_SCHEDULER": "true",
            "PURSER_HOST": "127.0.0.1",
            "PURSER_PORT": str(http_port),
            "PURSER_HTTPS_PORT": str(https_port),
            "PURSER_LOG_LEVEL": "WARNING",
        }
        self.process = subprocess.Popen(
            [sys.executable, "-c", "from purser.cli import app; app()", "serve"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def wait_ready(self) -> list[int]:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            assert self.process.poll() is None, self.stderr()
            children = _children(self.process.pid)
            try:
                if len(children) == 2 and _get(self.url("/healthz")) == 200:
                    return children
            except OSError:
                pass
            time.sleep(0.25)
        pytest.fail(f"purser serve did not start: {self.stderr()}")

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.http_port}{path}"

    def stderr(self) -> str:
        if self.process.poll() is None:
            return ""
        assert self.process.stderr is not None
        return self.process.stderr.read().decode(errors="replace")[-4000:]

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(30)


@pytest.fixture
def served(migrated_engine: Engine) -> Iterator[Serve]:
    serve = Serve(_free_port(), _free_port())
    try:
        yield serve
    finally:
        serve.stop()


@linux_only
def test_two_processes_serve_both_ports_and_hear_other_processes_writes(
    admin_client: TestClient, served: Serve
) -> None:
    from websockets.sync.client import connect

    token = admin_client.post(
        "/tokens", json={"name": "Example Agent", "scopes": ["read", "write"]}
    ).json()["token"]
    children = served.wait_ready()
    assert len(set(children)) == 2

    # The HTTPS port is the parent's socket too, served by the children.
    # (Only that it answers TLS here; tests/test_tls.py checks the chain.)
    unverified = ssl.create_default_context()
    unverified.check_hostname = False
    unverified.verify_mode = ssl.CERT_NONE
    assert _get(f"https://127.0.0.1:{served.https_port}/healthz", unverified) == 200

    # A write committed by another process (this test's own app) reaches
    # the serve process that holds the socket through Postgres NOTIFY.
    with connect(
        f"ws://127.0.0.1:{served.http_port}/live",
        additional_headers={"Authorization": f"Bearer {token}"},
    ) as live:
        live.send(json.dumps({"type": "subscribe", "id": "accounts", "path": "/accounts"}))
        frame = _next(live, ("snapshot", "update"))
        assert frame["status"] == 200 and frame["body"] == []
        created = admin_client.post(
            "/accounts",
            json={"name": "Example Checking", "type": "checking", "path": "assets.example"},
        )
        assert created.status_code == 201, created.text
        update = _next(live, ("update",))
        assert [account["name"] for account in update["body"]] == ["Example Checking"]

    # A stop signal stops every process, and the parent ends by it.
    served.process.send_signal(signal.SIGTERM)
    assert served.process.wait(60) == -signal.SIGTERM
    assert not [pid for pid in children if _alive(pid)]


@linux_only
def test_a_settings_write_on_one_process_reaches_another_process_live(
    admin_client: TestClient, served: Serve
) -> None:
    """Each process caches the runtime settings (appsettings, 30 s). A
    process that did not make the write drops its copy when the write's
    notice arrives, so its /live re-run answers with the new value instead of
    recording the old answer again (#1435 review). The write is made by this
    test's own app, a process apart from every serve child."""
    from websockets.sync.client import connect

    token = admin_client.post(
        "/tokens", json={"name": "Example Admin Agent", "scopes": ["read", "write", "admin"]}
    ).json()["token"]
    served.wait_ready()
    with connect(
        f"ws://127.0.0.1:{served.http_port}/live",
        additional_headers={"Authorization": f"Bearer {token}"},
    ) as live:
        live.send(json.dumps({"type": "subscribe", "id": "config", "path": "/config"}))
        frame = _next(live, ("snapshot", "update"), "config")
        # The snapshot put the current settings in that child's cache.
        assert frame["body"]["values"]["transfer_window_days"] == 5
        saved = admin_client.put("/config", json={"transfer_window_days": 2})
        assert saved.status_code == 200, saved.text
        update = _next(live, ("update",), "config", timeout=10)
        assert update["body"]["values"]["transfer_window_days"] == 2


@linux_only
def test_a_child_that_dies_stops_the_others(served: Serve) -> None:
    first, second = served.wait_ready()
    os.kill(first, signal.SIGKILL)
    assert served.process.wait(60) == 1
    deadline = time.monotonic() + 30
    while _alive(second) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(second)


def _next(
    live: Any, kinds: tuple[str, ...], sub_id: str = "accounts", timeout: float = 30
) -> dict[str, Any]:
    for _ in range(40):
        frame = json.loads(live.recv(timeout=timeout))
        if frame.get("id") == sub_id and frame["type"] in kinds:
            return dict(frame)
    pytest.fail(f"no {kinds} frame for {sub_id}")


@pytest.fixture
def env(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    get_settings.cache_clear()
    yield monkeypatch
    monkeypatch.undo()
    get_settings.cache_clear()


def test_more_than_one_process_needs_the_worker(env: pytest.MonkeyPatch) -> None:
    """Every serve process would run every job: the jobs take no lock
    against each other. ``purser serve`` refuses before it migrates."""
    from purser import cli

    env.setenv("PURSER_SERVE_PROCESSES", "3")
    env.setenv("PURSER_DISABLE_SCHEDULER", "false")
    env.delenv("PURSER_INERT", raising=False)

    def migrate() -> None:
        raise AssertionError("migrated before refusing")

    env.setattr(cli, "_run_migrations_checked", migrate)
    env.setattr(cli, "configure_logging", lambda _level: None)
    get_settings.cache_clear()
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 1
    assert "PURSER_SERVE_PROCESSES is 3" in result.output
    assert "PURSER_DISABLE_SCHEDULER=1" in result.output


def test_serve_hands_the_bound_ports_to_the_children(env: pytest.MonkeyPatch) -> None:
    """With the scheduler in the worker, the parent binds both ports once
    and serves nothing itself: no server certificate, no app."""
    from purser import cli

    env.setenv("PURSER_SERVE_PROCESSES", "2")
    env.setenv("PURSER_DISABLE_SCHEDULER", "true")
    env.setattr(cli, "_run_migrations_checked", lambda: None)
    env.setattr(cli, "configure_logging", lambda _level: None)
    env.setattr(cli, "log", structlog.get_logger(cli.__name__))
    sockets = (object(), object(), None)
    calls: list[tuple[Any, ...]] = []
    env.setattr(servers, "bind_ports", lambda host, port, https_port: sockets)
    env.setattr(servers, "supervise", lambda *args: calls.append(args) or [])

    def no(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the parent serves nothing itself")

    env.setattr(servers, "run", no)
    env.setattr("purser.tls.prepare", no)
    env.setattr(cli, "_check_connection_budget", lambda processes: None)
    get_settings.cache_clear()
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert calls == [(2, cli._serve_process, *sockets)]


@pytest.mark.parametrize(("allowed", "warned"), [(112, False), (111, True)])
def test_a_connection_budget_the_database_cannot_meet_is_said_loudly(
    env: pytest.MonkeyPatch, allowed: int, warned: bool
) -> None:
    """Two serve processes can hold 2 x 51 connections and the worker about
    10. The extra ones open only under load, so serve starts either way and
    says at start what will fail and how to fix it."""
    from purser import cli

    env.setattr(cli, "_connections_allowed", lambda: allowed)
    # A fresh logger: an earlier test may have bound the module's to a stream.
    env.setattr(cli, "log", structlog.get_logger(cli.__name__))
    with capture_logs() as logs:
        cli._check_connection_budget(2)
    errors = [entry for entry in logs if entry["log_level"] == "error"]
    if warned:
        (error,) = errors
        assert error["event"] == "database connections may run out"
        assert error["needed"] == 112 and error["allowed"] == 111
        assert "PURSER_SERVE_PROCESSES" in error["fix"]
    else:
        assert errors == []


def test_the_connections_allowed_are_read_from_the_database(env: pytest.MonkeyPatch) -> None:
    from purser import cli

    # The test database runs with Postgres's defaults: 100, 3 reserved.
    assert cli._connections_allowed() == 97


def test_an_https_port_in_use_fails_soft(monkeypatch: pytest.MonkeyPatch) -> None:
    """As with one process: HTTP is bound, HTTPS reports why it is not."""
    logged: list[str] = []
    monkeypatch.setattr(servers, "_https_failed", lambda port, reason: logged.append(reason))
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        busy = taken.getsockname()[1]
        http, https, reason = servers.bind_ports("127.0.0.1", _free_port(), busy)
        http.close()
    assert https is None
    assert reason is not None and logged == [reason]
