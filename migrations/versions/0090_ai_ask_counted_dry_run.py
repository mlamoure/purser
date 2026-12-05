"""Asks by an API token count toward the AI daily limit, and a dry run is
recorded (issue #876, decision 161 amended).

``ai_category_asks`` gains two columns:

- ``counted``: the ask counts toward the ledger day's ``ai_daily_limit``.
  The automatic pass's asks always do; an ask on request does when an API
  token made it (REST with a token, every MCP call), dry runs included. An
  ask by a person signed in to the web app does not. The day's count is the
  day's counted rows (``ai_category_asks_counted_day`` replaces
  ``ai_category_asks_auto_day``).
- ``dry_run``: the ask was a dry run. The provider answered, nothing was
  applied, and the answer is not one the automatic pass remembers: a dry run
  neither keeps the pass from sending the row nor makes it ``unplaced``.

Existing ``auto`` rows are marked counted, so the day the upgrade runs keeps
its count. Earlier ``request`` rows stay uncounted: before this revision no
ask on request counted, whoever made it. DESIGN section 3 is updated in the
same PR.

Revision ID: 0090
Revises: 0089
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0090"
down_revision: str | None = "0089"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE ai_category_asks
  ADD COLUMN counted BOOLEAN NOT NULL DEFAULT false,
  ADD COLUMN dry_run BOOLEAN NOT NULL DEFAULT false;
UPDATE ai_category_asks SET counted = true WHERE trigger = 'auto';
ALTER TABLE ai_category_asks
  ADD CONSTRAINT ai_category_asks_auto_counted
    CHECK (trigger = 'request' OR (counted AND NOT dry_run));
DROP INDEX ai_category_asks_auto_day;
CREATE INDEX ai_category_asks_counted_day
  ON ai_category_asks (ledger_day) WHERE counted;
"""

DOWNGRADE_DDL = """
DROP INDEX IF EXISTS ai_category_asks_counted_day;
DELETE FROM ai_category_asks WHERE dry_run;
ALTER TABLE ai_category_asks
  DROP CONSTRAINT IF EXISTS ai_category_asks_auto_counted,
  DROP COLUMN IF EXISTS dry_run,
  DROP COLUMN IF EXISTS counted;
CREATE INDEX ai_category_asks_auto_day
  ON ai_category_asks (ledger_day) WHERE trigger = 'auto';
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
