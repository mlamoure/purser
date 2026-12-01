"""Migration 0083 (#824 rounds 3 and 4): ``audit_log.seq`` and
``transactions.entered_on``. The upgrade is idempotent, because this branch
once shipped the sequence and the column under another revision number: a
database that already has them upgrades without failing. Runs against a
scratch database in the session's Postgres container."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

DB = "purser_audit_log_seq_entered_on"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
        conn.execute(sa.text(f"CREATE DATABASE {DB}"))
    admin.dispose()
    scratch_url = database_url.rsplit("/", 1)[0] + f"/{DB}"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = sa.create_engine(scratch_url)
    command.upgrade(cfg, "0082")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _columns(engine: sa.Engine, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(engine).get_columns(table)}


def _sequence_exists(engine: sa.Engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                sa.text("SELECT count(*) FROM pg_class WHERE relname = 'audit_log_seq'")
            ).scalar_one()
        )


def test_upgrade_adds_both_and_downgrade_removes_them(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0083")
    assert "seq" in _columns(engine, "audit_log")
    assert "entered_on" in _columns(engine, "transactions")
    assert _sequence_exists(engine)

    command.downgrade(cfg, "0082")
    assert "seq" not in _columns(engine, "audit_log")
    assert "entered_on" not in _columns(engine, "transactions")
    assert not _sequence_exists(engine)  # owned by the column, dropped with it

    command.upgrade(cfg, "0083")  # upgrade, downgrade, upgrade
    assert "entered_on" in _columns(engine, "transactions")


def test_upgrade_succeeds_where_the_columns_already_exist(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """The earlier revision of this branch created the sequence and the
    column; its database upgrades cleanly and new audit rows still number."""
    cfg, engine = scratch_db
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE SEQUENCE audit_log_seq AS BIGINT"))
        conn.execute(sa.text("ALTER TABLE audit_log ADD COLUMN seq BIGINT"))
        conn.execute(
            sa.text("ALTER TABLE audit_log ALTER COLUMN seq SET DEFAULT nextval('audit_log_seq')")
        )
        conn.execute(sa.text("ALTER SEQUENCE audit_log_seq OWNED BY audit_log.seq"))
    command.upgrade(cfg, "0083")
    assert "entered_on" in _columns(engine, "transactions")
    with engine.connect() as conn:
        default = conn.execute(
            sa.text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = 'audit_log' AND column_name = 'seq'"
            )
        ).scalar_one()
    assert default is not None and "audit_log_seq" in default
