"""Migration 0079 (issue #639, decision 167): a buy's link to a captured lot,
and a lot's plan set once. Upgrade, the trigger's allowed and refused
transitions, a clean downgrade while no buy links a lot (the older trigger is
back), and a refused downgrade once a link would be lost. Runs against a
scratch database in the session's Postgres container so the suite-wide
migrated-to-head database is never touched. Synthetic data."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

DB = "purser_buy_links_lot_migration"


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
    command.upgrade(cfg, "0079")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _position_with_lot(conn: sa.Connection) -> tuple[object, object, object]:
    """A position, a buy and the plan-less lot it opened: (position, buy, lot)."""
    account = conn.execute(
        sa.text(
            "INSERT INTO accounts (name, type, path) VALUES ('Plan', 'brokerage', "
            "CAST('assets.plan' AS ltree)) RETURNING id"
        )
    ).scalar()
    position = conn.execute(
        sa.text(
            "INSERT INTO positions (account_id, symbol, opened_on) "
            "VALUES (:a, 'SYNT', '2026-01-05') RETURNING id"
        ),
        {"a": account},
    ).scalar()
    buy = conn.execute(
        sa.text(
            "INSERT INTO position_events (position_id, occurred_on, kind, quantity, origin) "
            "VALUES (:p, '2026-01-05', 'buy', 4, 'agent') RETURNING id"
        ),
        {"p": position},
    ).scalar()
    lot = conn.execute(
        sa.text(
            "INSERT INTO lots (position_id, acquired_on, effective_on, quantity, acquisition, "
            "ordinal, opened_by_event_id, origin) VALUES (:p, '2026-01-05', '2026-01-05', 4, "
            "'buy', 1, :e, 'agent') RETURNING id"
        ),
        {"p": position, "e": buy},
    ).scalar()
    return position, buy, lot


def _set_plan(conn: sa.Connection, lot: object, bidx: str) -> None:
    conn.execute(
        sa.text("UPDATE lots SET plan_enc = '\\x01', plan_bidx = :b WHERE id = :l"),
        {"b": bidx, "l": lot},
    )


def test_plan_is_set_once_from_null(scratch_db: tuple[Config, sa.Engine]) -> None:
    _cfg, engine = scratch_db
    with engine.begin() as conn:
        _position, _buy, lot = _position_with_lot(conn)
        _set_plan(conn, lot, "plan-a")  # allowed: from NULL
    with pytest.raises(sa.exc.DBAPIError, match="plan is set once"), engine.begin() as conn:
        _set_plan(conn, lot, "plan-b")
    with pytest.raises(sa.exc.DBAPIError, match="plan is set once"), engine.begin() as conn:
        conn.execute(
            sa.text("UPDATE lots SET plan_enc = NULL, plan_bidx = NULL WHERE id = :l"),
            {"l": lot},
        )
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT plan_bidx FROM lots")).scalar() == "plan-a"


def test_a_voided_lot_takes_no_plan(scratch_db: tuple[Config, sa.Engine]) -> None:
    _cfg, engine = scratch_db
    with engine.begin() as conn:
        _position, _buy, lot = _position_with_lot(conn)
        conn.execute(sa.text("UPDATE lots SET voided_at = now() WHERE id = :l"), {"l": lot})
    with pytest.raises(sa.exc.DBAPIError, match="voided lot is read-only"), engine.begin() as conn:
        _set_plan(conn, lot, "plan-a")


def test_the_rest_of_a_lots_identity_stays_immutable(scratch_db: tuple[Config, sa.Engine]) -> None:
    _cfg, engine = scratch_db
    with engine.begin() as conn:
        _position, _buy, lot = _position_with_lot(conn)
    with (
        pytest.raises(sa.exc.DBAPIError, match="identity and quantity are immutable"),
        engine.begin() as conn,
    ):
        conn.execute(sa.text("UPDATE lots SET ordinal = 2 WHERE id = :l"), {"l": lot})


def test_only_a_standing_buy_links_a_lot(scratch_db: tuple[Config, sa.Engine]) -> None:
    _cfg, engine = scratch_db
    with engine.begin() as conn:
        position, buy, lot = _position_with_lot(conn)
        conn.execute(
            sa.text(
                "INSERT INTO position_events (position_id, occurred_on, kind, quantity, origin, "
                "links_lot_id) VALUES (:p, '2026-01-06', 'buy', 4, 'agent', :l)"
            ),
            {"p": position, "l": lot},
        )
    for kind, reverses in (("set_quantity", None), ("buy", buy)):
        with (
            pytest.raises(sa.exc.DBAPIError, match="position_events_link_is_buy"),
            engine.begin() as conn,
        ):
            conn.execute(
                sa.text(
                    "INSERT INTO position_events (position_id, occurred_on, kind, quantity, "
                    "origin, links_lot_id, reverses_id) VALUES (:p, '2026-01-06', :k, 4, "
                    "'agent', :l, :r)"
                ),
                {"p": position, "l": lot, "k": kind, "r": reverses},
            )


def test_clean_round_trip_restores_the_older_trigger(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.downgrade(cfg, "0078")
    with engine.connect() as conn:
        columns = conn.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'position_events' AND column_name = 'links_lot_id'"
            )
        ).all()
        assert columns == []
    with engine.begin() as conn:
        _position, _buy, lot = _position_with_lot(conn)
    with (
        pytest.raises(sa.exc.DBAPIError, match="identity and quantity are immutable"),
        engine.begin() as conn,
    ):
        _set_plan(conn, lot, "plan-a")
    command.upgrade(cfg, "0079")
    with engine.begin() as conn:
        _set_plan(conn, lot, "plan-a")


def test_downgrade_refuses_to_lose_a_link(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    with engine.begin() as conn:
        position, _buy, lot = _position_with_lot(conn)
        conn.execute(
            sa.text(
                "INSERT INTO position_events (position_id, occurred_on, kind, quantity, origin, "
                "links_lot_id) VALUES (:p, '2026-01-06', 'buy', 4, 'agent', :l)"
            ),
            {"p": position, "l": lot},
        )
    with pytest.raises(Exception, match="would lose those links"):
        command.downgrade(cfg, "0078")
    with engine.connect() as conn:
        linked = conn.execute(
            sa.text("SELECT count(*) FROM position_events WHERE links_lot_id IS NOT NULL")
        ).scalar()
        assert linked == 1
