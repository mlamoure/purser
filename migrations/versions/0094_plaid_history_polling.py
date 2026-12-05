"""Plaid: every sync asks for the whole investment history (issue #688, decision 192).

Drops the four ``plaid_items`` columns the history polling kept
(``history_pull_until``, ``transactions_through``, ``history_partial_count``,
``history_retry_after``): every Plaid sync whose holdings came now asks for
the whole 24 months, so there is nothing to remember between syncs. Plaid
was never released (it ships switched off), so nothing is converted. DESIGN
section 3.1 is updated in the same PR.

The downgrade adds the columns back with their old defaults.

Revision ID: 0094
Revises: 0093
Create Date: 2026-12-04

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0094"
down_revision: str | None = "0093"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE plaid_items DROP COLUMN history_pull_until;
ALTER TABLE plaid_items DROP COLUMN transactions_through;
ALTER TABLE plaid_items DROP COLUMN history_partial_count;
ALTER TABLE plaid_items DROP COLUMN history_retry_after;
"""

DOWNGRADE_DDL = """
ALTER TABLE plaid_items
  ADD COLUMN history_pull_until TIMESTAMPTZ NOT NULL DEFAULT now() + interval '7 days';
ALTER TABLE plaid_items ADD COLUMN transactions_through TIMESTAMPTZ;
ALTER TABLE plaid_items ADD COLUMN history_partial_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE plaid_items ADD COLUMN history_retry_after TIMESTAMPTZ;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
