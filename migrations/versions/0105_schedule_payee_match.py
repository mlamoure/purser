"""A schedule can name the bank's payee text (issue #1186, DESIGN decision 224).

- ``schedules.payee_match``: ``automatic`` (payee similarity, the default and
  every existing schedule's value), ``equals`` or ``contains``.
- ``schedules.payee_match_text_enc``: the rule's text, Fernet like every
  narrative field; NULL exactly when the mode is ``automatic``.

A bank row that fails a set rule is no candidate for the schedule's
occurrences (``purser/matching.py``). DESIGN.md section 3 is updated in the
same PR.

The downgrade drops both columns, and with them every rule a person set.

Revision ID: 0105
Revises: 0104
Create Date: 2026-12-07

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0105"
down_revision: str | None = "0104"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE schedules
  ADD COLUMN payee_match TEXT NOT NULL DEFAULT 'automatic',
  ADD COLUMN payee_match_text_enc BYTEA,
  ADD CONSTRAINT schedules_payee_match_check
    CHECK (payee_match IN ('automatic', 'equals', 'contains')),
  ADD CONSTRAINT schedules_payee_match_text_check
    CHECK ((payee_match = 'automatic') = (payee_match_text_enc IS NULL));
"""

DOWNGRADE_DDL = """
ALTER TABLE schedules
  DROP CONSTRAINT schedules_payee_match_text_check,
  DROP CONSTRAINT schedules_payee_match_check,
  DROP COLUMN payee_match_text_enc,
  DROP COLUMN payee_match;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
