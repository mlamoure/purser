"""Migration 0085 (issue #627, decision 180): ``suggestions.kind`` gains
``split_backing`` and ``suggestions.source`` gains ``automatic``, and every
kind and source valid before it stays valid after it and after its
downgrade (the CHECKs are rewritten whole, so a kind another migration added
must be carried along: #801's ``sign_change`` once was not).

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched.
"""

import os
import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

REVISION, PREVIOUS = "0085", "0084"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_split_backing WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_split_backing"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_split_backing"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _allowed(conn: sa.Connection, constraint: str) -> set[str]:
    """The values a ``col IN (...)`` CHECK on ``suggestions`` allows."""
    definition = conn.execute(
        sa.text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = :c AND conrelid = 'suggestions'::regclass"
        ),
        {"c": constraint},
    ).scalar_one()
    return set(re.findall(r"'([a-z_]+)'::text", definition))


def _card(conn: sa.Connection, kind: str, source: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO suggestions (kind, fingerprint, source, draft_enc) "
            "VALUES (:k, :f, :s, '\\x00')"
        ),
        {"k": kind, "f": f"{kind}:{uuid.uuid4()}", "s": source},
    )


def test_every_kind_and_source_survives_the_upgrade_and_the_downgrade(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, PREVIOUS)
    with engine.begin() as conn:
        kinds = _allowed(conn, "suggestions_kind_check")
        sources = _allowed(conn, "suggestions_source_check")
        assert "sign_change" in kinds  # #801's kind, rewritten by this migration
        # A card of every kind and source before the migration.
        for kind in sorted(kinds):
            _card(conn, kind, "detected")
        for source in sorted(sources):
            _card(conn, "schedule", source)
    command.upgrade(cfg, REVISION)
    with engine.begin() as conn:
        assert _allowed(conn, "suggestions_kind_check") == kinds | {"split_backing"}
        assert _allowed(conn, "suggestions_source_check") == sources | {"automatic"}
        _card(conn, "split_backing", "automatic")
    # The downgrade refuses while a split_backing card holds detach memory,
    # and says what is lost and what to run (#627 release review).
    with pytest.raises(RuntimeError, match="split_backing suggestions exist") as refused:
        command.downgrade(cfg, PREVIOUS)
    words = str(refused.value)
    assert "stay attached" in words and "restores an attached pending row as posted" in words
    assert "DELETE FROM suggestions WHERE kind = 'split_backing'" in words
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM suggestions WHERE kind = 'split_backing'"))
    command.downgrade(cfg, PREVIOUS)
    with engine.begin() as conn:
        assert _allowed(conn, "suggestions_kind_check") == kinds
        assert _allowed(conn, "suggestions_source_check") == sources
        assert (
            conn.execute(
                sa.text("SELECT COUNT(*) FROM suggestions WHERE kind = 'sign_change'")
            ).scalar_one()
            == 1
        )
    command.upgrade(cfg, "head")
    with engine.begin() as conn:
        _card(conn, "split_backing", "automatic")
        _card(conn, "sign_change", "detected")
