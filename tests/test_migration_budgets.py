"""The budgets migration (issue #706, decision 143): its constraints hold and
it downgrades and upgrades cleanly.

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched. The revision is found
by its docstring, so renumbering it at merge needs no change here.
"""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_budgets WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_budgets"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_budgets"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _revision(cfg: Config) -> tuple[str, str]:
    for script in ScriptDirectory.from_config(cfg).walk_revisions():
        if (script.doc or "").startswith("Tracking budgets"):
            assert isinstance(script.down_revision, str)
            return script.revision, script.down_revision
    raise AssertionError("no budgets migration")


def _refused(engine: sa.Engine, sql: str, params: dict[str, object]) -> bool:
    with engine.connect() as conn:
        try:
            conn.execute(sa.text(sql), params)
            conn.commit()
        except IntegrityError:
            conn.rollback()
            return True
    return False


def test_constraints_and_round_trip(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    revision, previous = _revision(cfg)
    command.upgrade(cfg, revision)
    with engine.begin() as conn:
        category = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, is_virtual, path)"
                " VALUES ('Dining', 'category_expense', true, 'expenses_test') RETURNING id"
            )
        ).scalar_one()
        first = conn.execute(
            sa.text(
                "INSERT INTO budgets (name, starts_on, is_active)"
                " VALUES ('Plan', DATE '2026-01-01', true) RETURNING id"
            )
        ).scalar_one()
    insert_budget = (
        "INSERT INTO budgets (name, starts_on, is_active, archived_at) VALUES (:n, :s, :a, :x)"
    )
    # One active budget; never active when archived; a month's first day; names.
    assert _refused(engine, insert_budget, {"n": "B", "s": "2026-01-01", "a": True, "x": None})
    assert (
        _refused(
            engine, insert_budget, {"n": "C", "s": "2026-01-01", "a": False, "x": "2026-01-01"}
        )
        is False
    )
    assert _refused(
        engine, insert_budget, {"n": "D", "s": "2026-01-01", "a": True, "x": "2026-01-01"}
    )
    assert _refused(engine, insert_budget, {"n": "E", "s": "2026-01-15", "a": False, "x": None})
    assert _refused(engine, insert_budget, {"n": "plan", "s": "2026-01-01", "a": False, "x": None})

    insert_line = (
        "INSERT INTO budget_lines (budget_id, account_id, effective_from, period, amount,"
        " month_amounts) VALUES (:b, :c, :d, :p, :x, CAST(:m AS NUMERIC(20,4)[]))"
    )
    base = {"b": first, "c": category, "m": None}
    assert not _refused(engine, insert_line, {**base, "d": "2026-01-01", "p": "monthly", "x": "10"})
    assert _refused(engine, insert_line, {**base, "d": "2026-01-01", "p": "monthly", "x": "11"})
    assert _refused(engine, insert_line, {**base, "d": "2026-03-01", "p": "yearly", "x": "1"})
    assert _refused(engine, insert_line, {**base, "d": "2026-03-02", "p": "monthly", "x": "1"})
    assert _refused(engine, insert_line, {**base, "d": "2026-04-01", "p": "monthly", "x": "-1"})
    twelve = "{" + ",".join(["1"] * 11 + ["NULL"]) + "}"
    assert not _refused(
        engine, insert_line, {**base, "d": "2026-05-01", "p": "monthly", "x": "1", "m": twelve}
    )
    assert _refused(
        engine, insert_line, {**base, "d": "2026-06-01", "p": "monthly", "x": "1", "m": "{1,2}"}
    )
    assert _refused(
        engine, insert_line, {**base, "d": "2027-01-01", "p": "yearly", "x": "1", "m": twelve}
    )
    assert _refused(
        engine, insert_line, {**base, "d": "2026-07-01", "p": "monthly", "x": None, "m": twelve}
    )
    # A line goes with its budget; a copy keeps its own lines.
    with engine.begin() as conn:
        copy = conn.execute(
            sa.text(
                "INSERT INTO budgets (name, starts_on, copied_from_id)"
                " VALUES ('Copy', DATE '2026-01-01', :f) RETURNING id"
            ),
            {"f": first},
        ).scalar_one()
        conn.execute(sa.text("UPDATE budgets SET is_active = false WHERE id = :f"), {"f": first})
        conn.execute(sa.text("DELETE FROM budgets WHERE id = :f"), {"f": first})
        assert conn.execute(sa.text("SELECT count(*) FROM budget_lines")).scalar_one() == 0
        assert (
            conn.execute(
                sa.text("SELECT copied_from_id FROM budgets WHERE id = :c"), {"c": copy}
            ).scalar_one()
            is None
        )

    command.downgrade(cfg, previous)
    with engine.connect() as conn:
        tables = set(
            conn.execute(
                sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).scalars()
        )
    assert not {"budgets", "budget_lines"} & tables
    command.upgrade(cfg, revision)
