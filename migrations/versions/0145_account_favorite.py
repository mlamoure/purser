"""An account can be a favorite of the household's (issue #1580, decision 428).

``accounts.favorite_at``, nullable: when the account was made a favorite. The
apps list a group's favorites first; no balance, listing filter or order of an
API answer reads it. Real accounts only, like ``hidden_at``: the
``accounts_virtual_favorite_null`` CHECK keeps categories out.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0145
Revises: 0144
Create Date: 2026-12-24

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0145"
down_revision: str | None = "0144"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE accounts
  ADD COLUMN favorite_at TIMESTAMPTZ NULL,
  ADD CONSTRAINT accounts_virtual_favorite_null
    CHECK (NOT is_virtual OR favorite_at IS NULL);
"""

DOWNGRADE_DDL = "ALTER TABLE accounts DROP COLUMN favorite_at;"


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
