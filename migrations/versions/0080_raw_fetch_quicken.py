"""``raw_fetches.source`` gains ``quicken`` (issue #810, decision 168).

A Quicken for Mac data file is imported through the planner QIF and CSV share,
and like them it is archived before any ledger write (decision 53). What is
archived is not the data file itself, a database that also holds bank logins
and account numbers, but the canonical JSON of what the reader took from it:
accounts, register rows and their lines. That text is the import's raw input,
under its own source value.

Nothing else changes: no row is rewritten and the append-only triggers stay.
The downgrade refuses while a ``quicken`` archive row exists, because
``raw_fetches`` is append-only and the narrower CHECK would reject the row.
DESIGN section 3 is updated in the same PR.

Revision ID: 0080
Revises: 0079
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0080"
down_revision: str | None = "0079"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE raw_fetches DROP CONSTRAINT IF EXISTS raw_fetches_source_check;
ALTER TABLE raw_fetches
  ADD CONSTRAINT raw_fetches_source_check
  CHECK (source IN ('simplefin', 'qif', 'csv', 'capture', 'quicken'));
"""

DOWNGRADE_DDL = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM raw_fetches WHERE source = 'quicken') THEN
    RAISE EXCEPTION 'a Quicken import is archived in raw_fetches; a downgrade below 0080 '
      'cannot keep it (restore a pre-0080 backup instead)';
  END IF;
END $$;
ALTER TABLE raw_fetches DROP CONSTRAINT IF EXISTS raw_fetches_source_check;
ALTER TABLE raw_fetches
  ADD CONSTRAINT raw_fetches_source_check
  CHECK (source IN ('simplefin', 'qif', 'csv', 'capture'));
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
