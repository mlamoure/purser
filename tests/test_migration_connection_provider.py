"""Migration 0081 (issue #688, slice 1a): ``connections.provider`` admits only
a provider Purser has, every existing connection is SimpleFIN, and the
downgrade removes the guard. Runs against a scratch database in the
session's Postgres container."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

DB = "purser_connection_provider"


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
    command.upgrade(cfg, "0080")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _insert(engine: sa.Engine, provider: str | None) -> None:
    with engine.begin() as conn:
        if provider is None:
            conn.execute(sa.text("INSERT INTO connections DEFAULT VALUES"))
        else:
            conn.execute(sa.text("INSERT INTO connections (provider) VALUES (:p)"), {"p": provider})


def _providers(engine: sa.Engine) -> list[str]:
    with engine.connect() as conn:
        return list(conn.execute(sa.text("SELECT provider FROM connections")).scalars())


def test_existing_connections_stay_simplefin_and_others_are_refused(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    _insert(engine, None)
    _insert(engine, "simplefin")
    command.upgrade(cfg, "0081")
    assert _providers(engine) == ["simplefin", "simplefin"]
    _insert(engine, None)  # the default is still SimpleFIN
    with pytest.raises(sa.exc.IntegrityError, match="connections_provider_check"):
        _insert(engine, "plaid")  # admitted by the slice that adds it, not before

    command.downgrade(cfg, "0080")
    command.upgrade(cfg, "0081")  # upgrade, downgrade, upgrade
    command.downgrade(cfg, "0080")
    _insert(engine, "plaid")  # the guard is gone again
    assert sorted(_providers(engine)) == ["plaid", "simplefin", "simplefin", "simplefin"]


def test_upgrade_refuses_a_connection_with_an_unknown_provider(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    _insert(engine, "direct")
    with pytest.raises(sa.exc.ProgrammingError, match="other than simplefin"):
        command.upgrade(cfg, "0081")
    assert _providers(engine) == ["direct"]  # nothing was relabelled
