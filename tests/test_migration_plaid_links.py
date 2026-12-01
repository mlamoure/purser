"""Migration 0084 (issue #688, slice 1b): the credential column's new name,
Plaid as a provider and a raw-fetch source that names its connection (and a
manual upload still never does), the two Plaid tables and their CHECKs, and
a downgrade that refuses while Plaid data exists. Runs against a scratch
database in the session's Postgres container."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

DB = "purser_plaid_links"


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
    command.upgrade(cfg, "0083")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _run(engine: sa.Engine, sql: str, **params: object) -> object:
    with engine.begin() as conn:
        result = conn.execute(sa.text(sql), params)
        return result.scalar() if result.returns_rows else None


def _connection(
    engine: sa.Engine, provider: str = "simplefin", column: str = "credential_enc"
) -> object:
    return _run(
        engine,
        f"INSERT INTO connections (provider, {column}) VALUES (:p, :c) RETURNING id",
        p=provider,
        c=b"ciphertext",
    )


def _fetch(engine: sa.Engine, source: str, connection_id: object) -> None:
    _run(
        engine,
        "INSERT INTO raw_fetches (connection_id, source, content_hash, payload_enc)"
        " VALUES (:c, :s, md5(random()::text), :p)",
        c=connection_id,
        s=source,
        p=b"x",
    )


def test_credential_renamed_and_plaid_admitted(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    simplefin = _connection(engine, column="access_url_enc")
    command.upgrade(cfg, "0084")
    assert (
        _run(engine, "SELECT credential_enc FROM connections WHERE id = :i", i=simplefin)
        == b"ciphertext"
    )
    plaid = _connection(engine, "plaid")
    _fetch(engine, "plaid", plaid)
    _fetch(engine, "simplefin", simplefin)
    _fetch(engine, "quicken", None)
    with pytest.raises(sa.exc.IntegrityError, match="raw_fetches_source_connection"):
        _fetch(engine, "plaid", None)  # a feed fetch names its connection
    with pytest.raises(sa.exc.IntegrityError, match="raw_fetches_source_connection"):
        _fetch(engine, "qif", plaid)  # a manual upload never does
    with pytest.raises(sa.exc.IntegrityError, match="connections_provider_check"):
        _connection(engine, "direct")


def test_link_session_bearer_values_only_while_waiting(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0084")
    insert = (
        "INSERT INTO plaid_link_sessions (purpose, environment, state, link_token_enc,"
        " hosted_url_enc, expires_at, connection_id) VALUES (:p, 'sandbox', :s, :t, :u, now(), :c)"
    )
    _run(engine, insert, p="new", s="waiting", t=b"t", u=b"u", c=None)
    _run(engine, insert, p="new", s="exited", t=None, u=None, c=None)
    with pytest.raises(sa.exc.IntegrityError, match="bearer_only_while_waiting"):
        _run(engine, insert, p="new", s="linked", t=b"t", u=None, c=None)
    with pytest.raises(sa.exc.IntegrityError, match="bearer_only_while_waiting"):
        _run(engine, insert, p="new", s="expired", t=None, u=b"u", c=None)
    with pytest.raises(sa.exc.IntegrityError, match="bearer_only_while_waiting"):
        _run(engine, insert, p="new", s="waiting", t=None, u=None, c=None)
    with pytest.raises(sa.exc.IntegrityError, match="repair_names_connection"):
        _run(engine, insert, p="repair", s="waiting", t=b"t", u=b"u", c=None)
    with pytest.raises(sa.exc.IntegrityError, match="environment_check"):
        _run(
            engine,
            "INSERT INTO plaid_link_sessions (purpose, environment, link_token_enc, expires_at)"
            " VALUES ('new', 'development', 'x', now())",
        )


def test_up_down_up_and_the_downgrade_guard(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    _connection(engine, column="access_url_enc")
    command.upgrade(cfg, "0084")
    command.downgrade(cfg, "0083")
    assert _run(engine, "SELECT count(*) FROM connections WHERE access_url_enc IS NOT NULL") == 1
    command.upgrade(cfg, "0084")
    plaid = _connection(engine, "plaid")
    _run(
        engine,
        "INSERT INTO plaid_items (connection_id, item_id, environment, products)"
        " VALUES (:c, 'item-1', 'sandbox', ARRAY['investments'])",
        c=plaid,
    )
    with pytest.raises(sa.exc.DBAPIError, match="Plaid links or fetches exist"):
        command.downgrade(cfg, "0083")
