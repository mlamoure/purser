import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from typer.testing import CliRunner

import purser
from purser.api.app import create_app
from purser.db import get_engine

COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _head() -> str:
    with get_engine().connect() as conn:
        return str(conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one())


def test_healthz_ok(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PURSER_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("PURSER_BUILD_TIME", raising=False)
    client = TestClient(create_app())
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "database": "ok",
        "version": purser.__version__,
        "commit": "unknown",
        "built_at": "unknown",
        "schema_revision": _head(),
        "inert": False,
    }


def test_healthz_names_the_build(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """#951: a stamped image says which commit it was built from, and when."""
    monkeypatch.setenv("PURSER_BUILD_COMMIT", COMMIT)
    monkeypatch.setenv("PURSER_BUILD_TIME", "2026-11-30T12:00:00Z")
    body = TestClient(create_app()).get("/healthz").json()
    assert body["commit"] == COMMIT and body["built_at"] == "2026-11-30T12:00:00Z"


def test_a_malformed_stamp_reads_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    from purser import build

    monkeypatch.setenv("PURSER_BUILD_COMMIT", "not a commit; <b>")
    monkeypatch.setenv("PURSER_BUILD_TIME", "yesterday")
    assert build.info() == {
        "version": purser.__version__,
        "commit": "unknown",
        "built_at": "unknown",
    }


def test_cli_version_names_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    from purser.cli import app

    monkeypatch.setenv("PURSER_BUILD_COMMIT", COMMIT)
    monkeypatch.setenv("PURSER_BUILD_TIME", "2026-11-30T12:00:00Z")
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"purser {purser.__version__} (commit {COMMIT}, built 2026-11-30T12:00:00Z)"
    )
