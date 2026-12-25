"""Migration 0145 (#1580, decision 428): accounts gain ``favorite_at``, empty,
and lose it again on the way down; nothing else about an account changes."""

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from tests.test_migration_transaction_voids import scratch_db  # noqa: F401 (fixture re-export)


def test_no_account_starts_as_a_favorite(
    scratch_db: tuple[Config, sa.Engine],  # noqa: F811
) -> None:
    cfg, engine = scratch_db
    accounts = sa.text("SELECT to_jsonb(a) - 'favorite_at' FROM accounts a ORDER BY path")
    command.upgrade(cfg, "0144")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO accounts (name, type, path, hidden_at) VALUES "
                "('Checking', 'checking', 'assets.checking', NULL), "
                "('Old card', 'credit_card', 'liabilities.old', now())"
            )
        )
        before = conn.execute(accounts).scalars().all()
    command.upgrade(cfg, "0145")
    with engine.begin() as conn:
        assert conn.execute(accounts).scalars().all() == before
        favorites = sa.text("SELECT count(*) FROM accounts WHERE favorite_at IS NOT NULL")
        assert conn.execute(favorites).scalar_one() == 0
        conn.execute(sa.text("UPDATE accounts SET favorite_at = now() WHERE NOT is_virtual"))
    command.downgrade(cfg, "0144")
    with engine.connect() as conn:
        assert conn.execute(accounts).scalars().all() == before
    command.upgrade(cfg, "0145")
