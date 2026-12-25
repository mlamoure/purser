"""The zero-sum check plans its query for the row it checks (issue #1661).

``check_postings_balance`` runs once per changed posting, at commit. After a
few runs on a connection, Postgres may keep one plan for its query. Chosen
while the ledger held about one transaction, that plan reads both tables in
full, and a later large commit on the same connection ran it once per posting:
600 transactions took over two minutes instead of under a second. Planning
each time costs a fraction of a millisecond and always uses the indexes.

Revision ID: 0151
Revises: 0150
Create Date: 2026-12-25

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0151"
down_revision: str | None = "0150"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER FUNCTION check_postings_balance() SET plan_cache_mode = force_custom_plan")


def downgrade() -> None:
    op.execute("ALTER FUNCTION check_postings_balance() RESET plan_cache_mode")
