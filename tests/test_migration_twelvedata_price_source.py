"""Migration 0152: ``twelvedata`` is a price source.

Both source checks refuse it before the upgrade and accept it after; the
downgrade deletes what that source wrote and keeps every other row.

Runs against a scratch database in the session's Postgres container.
Synthetic data only.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_twelvedata WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_twelvedata"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_twelvedata"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _price(engine: sa.Engine, symbol: str, source: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO security_prices (symbol, price_date, close, source)"
                " VALUES (:s, DATE '2026-01-05', 12.5, :src)"
            ),
            {"s": symbol, "src": source},
        )


def _answered(engine: sa.Engine, symbol: str, source: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO price_answered (symbol, source, answered) VALUES (:s, :src,"
                " datemultirange(daterange(DATE '2026-01-01', DATE '2026-01-31', '[]')))"
            ),
            {"s": symbol, "src": source},
        )


def _count(engine: sa.Engine, table: str, source: str) -> int:
    with engine.connect() as conn:
        return conn.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE source = :src"), {"src": source}
        ).scalar_one()


def test_upgrade_accepts_the_source_and_downgrade_removes_only_its_rows(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0151")
    with pytest.raises(IntegrityError):
        _price(engine, "ACME", "twelvedata")
    with pytest.raises(IntegrityError):
        _answered(engine, "ACME", "twelvedata")

    command.upgrade(cfg, "0152")
    for source in ("twelvedata", "tiingo", "coinbase"):
        _price(engine, "ACME", source)
        _answered(engine, "ACME", source)
    _price(engine, "ACME", "manual")

    command.downgrade(cfg, "0151")
    assert _count(engine, "security_prices", "twelvedata") == 0
    assert _count(engine, "price_answered", "twelvedata") == 0
    assert _count(engine, "security_prices", "tiingo") == 1
    assert _count(engine, "security_prices", "coinbase") == 1
    assert _count(engine, "security_prices", "manual") == 1
    assert _count(engine, "price_answered", "coinbase") == 1
    with pytest.raises(IntegrityError):
        _price(engine, "OTHR", "twelvedata")

    command.upgrade(cfg, "0152")  # and up again
    _price(engine, "OTHR", "twelvedata")
