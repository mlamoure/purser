"""Schedules can opt in to varying timing.

Revision ID: 0161
Revises: 0160
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0161"
down_revision: str | None = "0160"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None


def upgrade() -> None:
    op.add_column(
        "schedules",
        sa.Column("timing_varies", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("schedules", "timing_varies")
