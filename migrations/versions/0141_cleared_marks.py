"""A person's, an agent's or a reconcile's cleared mark (issue #1455, decisions 392-393).

``cleared_marks``: one row per marked side of a posted register row, keyed by
the row's public identity (``stable_id``, shared by its revisions, so a
correction keeps the mark) and the account of the side. ``marked_on`` is the
ledger day it was marked, the date the mark shows. A side table because the
posted guard makes every ``transactions`` column immutable once posted.
Bank evidence wins over a stored mark when it reads.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0141
Revises: 0133
Create Date: 2026-12-16

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0141"
down_revision: str | None = "0133"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE cleared_marks (
  stable_id  UUID NOT NULL,
  account_id UUID NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  marked_on  DATE NOT NULL,
  PRIMARY KEY (stable_id, account_id)
);
"""

DOWNGRADE_DDL = "DROP TABLE cleared_marks;"


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
