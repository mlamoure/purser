"""Migration 0129 (issue #909, decision 368): ``holdings_captures`` takes
the kind ``events`` (a committed batch of position events, for its
idempotent retry); a clean downgrade while none exists, and a refused one
once any would be lost. A scratch database in the session's Postgres
container. Synthetic data."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

DB = "purser_event_batches_migration"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
        conn.execute(sa.text(f"CREATE DATABASE {DB}"))
    admin.dispose()
    url = database_url.rsplit("/", 1)[0] + f"/{DB}"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    engine = sa.create_engine(url)
    command.upgrade(cfg, "0129")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _capture(conn: sa.Connection, kind: str) -> None:
    account = conn.execute(
        sa.text(
            "INSERT INTO accounts (name, type, path, investment_kind, investment_group, "
            "tax_treatment) VALUES ('Plan', 'brokerage', CAST('assets.plan' AS ltree), "
            "'brokerage', 'brokerage', 'taxable') RETURNING id"
        )
    ).scalar()
    raw = conn.execute(
        sa.text(
            "INSERT INTO raw_fetches (source, content_hash, payload_enc) "
            "VALUES ('capture', 'h', '\\x00') RETURNING id"
        )
    ).scalar()
    conn.execute(
        sa.text(
            "INSERT INTO holdings_captures (account_id, kind, as_of, captured_at, completeness, "
            "symbols, request_hash, content_hash, plan_hash, raw_fetch_id, result_enc, origin) "
            "VALUES (:a, :k, '2026-01-02', now(), 'partial', ARRAY['SYNT'], 'r', 'c', 'p', :r, "
            "'\\x00', 'agent')"
        ),
        {"a": account, "k": kind, "r": raw},
    )


def test_empty_round_trip(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.downgrade(cfg, "0128")
    refused = pytest.raises(sa.exc.IntegrityError, match="holdings_captures_kind_check")
    with refused, engine.begin() as conn:
        _capture(conn, "events")
    command.upgrade(cfg, "0129")
    with engine.begin() as conn:
        _capture(conn, "events")


def test_downgrade_refuses_to_destroy_batches(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    with engine.begin() as conn:
        _capture(conn, "events")
    with pytest.raises(Exception, match="would destroy"):
        command.downgrade(cfg, "0128")
    with engine.connect() as conn:
        kinds = conn.execute(sa.text("SELECT kind FROM holdings_captures")).scalars().all()
        assert kinds == ["events"]
