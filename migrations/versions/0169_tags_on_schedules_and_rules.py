"""Tags on schedules, their split lines and rules (issue #1728).

``schedule_tags`` and ``schedule_line_tags``: the tags a schedule puts on each
transaction it plans, and on each line that transaction is split into.
``rule_tags``: the tags a ``rename`` rule adds. ``transaction_tags_off``: the
tags somebody took off a transaction, which no schedule, rule or match puts back.

A rename rule may now carry no name, when it only tags. ``rules_action_shape``
cannot read another table, so it allows it, and ``purser.rules`` refuses a
rule with neither. Schema only: no row changes.

The downgrade puts the old shape back ``NOT VALID``: a rule that only tags has
no name to be given. Such a rule stays, but the older code cannot update it, so
it can be neither paused nor deleted there. Delete those rules first, or upgrade
again. What was taken off is forgotten.

SCHEMA.md is regenerated in the same PR.

Revision ID: 0169
Revises: 0168
"""

from alembic import op

revision = "0169"
down_revision = "0168"
branch_labels = None
depends_on = None

TABLES = (
    ("schedule_tags", "schedule_id", "schedules"),
    ("schedule_line_tags", "line_id", "schedule_lines"),
    ("rule_tags", "rule_id", "rules"),
)
LINK_TABLE = """
CREATE TABLE {table} (
  {owner} UUID NOT NULL REFERENCES {owners}(id) ON DELETE CASCADE,
  tag_id  UUID NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY ({owner}, tag_id)
);
CREATE INDEX {table}_tag ON {table} (tag_id);
"""

OFF_TABLE = """
CREATE TABLE transaction_tags_off (
  stable_id  UUID NOT NULL,
  tag_id     UUID NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  from_line  BOOLEAN NOT NULL DEFAULT false,
  carried    UUID[] NOT NULL DEFAULT '{}',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (stable_id, tag_id)
);
CREATE INDEX transaction_tags_off_tag ON transaction_tags_off (tag_id);
"""

ACTION_SHAPE = """
ALTER TABLE rules DROP CONSTRAINT IF EXISTS rules_action_shape;
ALTER TABLE rules ADD CONSTRAINT rules_action_shape CHECK (
  (type='categorize'    AND (category_id IS NOT NULL OR state='archived')
                        AND payee_name_enc IS NULL
                        AND pair_account_a IS NULL) OR
  (type='rename'        {name}AND category_id IS NULL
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
    for table, owner, owners in TABLES:
        op.execute(LINK_TABLE.format(table=table, owner=owner, owners=owners))
    op.execute(OFF_TABLE)
    op.execute(ACTION_SHAPE.format(name="", valid=""))


def downgrade() -> None:
    op.execute(ACTION_SHAPE.format(name="AND payee_name_enc IS NOT NULL ", valid=" NOT VALID"))
    op.execute("DROP TABLE transaction_tags_off")
    for table, _, _ in TABLES:
        op.execute(f"DROP TABLE {table}")
