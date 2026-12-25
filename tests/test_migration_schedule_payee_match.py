"""Migration 0105 (issue #1186, decision 224): schedules gain the bank payee
rule, ``payee_match`` and ``payee_match_text_enc``.

Every existing schedule becomes ``automatic`` with no text; the CHECKs keep
the mode to its three values and the text NULL exactly when the mode is
``automatic``; the downgrade drops both columns and leaves the schedule.

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched. Synthetic data only.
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
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_payee_match WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_payee_match"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_payee_match"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _schedule(conn: sa.Connection) -> object:
    from purser import crypto

    account = conn.execute(
        sa.text(
            "INSERT INTO accounts (name, type, path) VALUES ('Checking', 'checking',"
            " CAST('assets.checking' AS ltree)) RETURNING id"
        )
    ).scalar_one()
    conn.execute(
        sa.text(
            "INSERT INTO accounts (name, type, is_virtual, path) VALUES ('Streaming',"
            " 'category_expense', true, CAST('expenses.streaming' AS ltree))"
        )
    )
    return conn.execute(
        sa.text(
            "INSERT INTO schedules (name_enc, account_id, category_path, rrule, dtstart,"
            " amount_type, amount, source) VALUES (:n, :a, CAST('expenses.streaming' AS ltree),"
            " 'FREQ=MONTHLY', DATE '2026-01-15', 'fixed', -15.99, 'manual') RETURNING id"
        ),
        {"n": crypto.encrypt("Example Streaming"), "a": account},
    ).scalar_one()


def _columns(engine: sa.Engine) -> set[str]:
    return {c["name"] for c in sa.inspect(engine).get_columns("schedules")}


def _refused(engine: sa.Engine, statement: str, **params: object) -> bool:
    try:
        with engine.begin() as conn:
            conn.execute(sa.text(statement), params)
    except IntegrityError:
        return True
    return False


def test_upgrade_adds_the_rule_and_downgrade_removes_it(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    from purser import crypto

    cfg, engine = scratch_db
    command.upgrade(cfg, "0104")
    assert not {"payee_match", "payee_match_text_enc"} & _columns(engine)
    with engine.begin() as conn:
        schedule = _schedule(conn)

    command.upgrade(cfg, "0105")
    with engine.connect() as conn:
        row = conn.execute(
            sa.text("SELECT payee_match, payee_match_text_enc FROM schedules WHERE id = :s"),
            {"s": schedule},
        ).one()
    assert (row.payee_match, row.payee_match_text_enc) == ("automatic", None)

    text_enc = crypto.encrypt("xstrm media")
    set_rule = "UPDATE schedules SET payee_match = :m, payee_match_text_enc = :t WHERE id = :s"
    # The mode is one of three, and the text is there exactly when it is not automatic.
    assert _refused(engine, set_rule, m="starts_with", t=text_enc, s=schedule)
    assert _refused(engine, set_rule, m="equals", t=None, s=schedule)
    assert _refused(engine, set_rule, m="contains", t=None, s=schedule)
    assert _refused(engine, set_rule, m="automatic", t=text_enc, s=schedule)
    for mode in ("equals", "contains"):
        assert not _refused(engine, set_rule, m=mode, t=text_enc, s=schedule)
    with engine.connect() as conn:
        stored = conn.execute(
            sa.text("SELECT payee_match_text_enc FROM schedules WHERE id = :s"), {"s": schedule}
        ).scalar_one()
    assert crypto.decrypt(bytes(stored)) == "xstrm media"

    command.downgrade(cfg, "0104")
    assert not {"payee_match", "payee_match_text_enc"} & _columns(engine)
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM schedules")).scalar_one() == 1

    command.upgrade(cfg, "0105")  # upgrade, downgrade, upgrade
    with engine.connect() as conn:
        again = conn.execute(
            sa.text("SELECT payee_match, payee_match_text_enc FROM schedules WHERE id = :s"),
            {"s": schedule},
        ).one()
    assert (again.payee_match, again.payee_match_text_enc) == ("automatic", None)


def test_the_model_reads_the_columns_the_migration_makes(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    from purser.models import Schedule

    cfg, engine = scratch_db
    command.upgrade(cfg, "head")
    wanted = {"payee_match", "payee_match_texts_enc"}
    assert wanted <= set(Schedule.__table__.c.keys())
    assert wanted <= _columns(engine)
