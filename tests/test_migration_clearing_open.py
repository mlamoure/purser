"""Migration 0149 (issue #1432): a ledger from before it starts with every
live side on a bank-fed account open, and nothing else.

Runs against a scratch database in the session's Postgres container so the
suite-wide migrated-to-head database is never touched. Synthetic data only.
"""

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

import purser.config
from tests.conftest import TEST_ENCRYPTION_KEY


@pytest.fixture
def scratch_db(database_url: str) -> Iterator[tuple[Config, sa.Engine]]:
    os.environ["PURSER_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
    purser.config.get_settings.cache_clear()

    admin = sa.create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text("DROP DATABASE IF EXISTS purser_clearing_open WITH (FORCE)"))
        conn.execute(sa.text("CREATE DATABASE purser_clearing_open"))
    admin.dispose()

    scratch_url = database_url.rsplit("/", 1)[0] + "/purser_clearing_open"
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)

    engine = sa.create_engine(scratch_url)
    yield cfg, engine
    engine.dispose()


def test_every_live_fed_side_starts_open(scratch_db: tuple[Config, sa.Engine]) -> None:
    cfg, engine = scratch_db
    command.upgrade(cfg, "0148")
    with engine.begin() as conn:
        connection = conn.execute(
            sa.text("INSERT INTO connections (provider, status) VALUES ('simplefin', 'active')"
                    " RETURNING id")
        ).scalar_one()  # fmt: skip

        def account(name: str, fed: bool) -> uuid.UUID:
            return conn.execute(  # type: ignore[no-any-return]
                sa.text(
                    "INSERT INTO accounts (name, type, path, connection_id, external_id)"
                    " VALUES (:n, 'checking', CAST(:p AS ltree), :c, :e) RETURNING id"
                ),
                {
                    "n": name,
                    "p": f"assets.{name}",
                    "c": connection if fed else None,
                    "e": f"SYN-{name}" if fed else None,
                },
            ).scalar_one()

        fed, cash = account("fed", True), account("cash", False)

        def row(status: str, reverses: uuid.UUID | None = None, back: bool = False) -> uuid.UUID:
            tx: uuid.UUID = conn.execute(
                sa.text(
                    "INSERT INTO transactions (date, status, origin, reverses_id, is_reversal)"
                    " VALUES ('2026-01-02', :s, 'human', :r, :b) RETURNING id"
                ),
                {"s": status, "r": reverses, "b": back},
            ).scalar_one()
            conn.execute(
                sa.text(
                    "INSERT INTO postings (transaction_id, account_id, amount, currency)"
                    " VALUES (:t, :f, -5, 'USD'), (:t, :c, 5, 'USD')"
                ),
                {"t": tx, "f": fed, "c": cash},
            )
            return tx

        posted, void = row("posted"), row("void")
        original = row("posted")
        replacement = row("posted", row("posted", original, back=True))
        # Deleting an account can leave a reversal with nothing after it.
        reversal = row("posted", row("posted"), back=True)
    command.upgrade(cfg, "0149")
    with engine.begin() as conn:
        opened = conn.execute(sa.text("SELECT transaction_id, account_id FROM clearing_open"))
        assert {tuple(side) for side in opened} == {
            (posted, fed),
            (replacement, fed),
            (reversal, fed),
        }
        assert void not in {posted, replacement}
    command.downgrade(cfg, "0148")
    with engine.connect() as conn:
        left = conn.execute(
            sa.text(
                "SELECT tgname FROM pg_trigger WHERE tgname LIKE 'clearing%'"
                " UNION ALL SELECT proname FROM pg_proc WHERE proname LIKE 'clearing%'"
                " UNION ALL SELECT relname FROM pg_class WHERE relname LIKE 'clearing%'"
                " UNION ALL SELECT relname FROM pg_class WHERE relname = 'transactions_entry_terms'"
            )
        ).all()
        assert left == []


def test_a_first_import_reads_each_row_by_key(scratch_db: tuple[Config, sa.Engine]) -> None:
    """A large import into a new ledger is one transaction. The autovacuum
    that analyzes a table meanwhile sees its pages and none of its rows, and
    from then on every index looks free to read whole: what a row reads must
    not grow with the rows before it."""
    cfg, engine = scratch_db
    command.upgrade(cfg, "0149")
    read = sa.text(
        "SELECT sum(coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0))"
        " FROM pg_stat_xact_user_tables"
        " WHERE relname IN ('transactions', 'postings', 'clearing_open')"
    )
    with engine.connect() as conn:
        connection = conn.execute(
            sa.text("INSERT INTO connections (provider, status) VALUES ('simplefin', 'active')"
                    " RETURNING id")
        ).scalar_one()  # fmt: skip
        fed, cash = (
            conn.execute(
                sa.text(
                    "INSERT INTO accounts (name, type, path, connection_id)"
                    " VALUES (:n, 'checking', CAST(:p AS ltree), :c) RETURNING id"
                ),
                {"n": name, "p": f"assets.{name}", "c": link},
            ).scalar_one()
            for name, link in (("fed", connection), ("cash", None))
        )

        def rows(count: int) -> int:
            """Import ``count`` rows; how many rows of the ledger that read."""
            before = conn.execute(read).scalar_one()
            ids = [uuid.uuid4() for _ in range(count)]
            conn.execute(
                sa.text(
                    "INSERT INTO transactions (id, date, status, origin, superseded_by)"
                    " VALUES (:i, '2026-01-02', :s, 'import', :n)"
                ),
                [
                    {"i": i, "s": "void" if n % 2 else "posted", "n": ids[n - 1] if n % 2 else None}
                    for n, i in enumerate(ids)
                ],
            )
            conn.execute(
                sa.text(
                    "INSERT INTO postings (transaction_id, account_id, amount, currency)"
                    " VALUES (:i, :a, :m, 'USD')"
                ),
                [{"i": i, "a": a, "m": m} for i in ids for a, m in ((fed, -5), (cash, 5))],
            )
            return int(conn.execute(read).scalar_one() - before)

        first = rows(200)
        rows(800)
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as other:
            other.execute(sa.text("ANALYZE transactions, postings, clearing_open"))
        assert rows(200) < first * 1.5
        conn.rollback()
