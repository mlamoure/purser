"""One option for automatic matching (issue #1047, DESIGN decision 186).

- ``schedules``: what was the schedule's auto-confirm rule (decision 142) is
  now only how far its amount may differ: ``auto_confirm`` becomes
  ``amount_match`` (``exact`` | ``within`` | ``any``; ``ask`` becomes
  ``exact``), ``auto_confirm_amount`` / ``auto_confirm_percent`` /
  ``auto_confirm_days`` become ``within_amount`` / ``within_percent`` /
  ``match_days``. The check constraints follow the names.
- ``matches.auto_rule`` may be ``exact`` (an exact-amount match settled on its
  own); ``matches.review_reason`` may be ``recommend`` (certain, but the
  household option says every match waits for approval).
- ``app_settings``: the household option ``auto_match`` replaces
  ``transfer_auto_link``. An install that turned transfer auto-linking off
  gets ``recommend``: a stored ``transfer_auto_link`` row of ``false`` wins;
  with no stored row, ``PURSER_TRANSFER_AUTO_LINK`` set to a false value in
  the environment the migration runs in. Every other install gets nothing
  stored, which reads as ``when_certain``. The ``transfer_auto_link`` row is
  deleted; the environment variable is not read again.

DESIGN.md section 3 is updated in the same PR.

Revision ID: 0091
Revises: 0090
Create Date: 2026-12-03

"""

import os
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0091"
down_revision: str | None = "0090"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE schedules
  DROP CONSTRAINT schedules_auto_confirm_check,
  DROP CONSTRAINT schedules_auto_confirm_amount_check,
  DROP CONSTRAINT schedules_auto_confirm_percent_check,
  DROP CONSTRAINT schedules_auto_confirm_days_check,
  DROP CONSTRAINT schedules_auto_confirm_tolerance_check;
ALTER TABLE schedules RENAME COLUMN auto_confirm TO amount_match;
ALTER TABLE schedules RENAME COLUMN auto_confirm_amount TO within_amount;
ALTER TABLE schedules RENAME COLUMN auto_confirm_percent TO within_percent;
ALTER TABLE schedules RENAME COLUMN auto_confirm_days TO match_days;
UPDATE schedules SET amount_match = 'exact' WHERE amount_match = 'ask';
ALTER TABLE schedules
  ALTER COLUMN amount_match SET DEFAULT 'exact',
  ADD CONSTRAINT schedules_amount_match_check
    CHECK (amount_match IN ('exact', 'within', 'any')),
  ADD CONSTRAINT schedules_within_amount_check
    CHECK (within_amount IS NULL OR within_amount >= 0),
  ADD CONSTRAINT schedules_within_percent_check
    CHECK (within_percent IS NULL OR (within_percent > 0 AND within_percent <= 100)),
  ADD CONSTRAINT schedules_match_days_check
    CHECK (match_days BETWEEN 0 AND 5),
  ADD CONSTRAINT schedules_within_tolerance_check
    CHECK ((amount_match = 'within') = (within_amount IS NOT NULL OR within_percent IS NOT NULL));
ALTER TABLE matches DROP CONSTRAINT matches_auto_rule_check;
ALTER TABLE matches ADD CONSTRAINT matches_auto_rule_check
  CHECK (auto_rule IS NULL OR auto_rule IN ('exact', 'within', 'any'));
ALTER TABLE matches DROP CONSTRAINT matches_review_reason_check;
ALTER TABLE matches ADD CONSTRAINT matches_review_reason_check
  CHECK (review_reason IS NULL OR review_reason IN
         ('estimate', 'ambiguous', 'payee', 'difference', 'returned', 'price_changed',
          'recommend'));
"""

DOWNGRADE_DDL = """
UPDATE matches SET auto_rule = 'within' WHERE auto_rule = 'exact';
ALTER TABLE matches DROP CONSTRAINT matches_auto_rule_check;
ALTER TABLE matches ADD CONSTRAINT matches_auto_rule_check
  CHECK (auto_rule IS NULL OR auto_rule IN ('within', 'any'));
UPDATE matches SET review_reason = 'difference' WHERE review_reason = 'recommend';
ALTER TABLE matches DROP CONSTRAINT matches_review_reason_check;
ALTER TABLE matches ADD CONSTRAINT matches_review_reason_check
  CHECK (review_reason IS NULL OR review_reason IN
         ('estimate', 'ambiguous', 'payee', 'difference', 'returned', 'price_changed'));
ALTER TABLE schedules
  DROP CONSTRAINT schedules_amount_match_check,
  DROP CONSTRAINT schedules_within_amount_check,
  DROP CONSTRAINT schedules_within_percent_check,
  DROP CONSTRAINT schedules_match_days_check,
  DROP CONSTRAINT schedules_within_tolerance_check;
UPDATE schedules SET amount_match = 'ask' WHERE amount_match = 'exact';
ALTER TABLE schedules RENAME COLUMN amount_match TO auto_confirm;
ALTER TABLE schedules RENAME COLUMN within_amount TO auto_confirm_amount;
ALTER TABLE schedules RENAME COLUMN within_percent TO auto_confirm_percent;
ALTER TABLE schedules RENAME COLUMN match_days TO auto_confirm_days;
ALTER TABLE schedules
  ALTER COLUMN auto_confirm SET DEFAULT 'ask',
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
"""


# What pydantic reads as false for a boolean setting (Settings parsed
# PURSER_TRANSFER_AUTO_LINK this way).
_FALSE = frozenset({"0", "off", "f", "false", "n", "no"})


def _auto_linking_was_off(conn: sa.Connection) -> bool:
    stored = conn.execute(
        sa.text("SELECT value FROM app_settings WHERE key = 'transfer_auto_link'")
    ).one_or_none()
    if stored is not None:
        return stored.value is False
    env = os.environ.get("PURSER_TRANSFER_AUTO_LINK")
    return env is not None and env.strip().lower() in _FALSE


def upgrade() -> None:
    op.execute(UPGRADE_DDL)
    conn = op.get_bind()
    if _auto_linking_was_off(conn):
        conn.execute(
            sa.text(
                "INSERT INTO app_settings (key, value) VALUES ('auto_match', '\"recommend\"')"
                " ON CONFLICT (key) DO NOTHING"
            )
        )
    conn.execute(sa.text("DELETE FROM app_settings WHERE key = 'transfer_auto_link'"))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "INSERT INTO app_settings (key, value)"
            " SELECT 'transfer_auto_link', 'false' FROM app_settings"
            " WHERE key = 'auto_match' AND value = '\"recommend\"'"
            " ON CONFLICT (key) DO NOTHING"
        )
    )
    conn.execute(sa.text("DELETE FROM app_settings WHERE key = 'auto_match'"))
    op.execute(DOWNGRADE_DDL)
