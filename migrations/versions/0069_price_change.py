"""Tell the person when a fixed amount posts at a new price (issue #715, DESIGN
decision 146).

- ``schedules.on_price_change``: what happens when a fixed-amount schedule's
  bank row differs from its amount — ``alert`` (match it, and once the new
  amount repeats raise a ``price_change`` suggestion and
  ``recurring.price_changed``), ``ask`` (propose the match for review instead
  of confirming it) or ``ignore`` (match it silently, as before). Existing
  schedules start at ``alert``: an alert needs the new amount to repeat, so
  nothing appears until a real price change has happened.
- ``matches.review_reason`` gains ``price_changed``: an ``ask`` schedule's
  proposal.
- ``suggestions.kind`` gains ``price_change``: the alert's card. A downgrade
  deletes those cards.

The thresholds are runtime settings (``price_change_*``), not columns.

DESIGN.md section 3 is updated in the same PR.

Revision ID: 0069
Revises: 0068
Create Date: 2026-11-28

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0069"
down_revision: str | None = "0068"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE schedules
  ADD COLUMN on_price_change TEXT NOT NULL DEFAULT 'alert',
  ADD CONSTRAINT schedules_on_price_change_check
    CHECK (on_price_change IN ('alert', 'ask', 'ignore'));

ALTER TABLE matches DROP CONSTRAINT matches_review_reason_check;
ALTER TABLE matches ADD CONSTRAINT matches_review_reason_check
  CHECK (review_reason IS NULL OR review_reason IN
         ('estimate', 'ambiguous', 'payee', 'difference', 'returned', 'price_changed'));

ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule', 'price_change'));
"""

DOWNGRADE_DDL = """
DELETE FROM suggestions WHERE kind = 'price_change';
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule'));
UPDATE matches SET review_reason = 'difference' WHERE review_reason = 'price_changed';
ALTER TABLE matches DROP CONSTRAINT matches_review_reason_check;
ALTER TABLE matches ADD CONSTRAINT matches_review_reason_check
  CHECK (review_reason IS NULL OR review_reason IN
         ('estimate', 'ambiguous', 'payee', 'difference', 'returned'));
ALTER TABLE schedules
  DROP CONSTRAINT IF EXISTS schedules_on_price_change_check,
  DROP COLUMN IF EXISTS on_price_change;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
