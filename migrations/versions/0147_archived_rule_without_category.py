"""An archived rule may lose its category (issue #1609, decision 443).

A rule a person deletes is kept as ``archived``, so audit rows that name it
stay readable. Its category could then never be deleted, for a rule nobody
sees any more. ``rules_action_shape`` now lets an archived categorize rule
have no category; a rule in any other state still needs one. Schema only: no
row changes.

The downgrade puts the old shape back ``NOT VALID``: an archived rule whose
category is gone has none to be given, and it never runs.

SCHEMA.md is regenerated in the same PR.

Revision ID: 0147
Revises: 0146
Create Date: 2026-12-24

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0147"
down_revision: str | None = "0146"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTION_SHAPE = """
ALTER TABLE rules DROP CONSTRAINT IF EXISTS rules_action_shape;
ALTER TABLE rules ADD CONSTRAINT rules_action_shape CHECK (
  (type='categorize'    AND {category} AND payee_name_enc IS NULL
                        AND pair_account_a IS NULL) OR
  (type='rename'        AND payee_name_enc IS NOT NULL AND category_id IS NULL
                        AND pair_account_a IS NULL) OR
  (type='transfer_link' AND pair_account_a IS NOT NULL AND pair_account_b IS NOT NULL
                        AND pair_account_a <> pair_account_b
                        AND category_id IS NULL AND payee_name_enc IS NULL
                        AND (match_field IS NULL OR
                             (match_field = 'payee' AND match_mode = 'prefix'))
                        AND account_ids IS NULL
                        AND direction IS NULL
                        AND amount_min IS NULL AND amount_max IS NULL)){valid};
"""


def upgrade() -> None:
    op.execute(
        ACTION_SHAPE.format(category="(category_id IS NOT NULL OR state='archived')", valid="")
    )


def downgrade() -> None:
    op.execute(ACTION_SHAPE.format(category="category_id IS NOT NULL", valid=" NOT VALID"))
