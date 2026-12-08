"""transactions.remind_on (issue #1188, DESIGN decision 231).

``transactions.remind_on DATE``: the ledger day a late expected row is listed
in Needs attention again, set by "Remind me tomorrow" on a late bill. While
it is after the ledger day the row is left out of the Late bills and
Unmatched entries types and their counts; nothing else reads it, so the
row's date, its place in the forecast and what may match it are unchanged.
NULL everywhere else. DESIGN.md section 3 is updated in the same PR.

The downgrade drops the column, and with it every reminder a person set.

Revision ID: 0106
Revises: 0105
Create Date: 2026-12-07

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0106"
down_revision: str | None = "0105"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE transactions ADD COLUMN remind_on DATE")


def downgrade() -> None:
    op.execute("ALTER TABLE transactions DROP COLUMN remind_on")
