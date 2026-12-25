"""Every payee alias points at its surviving payee; ``rules.match_text_bidx``
goes (issue #1609, decision 448).

``rules.alias_payee`` did not move the renamed payee's own aliases, so a payee
renamed twice left a chain of two or more steps, and the alias group (payee
memory, a rule's payee scope, split cards) missed the names behind the first
step. The renames that follow move them; this points the ones already made at
the payee their chain ends in. A chain that loops, which the service refuses to
write, has no end and is left alone.

``rules.match_text_bidx`` was written with each rule and read by nothing.

DESIGN.md section 3.1 and SCHEMA.md are updated in the same PR.

Revision ID: 0148
Revises: 0147
Create Date: 2026-12-24

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0148"
down_revision: str | None = "0147"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FLATTEN = """
WITH RECURSIVE chain (id, target) AS (
  SELECT id, merged_into_id FROM payees WHERE merged_into_id IS NOT NULL
  UNION
  SELECT chain.id, payees.merged_into_id
  FROM chain JOIN payees ON payees.id = chain.target
  WHERE payees.merged_into_id IS NOT NULL
)
UPDATE payees SET merged_into_id = survivor.id
FROM chain JOIN payees survivor
  ON survivor.id = chain.target AND survivor.merged_into_id IS NULL
WHERE payees.id = chain.id AND payees.merged_into_id <> survivor.id;
"""


def upgrade() -> None:
    op.execute(FLATTEN)
    op.execute("ALTER TABLE rules DROP COLUMN match_text_bidx")


def downgrade() -> None:
    op.execute("ALTER TABLE rules ADD COLUMN match_text_bidx TEXT")
