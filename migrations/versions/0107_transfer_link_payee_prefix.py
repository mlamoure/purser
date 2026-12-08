"""A transfer_link rule may be scoped to a payee prefix (issue #1191, DESIGN
decision 236).

Banks put a reference that changes with every payment into the payee text,
so a rule scoped to one payee (decision 67) never fires twice. A transfer_link
rule may now carry the rule columns' text match as a payee prefix
(``match_field = 'payee'``, ``match_mode = 'prefix'``, ``match_text``): it then
covers a pair when either leg's own payee name starts with the text. No other
text match, and never together with ``payee_scope_id`` (one meaning per rule,
CHECK ``rules_transfer_link_scope_shape``). Schema only: every existing rule
carries no text, so there is no backfill. DESIGN.md section 3 is updated in
the same PR.

The downgrade restores the old shape, where a transfer_link rule carries no
text. Dropping a prefix widens the rule to its whole account pair, a
drift-blind change the activation confirm exists to gate (decision 46), so an
ACTIVE prefix rule is disabled first, as 0030's downgrade does for a payee
scope; re-activating it re-runs the confirm against the broader count.

Revision ID: 0107
Revises: 0106
Create Date: 2026-12-07

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0107"
down_revision: str | None = "0106"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTION_SHAPE = """
ALTER TABLE rules DROP CONSTRAINT IF EXISTS rules_action_shape;
ALTER TABLE rules ADD CONSTRAINT rules_action_shape CHECK (
  (type='categorize'    AND category_id IS NOT NULL AND payee_name_enc IS NULL
                        AND pair_account_a IS NULL) OR
  (type='rename'        AND payee_name_enc IS NOT NULL AND category_id IS NULL
                        AND pair_account_a IS NULL) OR
  (type='transfer_link' AND pair_account_a IS NOT NULL AND pair_account_b IS NOT NULL
                        AND pair_account_a <> pair_account_b
                        AND category_id IS NULL AND payee_name_enc IS NULL
                        AND {text}
                        AND account_ids IS NULL
                        AND direction IS NULL AND amount_min IS NULL AND amount_max IS NULL));
"""

UPGRADE_DDL = (
    ACTION_SHAPE.format(
        text="(match_field IS NULL OR (match_field = 'payee' AND match_mode = 'prefix'))"
    )
    + """
ALTER TABLE rules ADD CONSTRAINT rules_transfer_link_scope_shape CHECK (
  match_field IS NULL OR payee_scope_id IS NULL);
"""
)

DOWNGRADE_DDL = """
UPDATE rules SET state = 'disabled', updated_at = now()
  WHERE type = 'transfer_link' AND match_field IS NOT NULL AND state = 'active';
UPDATE rules SET match_field = NULL, match_mode = NULL, match_text_enc = NULL,
                 match_text_bidx = NULL, updated_at = now()
  WHERE type = 'transfer_link' AND match_field IS NOT NULL;
ALTER TABLE rules DROP CONSTRAINT IF EXISTS rules_transfer_link_scope_shape;
""" + ACTION_SHAPE.format(text="match_field IS NULL")


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
