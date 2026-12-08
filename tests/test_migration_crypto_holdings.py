"""Migration 0108 (issue #1211, decision 239): quantities and prices to ten
places, a crypto type on the symbol, Coinbase as a price source.

Existing values read back equal after the upgrade; the read view keeps its
columns with the wider quantity; the downgrade refuses while anything would
be lost and otherwise restores six places.

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched. Synthetic data only.
"""

import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError, IntegrityError

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY

COLUMNS = {
    "position_events": ("quantity", "price", "gross_quantity", "withheld_quantity"),
    "holdings_snapshots": ("quantity", "price"),
    "security_prices": ("close",),
    "lots": ("quantity", "basis_per_share"),
    "lot_dispositions": ("quantity",),
    "awards": ("granted_quantity", "cancelled_quantity", "reported_vested_quantity"),
    "award_vests": ("quantity", "vested_gross", "vested_withheld", "vested_net", "vested_fmv"),
    "share_movements": ("quantity", "price"),
}


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_crypto WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_crypto"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_crypto"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def _scales(engine: sa.Engine) -> set[tuple[str, str, int, int]]:
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT table_name, column_name, numeric_precision, numeric_scale"
                " FROM information_schema.columns"
                " WHERE table_schema = 'public' AND table_name = ANY(:tables)"
                " AND column_name = ANY(:columns)"
            ),
            {
                "tables": list(COLUMNS),
                "columns": sorted({c for cs in COLUMNS.values() for c in cs}),
            },
        ).all()
    return {(t, c, p, s) for t, c, p, s in rows if c in COLUMNS[t]}


def _seed(engine: sa.Engine) -> None:
    with engine.begin() as conn:
        account = conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path) VALUES ('Broker', 'brokerage',"
                " CAST('assets.broker' AS ltree)) RETURNING id"
            )
        ).scalar_one()
        conn.execute(
            sa.text(
                "INSERT INTO security_prices (symbol, price_date, close, source)"
                " VALUES ('ACME', DATE '2026-01-05', 12.345678, 'tiingo')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO holdings_snapshots (account_id, as_of, symbol, quantity,"
                " market_value) VALUES (:a, DATE '2026-01-05', 'ACME', 1.500000, 18.5200)"
            ),
            {"a": account},
        )
        conn.execute(
            sa.text("INSERT INTO security_settings (symbol, price_by_hand) VALUES ('ACME', true)")
        )


def test_upgrade_keeps_every_value_and_widens_every_column(
    scratch_db: tuple[Config, sa.Engine],
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0107")
    assert {(p, s) for _t, _c, p, s in _scales(engine)} == {(20, 6)}
    _seed(engine)
    command.upgrade(cfg, "0108")
    scales = _scales(engine)
    assert len(scales) == sum(len(c) for c in COLUMNS.values())
    assert {(p, s) for _t, _c, p, s in scales} == {(24, 10)}
    with engine.connect() as conn:
        close = conn.execute(sa.text("SELECT close FROM security_prices")).scalar_one()
        assert close == Decimal("12.345678") and str(close) == "12.3456780000"
        kind = conn.execute(sa.text("SELECT kind FROM security_settings")).scalar_one()
        assert kind == "security"
        view_type = conn.execute(
            sa.text(
                "SELECT numeric_precision, numeric_scale FROM information_schema.columns"
                " WHERE table_schema = 'readmodel' AND table_name = 'v1_holdings_latest'"
                " AND column_name = 'quantity'"
            )
        ).one()
        assert tuple(view_type) == (24, 10)
        latest = conn.execute(
            sa.text("SELECT symbol, quantity FROM readmodel.v1_holdings_latest")
        ).one()
        assert latest == ("ACME", Decimal("1.5"))


def test_kind_and_source_checks(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0108")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO security_prices (symbol, price_date, close, source)"
                " VALUES ('BTC-USD', DATE '2026-01-05', 45000.1234567891, 'coinbase')"
            )
        )
        conn.execute(
            sa.text("INSERT INTO security_settings (symbol, kind) VALUES ('BTC-USD', 'crypto')")
        )
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO security_settings (symbol, kind) VALUES ('X', 'stock')"))


@pytest.mark.parametrize(
    "blocker",
    [
        "INSERT INTO security_settings (symbol, kind) VALUES ('BTC-USD', 'crypto')",
        "INSERT INTO security_prices (symbol, price_date, close, source)"
        " VALUES ('ETH-USD', DATE '2026-01-05', 3000, 'coinbase')",
        "INSERT INTO security_prices (symbol, price_date, close, source)"
        " VALUES ('ACME', DATE '2026-01-06', 1.1234567, 'manual')",
    ],
)
def test_downgrade_refuses_while_something_would_be_lost(
    scratch_db: tuple[Config, sa.Engine], blocker: str
) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0108")
    with engine.begin() as conn:
        conn.execute(sa.text(blocker))
    with pytest.raises(DBAPIError, match="restore a pre-upgrade backup"):
        command.downgrade(cfg, "0107")


def test_downgrade_restores_six_places(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0107")
    _seed(engine)
    command.upgrade(cfg, "0108")
    command.downgrade(cfg, "0107")
    assert {(p, s) for _t, _c, p, s in _scales(engine)} == {(20, 6)}
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT close FROM security_prices")).scalar_one() == Decimal(
            "12.345678"
        )
        assert conn.execute(
            sa.text("SELECT quantity FROM readmodel.v1_holdings_latest")
        ).scalar_one() == Decimal("1.5")
