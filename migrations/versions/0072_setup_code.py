"""The first-run setup code (issue #657, decision 157).

Until the first administrator exists, ``POST /auth/setup`` is the one write
that needs no credential. It now needs a one-time code that only someone who
can read Purser's log has: ``purser serve`` creates the single ``setup_code``
row at start while no user exists and prints the code, and the transaction
that creates the first user deletes the row.

The code is stored Fernet-encrypted (``code_enc``), not hashed, so that every
start and every API replica prints the same code until setup is done; a hash
could be printed once only, and a restart before setup would strand the person
or silently change the code.

The table starts empty. An instance that already has a user never gets a row;
one that was started but not yet set up gets its code at the next start.
DESIGN section 3 is updated in the same PR.

Revision ID: 0072
Revises: 0071
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0072"
down_revision: str | None = "0071"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE setup_code (
  id         BOOLEAN PRIMARY KEY DEFAULT true CHECK (id),
  code_enc   BYTEA NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

DOWNGRADE_DDL = """
DROP TABLE IF EXISTS setup_code;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
