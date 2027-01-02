"""The category named for one match's difference (issue #1836, decision 493).

``matches.difference_account_id``: where a person or an agent put the
difference between a schedule's lines and the bank amount when confirming the
match, whatever the schedule's rule. NULL, as on every existing match, leaves
it to the rule. It is kept on the match because a matched pending row is
replaced by its posted row, which is split again.

Revision ID: 0163
Revises: 0162
Create Date: 2026-12-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0163"
down_revision: str | None = "0162"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE matches ADD COLUMN difference_account_id UUID"
        " REFERENCES accounts(id) ON DELETE SET NULL"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE matches DROP COLUMN difference_account_id")
