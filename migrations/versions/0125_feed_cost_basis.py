"""How an account's feed sends a holding's cost basis (#1325, decision 339)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0125"
down_revision: str | None = "0122"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "accounts",
        sa.Column("feed_cost_basis", sa.Text(), nullable=False, server_default="total"),
    )
    op.create_check_constraint(
        "accounts_feed_cost_basis_values",
        "accounts",
        "feed_cost_basis IN ('total', 'per_share', 'ignore')",
    )
    op.create_check_constraint(
        "accounts_feed_cost_basis_brokerage",
        "accounts",
        "feed_cost_basis = 'total' OR type = 'brokerage'",
    )


def downgrade() -> None:
    op.drop_constraint("accounts_feed_cost_basis_brokerage", "accounts", type_="check")
    op.drop_constraint("accounts_feed_cost_basis_values", "accounts", type_="check")
    op.drop_column("accounts", "feed_cost_basis")
