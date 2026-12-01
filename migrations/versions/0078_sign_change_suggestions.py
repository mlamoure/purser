"""A bank that changes its sign convention is told to the person (issue #638
phase 1, DESIGN decision 165).

- ``suggestions.kind`` gains ``sign_change``: one card per episode in which
  the bank re-sent rows the ledger holds with the opposite sign, shown at
  level Problems on Needs attention until someone acknowledges it. Its
  evidence remembers the originals it reported, so each is told once.
  A downgrade deletes those cards.

No other schema change: the guard compares identities the importer already
computes, and ``accounts.feed_invert`` keeps its meaning.

DESIGN.md section 3 is updated in the same PR.

Revision ID: 0078
Revises: 0077
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0078"
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule', 'price_change', 'sign_change'));
"""

DOWNGRADE_DDL = """
DELETE FROM suggestions WHERE kind = 'sign_change';
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule', 'price_change'));
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
