"""The budget read view migration (issue #706, decision 145): it creates
readmodel.v1_budget_month readable by purser_read, downgrades and upgrades
cleanly. Runs against a scratch database in the session's Postgres container
so the suite-wide migrated-to-head database is never touched. The revision is
found by its docstring, so renumbering it at merge needs no change here.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

VIEW = "readmodel.v1_budget_month"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_budget_view WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_budget_view"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_budget_view"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _revision(cfg: Config) -> tuple[str, str]:
    for script in ScriptDirectory.from_config(cfg).walk_revisions():
        if (script.doc or "").startswith("The budget read view"):
            assert isinstance(script.down_revision, str)
            return script.revision, script.down_revision
    raise AssertionError("no budget read view migration")


def _view_exists(engine: sa.Engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(sa.text("SELECT to_regclass(:v) IS NOT NULL"), {"v": VIEW}).scalar()
        )


def test_up_down_up(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    revision, previous = _revision(cfg)
    command.upgrade(cfg, revision)
    assert _view_exists(engine)
    with engine.begin() as conn:
        category = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES ('Dining', 'category_expense', true, 'expenses_view') RETURNING id"
            )
        ).scalar_one()
        budget = conn.execute(
            sa.text(
                "INSERT INTO budgets (name, starts_on) VALUES ('Plan', DATE '2024-01-01')"
                " RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO budget_lines (budget_id, account_id, effective_from, period, amount)"
                " VALUES (:b, :c, DATE '2024-01-01', 'yearly', 3660)"
            ),
            {"b": budget, "c": category},
        )
        assert conn.execute(
            sa.text("SELECT has_table_privilege('purser_read', :v, 'SELECT')"), {"v": VIEW}
        ).scalar_one()
        feb = conn.execute(
            sa.text(f"SELECT amount FROM {VIEW} WHERE month = '2024-02'")
        ).scalar_one()
        assert str(feb) == "290.0000"

    command.downgrade(cfg, previous)
    assert not _view_exists(engine)
    command.upgrade(cfg, revision)
    assert _view_exists(engine)
