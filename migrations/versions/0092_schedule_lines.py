"""Split lines on a schedule and what happens when the bank amount differs
(issue #1079 parts 2 and 3, decision 189).

New table ``schedule_lines``: the lines a settled occurrence's bank row is
split into, written as a split's lines are (a category or another real
account, a signed amount in the flat form's sign, an optional memo), in the
order written (``position``). ``account_id`` is NULL once its target was
deleted (such lines are not applied: the row gets a split card instead). The
memo is a person's text, so it is Fernet ciphertext as ``schedules.memo_enc``
is.

New columns on ``schedules``:

- ``on_difference``: ``line`` (the difference goes onto one line, the
  default), ``category`` (one extra line carries it) or ``ask`` (nothing is
  split on its own; the row gets a split card). ``line`` on every existing
  schedule; none has lines until a person or an agent gives it some.
- ``difference_account_id``: for ``line``, the target of the line that takes
  the difference (NULL = the largest line in the row's direction); for
  ``category``, the category that gets its own line.

The downgrade refuses while a schedule carries lines: the code before this
revision would drop them silently. DESIGN section 3.1 is updated in the same
PR.

Revision ID: 0092
Revises: 0091
Create Date: 2026-12-04

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0092"
down_revision: str | None = "0091"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE schedule_lines (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  schedule_id UUID NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
  position    SMALLINT NOT NULL CHECK (position >= 0),
  account_id  UUID REFERENCES accounts(id) ON DELETE SET NULL,
  amount      NUMERIC(20,4) NOT NULL CHECK (amount <> 0),
  memo_enc    BYTEA,
  UNIQUE (schedule_id, position)
)
"""
    )
    op.execute(
        """
ALTER TABLE schedules
  ADD COLUMN on_difference TEXT NOT NULL DEFAULT 'line'
    CHECK (on_difference IN ('line', 'category', 'ask')),
  ADD COLUMN difference_account_id UUID REFERENCES accounts(id) ON DELETE SET NULL
"""
    )


def downgrade() -> None:
    bind = op.get_bind()
    lined = bind.execute(
        sa.text("SELECT count(DISTINCT schedule_id) FROM schedule_lines")
    ).scalar_one()
    if lined:
        raise RuntimeError(
            f"{lined} schedule(s) carry split lines, which the code before revision 0092 would"
            " drop. Clear them first (PATCH /schedules/{id} with lines: []), then downgrade."
        )
    op.execute("ALTER TABLE schedules DROP COLUMN difference_account_id, DROP COLUMN on_difference")
    op.execute("DROP TABLE schedule_lines")
