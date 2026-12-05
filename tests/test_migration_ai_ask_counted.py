"""Migration 0090 (issue #876): asks by an API token count toward the AI
daily limit and a dry run is recorded. The upgrade marks every existing
``auto`` ask counted, so the day it runs keeps its count, and leaves earlier
``request`` asks uncounted; the downgrade drops the dry runs, which the older
code would read as answers.

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY, today

REVISION = "0090"
PREVIOUS = "0089"
SCRATCH = "purser_ai_ask_counted"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)"))
        conn.execute(sa.text(f"CREATE DATABASE {SCRATCH}"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/" + SCRATCH
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _ask(conn: sa.Connection, tx_id: object, trigger: str, **extra: bool) -> None:
    columns = "".join(f", {name}" for name in extra)
    values = "".join(f", :{name}" for name in extra)
    conn.execute(
        sa.text(
            "INSERT INTO ai_category_asks (transaction_id, ledger_day, provider, model,"
            f" trigger, outcome{columns}) VALUES (:tx, :day, 'openai', 'model-a', :trigger,"
            f" 'no_answer'{values})"
        ),
        {"tx": tx_id, "day": today(), "trigger": trigger, **extra},
    )


def test_auto_asks_stay_counted_and_dry_runs_go_on_downgrade(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, PREVIOUS)
    with engine.begin() as conn:
        tx_id = conn.execute(
            sa.text(
                "INSERT INTO transactions (date, status, origin)"
                " VALUES (:day, 'posted', 'system') RETURNING id"
            ),
            {"day": today()},
        ).scalar_one()
        _ask(conn, tx_id, "auto")
        _ask(conn, tx_id, "request")

    command.upgrade(cfg, REVISION)
    with engine.begin() as conn:
        rows = conn.execute(
            sa.text("SELECT trigger, counted, dry_run FROM ai_category_asks ORDER BY trigger")
        ).all()
        assert [tuple(row) for row in rows] == [("auto", True, False), ("request", False, False)]
        # An auto ask is always counted and never a dry run.
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            _ask(conn, tx_id, "auto", counted=False)
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            _ask(conn, tx_id, "auto", counted=True, dry_run=True)
        _ask(conn, tx_id, "request", counted=True, dry_run=True)

    command.downgrade(cfg, PREVIOUS)
    with engine.connect() as conn:
        triggers = conn.execute(
            sa.text("SELECT trigger FROM ai_category_asks ORDER BY trigger")
        ).scalars()
        assert list(triggers) == ["auto", "request"]
