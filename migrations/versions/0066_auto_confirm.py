"""Confirm a scheduled transaction automatically within a tolerance (issue #705,
DESIGN decision 142).

- ``schedules.auto_confirm``: what the matcher does when a bank row arrives for
  an occurrence whose amount or date is an estimate — ``ask`` (propose it for
  review, as before), ``within`` (confirm it when the difference is within
  ``auto_confirm_amount`` or ``auto_confirm_percent`` of the scheduled amount)
  or ``any`` (confirm it whatever the amount). ``auto_confirm_days`` bounds the
  date difference (0 to the matcher's 5-day window). Existing schedules start
  at ``ask``: nothing changes until a person sets a rule.
- ``matches.auto_rule``: the rule that confirmed the match (``within`` /
  ``any``), NULL for every other match.
- ``matches.decided_at``: when a match was confirmed or rejected (NULL on rows
  decided before this migration and on open proposals).
- ``matches.review_reason``: why the matcher proposed instead of confirming —
  ``estimate``, ``ambiguous``, ``payee``, ``difference`` — or ``returned``
  for a pair a person sent back to review. NULL on older proposals.

DESIGN.md section 3 is updated in the same PR.

Revision ID: 0066
Revises: 0065
Create Date: 2026-11-28

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0066"
down_revision: str | None = "0065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE schedules
  ADD COLUMN auto_confirm TEXT NOT NULL DEFAULT 'ask',
  ADD COLUMN auto_confirm_amount NUMERIC(20,4),
  ADD COLUMN auto_confirm_percent NUMERIC(5,2),
  ADD COLUMN auto_confirm_days SMALLINT NOT NULL DEFAULT 3,
  ADD CONSTRAINT schedules_auto_confirm_check
    CHECK (auto_confirm IN ('ask', 'within', 'any')),
  ADD CONSTRAINT schedules_auto_confirm_amount_check
    CHECK (auto_confirm_amount IS NULL OR auto_confirm_amount >= 0),
  ADD CONSTRAINT schedules_auto_confirm_percent_check
    CHECK (auto_confirm_percent IS NULL
           OR (auto_confirm_percent > 0 AND auto_confirm_percent <= 100)),
  ADD CONSTRAINT schedules_auto_confirm_days_check
    CHECK (auto_confirm_days BETWEEN 0 AND 5),
  ADD CONSTRAINT schedules_auto_confirm_tolerance_check
    CHECK ((auto_confirm = 'within')
           = (auto_confirm_amount IS NOT NULL OR auto_confirm_percent IS NOT NULL));

ALTER TABLE matches
  ADD COLUMN auto_rule TEXT,
  ADD COLUMN decided_at TIMESTAMPTZ,
  ADD COLUMN review_reason TEXT,
  ADD CONSTRAINT matches_auto_rule_check
    CHECK (auto_rule IS NULL OR auto_rule IN ('within', 'any')),
  ADD CONSTRAINT matches_review_reason_check
    CHECK (review_reason IS NULL
           OR review_reason IN ('estimate', 'ambiguous', 'payee', 'difference', 'returned'));

-- "Confirmed automatically" lists recent rule confirmations.
CREATE INDEX matches_auto_rule_decided
  ON matches (decided_at) WHERE auto_rule IS NOT NULL;
"""

DOWNGRADE_DDL = """
DROP INDEX IF EXISTS matches_auto_rule_decided;
ALTER TABLE matches
  DROP CONSTRAINT IF EXISTS matches_review_reason_check,
  DROP CONSTRAINT IF EXISTS matches_auto_rule_check,
  DROP COLUMN IF EXISTS review_reason,
  DROP COLUMN IF EXISTS decided_at,
  DROP COLUMN IF EXISTS auto_rule;
ALTER TABLE schedules
  DROP CONSTRAINT IF EXISTS schedules_auto_confirm_tolerance_check,
  DROP CONSTRAINT IF EXISTS schedules_auto_confirm_days_check,
  DROP CONSTRAINT IF EXISTS schedules_auto_confirm_percent_check,
  DROP CONSTRAINT IF EXISTS schedules_auto_confirm_amount_check,
  DROP CONSTRAINT IF EXISTS schedules_auto_confirm_check,
  DROP COLUMN IF EXISTS auto_confirm_days,
  DROP COLUMN IF EXISTS auto_confirm_percent,
  DROP COLUMN IF EXISTS auto_confirm_amount,
  DROP COLUMN IF EXISTS auto_confirm;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
