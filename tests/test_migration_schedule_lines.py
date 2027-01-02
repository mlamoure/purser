"""Migration 0092 (issue #1079, decision 189): ``schedule_lines`` and the
schedule's difference rule. Existing schedules read ``on_difference = line``
and carry no lines; the downgrade refuses while a schedule carries lines and
drops the table and columns otherwise.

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
from purser import crypto
from tests.conftest import TEST_ENCRYPTION_KEY

SCRATCH = "purser_schedule_lines"


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f"DROP DATABASE IF EXISTS {SCRATCH} WITH (FORCE)"))
        conn.execute(sa.text(f"CREATE DATABASE {SCRATCH}"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + f"/{SCRATCH}"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _schedule(conn: sa.Connection) -> object:
    account = conn.execute(
        sa.text(
            "INSERT INTO accounts (name, type, path, is_virtual)"
            " VALUES ('Checking', 'checking', CAST('assets.checking' AS ltree), false) RETURNING id"
        )
    ).scalar_one()
    return conn.execute(
        sa.text(
            "INSERT INTO schedules (name_enc, account_id, rrule, dtstart, amount_type, amount,"
            " source) VALUES (:name, :a, 'FREQ=MONTHLY', current_date, 'fixed', 100, 'manual')"
            " RETURNING id"
        ),
        {"a": account, "name": crypto.encrypt("Example schedule")},
    ).scalar_one()


def test_upgrade_and_downgrade(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0091")
    with engine.begin() as conn:
        schedule_id = _schedule(conn)
    command.upgrade(cfg, "0092")
    with engine.begin() as conn:
        rule = conn.execute(
            sa.text("SELECT on_difference, difference_account_id FROM schedules WHERE id = :s"),
            {"s": schedule_id},
        ).one()
        assert tuple(rule) == ("line", None)
        conn.execute(
            sa.text(
                "INSERT INTO schedule_lines (schedule_id, position, amount) VALUES"
                " (:s, 0, 60), (:s, 1, 40)"
            ),
            {"s": schedule_id},
        )
    with pytest.raises(RuntimeError, match="carry split lines"):
        command.downgrade(cfg, "0091")
    with engine.begin() as conn:
        conn.execute(sa.text("DELETE FROM schedule_lines"))
    command.downgrade(cfg, "0091")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT to_regclass('schedule_lines')")).scalar_one() is None
        columns = set(
            conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'schedules'"
                )
            ).scalars()
        )
    assert not {"on_difference", "difference_account_id"} & columns


def test_forward_upgrade_captures_existing_pending_lines(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0115")
    with engine.begin() as conn:
        schedule_id = _schedule(conn)
        conn.execute(
            sa.text(
                "INSERT INTO schedule_lines (schedule_id, position, amount) VALUES"
                " (:s, 0, 60), (:s, 1, 40)"
            ),
            {"s": schedule_id},
        )
        entry = conn.execute(
            sa.text(
                "INSERT INTO transactions (date, schedule_id, status, origin)"
                " VALUES (current_date, :s, 'pending', 'system') RETURNING id"
            ),
            {"s": schedule_id},
        ).scalar_one()
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        snapshot = conn.execute(
            sa.text("SELECT entry_terms_enc FROM transactions WHERE id = :id"), {"id": entry}
        ).scalar_one()
        assert [line["amount"] for line in crypto.decrypt_json(snapshot)["lines"]] == [
            "60.0000",
            "40.0000",
        ]
        assert conn.execute(
            sa.text(
                "SELECT from_loan_terms FROM schedule_lines "
                "WHERE schedule_id = :s ORDER BY position"
            ),
            {"s": schedule_id},
        ).scalars().all() == [False, False]


def test_a_difference_may_stay_uncategorized_from_0162(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    """Decision 492: no row changes, and the downgrade refuses while a
    schedule uses the rule the older code does not know."""
    cfg, engine = scratch_db
    command.upgrade(cfg, "0161")
    with engine.begin() as conn:
        schedule_id = _schedule(conn)
    command.upgrade(cfg, "0162")
    rule = sa.text("SELECT on_difference FROM schedules WHERE id = :s")
    with engine.begin() as conn:
        assert conn.execute(rule, {"s": schedule_id}).scalar_one() == "line"
        conn.execute(sa.text("UPDATE schedules SET on_difference = 'uncategorized'"))
    with pytest.raises(RuntimeError, match="leave a difference uncategorized"):
        command.downgrade(cfg, "0161")
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE schedules SET on_difference = 'ask'"))
    command.downgrade(cfg, "0161")
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(sa.text("UPDATE schedules SET on_difference = 'uncategorized'"))
