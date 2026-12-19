"""Migration 0131 (#1346, decision 370): every account starts at first in,
only a brokerage account takes another method, and the downgrade drops the
column. Synthetic data only."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError

from tests.conftest import TEST_ENCRYPTION_KEY


def test_upgrade_defaults_and_checks_then_downgrade(database_url, monkeypatch):  # type: ignore[no-untyped-def]
    from purser.config import get_settings

    monkeypatch.setenv("PURSER_ENCRYPTION_KEY", TEST_ENCRYPTION_KEY)
    get_settings.cache_clear()
    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.begin() as conn:
        conn.execute(sa.text("CREATE DATABASE purser_upgrade_lot_method"))
    admin.dispose()

    url = database_url.rsplit("/", 1)[0] + "/purser_upgrade_lot_method"
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    engine = sa.create_engine(url)
    try:
        command.upgrade(cfg, "0130")
        with engine.begin() as conn:
            conn.execute(
                sa.text("""
                INSERT INTO accounts (name, type, path, investment_kind, investment_group,
                                      tax_treatment)
                VALUES ('Index Brokerage', 'brokerage', 'assets.ib', 'brokerage', 'brokerage',
                        'taxable')
            """)
            )
            conn.execute(
                sa.text("""
                INSERT INTO accounts (name, type, path)
                VALUES ('Example Checking', 'checking', 'assets.checking')
            """)
            )
        command.upgrade(cfg, "0131")
        with engine.begin() as conn:
            methods = set(conn.execute(sa.text("SELECT lot_method FROM accounts")).scalars())
            assert methods == {"fifo"}  # the two above and the system accounts
            conn.execute(
                sa.text("UPDATE accounts SET lot_method = 'hifo' WHERE path = 'assets.ib'")
            )
        for path, method in (("assets.checking", "lifo"), ("assets.ib", "average")):
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    sa.text("UPDATE accounts SET lot_method = :m WHERE path = :p"),
                    {"m": method, "p": path},
                )
        command.downgrade(cfg, "0130")
        with engine.connect() as conn:
            columns = conn.execute(
                sa.text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'accounts' AND column_name = 'lot_method'
            """)
            ).all()
            assert columns == []
    finally:
        engine.dispose()
        get_settings.cache_clear()
