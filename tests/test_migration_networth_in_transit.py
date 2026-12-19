"""Migration 0133 (#1389, decision 375): stored net worth re-derives from the
oldest hand-tracked row whose cash in transit had no value, and nothing is
marked without one. Runs against a scratch database in the session's
Postgres container. Synthetic symbols and amounts."""

import os
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY, today

DB = "purser_networth_in_transit"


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
    command.upgrade(cfg, "0132")
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE balance_watermark SET networth_dirty_from = NULL"))
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _row(engine: sa.Engine, on: date, *, market: str | None, transit: str | None) -> None:
    with engine.begin() as conn:
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path, investment_kind, investment_group,"
                " tax_treatment) VALUES ('Broker', 'brokerage',"
                " CAST(:p AS ltree), 'brokerage', 'brokerage', 'taxable') RETURNING id"
            ),
            {"p": f"assets.broker_{uuid.uuid4().hex[:8]}"},
        ).scalar_one()
        position = conn.execute(
            sa.text(
                "INSERT INTO positions (account_id, symbol, opened_on)"
                " VALUES (:a, 'QNOPRICE', :d) RETURNING id"
            ),
            {"a": account, "d": on},
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO holdings_snapshots (account_id, as_of, symbol, quantity,"
                " market_value, source, position_id, in_transit)"
                " VALUES (:a, :d, 'QNOPRICE', 25, :m, 'manual', :p, :t)"
            ),
            {"a": account, "d": on, "m": market, "p": position, "t": transit},
        )


def _dirty(engine: sa.Engine) -> date | None:
    with engine.connect() as conn:
        return conn.execute(sa.text("SELECT networth_dirty_from FROM balance_watermark")).scalar()


def test_marks_the_oldest_unvalued_row_with_cash_in_transit(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    _row(engine, today() - timedelta(days=40), market="2500.0000", transit="500.0000")  # valued
    _row(engine, today() - timedelta(days=20), market=None, transit="500.0000")
    _row(engine, today() - timedelta(days=10), market=None, transit="-300.0000")
    command.upgrade(cfg, "0133")
    assert _dirty(engine) == today() - timedelta(days=20)
    command.downgrade(cfg, "0132")
    assert _dirty(engine) == today() - timedelta(days=20)  # nothing to undo


def test_marks_nothing_without_such_a_row(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    _row(engine, today() - timedelta(days=20), market=None, transit=None)  # no price, no cash
    command.upgrade(cfg, "0133")
    assert _dirty(engine) is None


def test_keeps_an_older_mark(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    older = today() - timedelta(days=90)
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE balance_watermark SET networth_dirty_from = :d"), {"d": older})
    _row(engine, today() - timedelta(days=20), market=None, transit="500.0000")
    command.upgrade(cfg, "0133")
    assert _dirty(engine) == older
