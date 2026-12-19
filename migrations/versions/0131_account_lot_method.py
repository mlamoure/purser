"""An account's default lot method for sales (issue #1346, decision 370).

- ``accounts.lot_method``: how a ``sell`` recorded in Purser that names no
  lots draws on them when every share is in a lot that day: ``fifo`` (the
  default), ``lifo`` or ``hifo`` (``core.lots.SELECTION_METHODS``). Only a
  brokerage account takes another than ``fifo``
  (``accounts_lot_method_brokerage``). Every existing account starts at
  ``fifo``; no stored disposition changes.

DESIGN.md sections 3.1, 8 and 12 are updated in the same PR.

Revision ID: 0131
Revises: 0130
Create Date: 2026-12-14

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0131"
down_revision: str | None = "0130"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE accounts
  ADD COLUMN lot_method TEXT NOT NULL DEFAULT 'fifo',
  ADD CONSTRAINT accounts_lot_method_values CHECK (lot_method IN ('fifo', 'lifo', 'hifo')),
  ADD CONSTRAINT accounts_lot_method_brokerage CHECK (lot_method = 'fifo' OR type = 'brokerage');
"""

DOWNGRADE_DDL = """
ALTER TABLE accounts
  DROP CONSTRAINT accounts_lot_method_brokerage,
  DROP CONSTRAINT accounts_lot_method_values,
  DROP COLUMN lot_method;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
