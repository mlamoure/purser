"""Migration 0130 (#1324, decision 366): closed lots on ``lot_dispositions``
(a disposition a capture owns, with its own acquisition date, occurrence,
wash-sale adjustment and void), 0046's unallocated CHECK bound to event rows,
the trigger under its name, and ``raw_fetches`` source ``lot_csv``; a clean
downgrade while none exists, a refused one once any would be lost. A scratch
database in the session's Postgres container. Synthetic data."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

DB = "purser_closed_lots_migration"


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
    command.upgrade(cfg, "0130")
    yield cfg, engine
    engine.dispose()
    purser.config.get_settings.cache_clear()


def _lot_row(conn: sa.Connection) -> tuple[object, object, object]:
    account = conn.execute(
        sa.text(
            "INSERT INTO accounts (name, type, path, investment_kind, investment_group, "
            "tax_treatment) VALUES ('Plan', 'brokerage', CAST('assets.plan' AS ltree), "
            "'brokerage', 'brokerage', 'taxable') RETURNING id"
        )
    ).scalar()
    position = conn.execute(
        sa.text(
            "INSERT INTO positions (account_id, symbol, opened_on) "
            "VALUES (:a, 'SYNT', '2025-01-01') RETURNING id"
        ),
        {"a": account},
    ).scalar()
    raw = conn.execute(
        sa.text(
            "INSERT INTO raw_fetches (source, content_hash, payload_enc) "
            "VALUES ('lot_csv', 'h', '\\x00') RETURNING id"
        )
    ).scalar()
    capture = conn.execute(
        sa.text(
            "INSERT INTO holdings_captures (account_id, kind, as_of, captured_at, completeness, "
            "symbols, request_hash, content_hash, plan_hash, raw_fetch_id, result_enc, origin) "
            "VALUES (:a, 'lots', '2026-01-02', now(), 'partial', ARRAY[]::text[], 'r', 'c', 'p', "
            ":r, '\\x00', 'agent') RETURNING id"
        ),
        {"a": account, "r": raw},
    ).scalar()
    return account, position, capture


_CLOSED = (
    "INSERT INTO lot_dispositions (capture_id, position_id, lot_id, acquired_on, disposed_on, "
    "quantity, cost_basis, proceeds, realized_gain, term, method, occurrence, "
    "wash_sale_adjustment) VALUES (:c, :p, NULL, '2024-01-02', '2025-06-01', 5, 50, 80, 30, "
    "'long', 'specific', 1, 2.5) RETURNING id"
)


def test_a_closed_lot_of_its_own_carries_cost_and_term(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    _cfg, engine = scratch_db
    with engine.begin() as conn:
        _account, position, capture = _lot_row(conn)
        row = conn.execute(sa.text(_CLOSED), {"c": capture, "p": position}).scalar()
    # An event's row with no lot still may not carry a cost (0046's rule).
    refused = pytest.raises(sa.exc.IntegrityError, match="unallocated_shape")
    with refused, engine.begin() as conn:
        event = conn.execute(
            sa.text(
                "INSERT INTO position_events (position_id, occurred_on, kind, quantity, origin) "
                "VALUES (:p, '2025-06-01', 'set_quantity', 5, 'agent') RETURNING id"
            ),
            {"p": position},
        ).scalar()
        conn.execute(
            sa.text(
                "INSERT INTO lot_dispositions (event_id, position_id, disposed_on, quantity, "
                "cost_basis, method) VALUES (:e, :p, '2025-06-01', 5, 50, 'fifo')"
            ),
            {"e": event, "p": position},
        )
    # Voided once; nothing else changes.
    with engine.begin() as conn:
        conn.execute(
            sa.text("UPDATE lot_dispositions SET voided_at = now() WHERE id = :d"), {"d": row}
        )
    for change in (
        "UPDATE lot_dispositions SET voided_at = now() WHERE id = :d",
        "UPDATE lot_dispositions SET proceeds = 1 WHERE id = :d",
        "DELETE FROM lot_dispositions WHERE id = :d",
    ):
        with pytest.raises(sa.exc.DBAPIError), engine.begin() as conn:
            conn.execute(sa.text(change), {"d": row})


def test_the_trigger_keeps_its_name(scratch_db: tuple[Config, sa.Engine]) -> None:
    _cfg, engine = scratch_db
    with engine.connect() as conn:
        names = (
            conn.execute(
                sa.text(
                    "SELECT tgname FROM pg_trigger WHERE tgrelid = 'lot_dispositions'::regclass"
                )
            )
            .scalars()
            .all()
        )
    assert "lot_dispositions_immutable" in names


def test_downgrade_refuses_while_closed_lots_exist(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    with engine.begin() as conn:
        _account, position, capture = _lot_row(conn)
        conn.execute(sa.text(_CLOSED), {"c": capture, "p": position})
    with pytest.raises(Exception, match="would destroy"):
        command.downgrade(cfg, "0129")


def test_empty_round_trip(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, _engine = scratch_db
    command.downgrade(cfg, "0129")
    command.upgrade(cfg, "0130")


def test_event_dispositions_survive_the_upgrade_and_a_clean_downgrade(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.downgrade(cfg, "0129")
    with engine.begin() as conn:
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path, investment_kind, investment_group, "
                "tax_treatment) VALUES ('Plan', 'brokerage', CAST('assets.plan' AS ltree), "
                "'brokerage', 'brokerage', 'taxable') RETURNING id"
            )
        ).scalar()
        position = conn.execute(
            sa.text(
                "INSERT INTO positions (account_id, symbol, opened_on) "
                "VALUES (:a, 'SYNT', '2025-01-01') RETURNING id"
            ),
            {"a": account},
        ).scalar()
        event = conn.execute(
            sa.text(
                "INSERT INTO position_events (position_id, occurred_on, kind, quantity, origin) "
                "VALUES (:p, '2025-06-01', 'transfer_out', 5, 'agent') RETURNING id"
            ),
            {"p": position},
        ).scalar()
        conn.execute(
            sa.text(
                "INSERT INTO lot_dispositions (event_id, position_id, disposed_on, quantity, "
                "method) VALUES (:e, :p, '2025-06-01', 5, 'fifo')"
            ),
            {"e": event, "p": position},
        )
    command.upgrade(cfg, "0130")
    command.downgrade(cfg, "0129")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM lot_dispositions")).scalar() == 1
