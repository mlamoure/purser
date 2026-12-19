"""Each provider close carries the day's total-return factor (#1344, decision 345).

``security_prices.total_return_factor``: the provider's adjusted close over its
adjusted close on the previous row of the same answer (splits and dividends
in), NULL on manual closes and on an answer's first row. The securities
providers' answered ranges are cleared, so the next price run asks every
symbol's history once more and fills the factor on the closes already stored
(their close is kept as stored). Coinbase keeps its ranges: a coin pays
nothing, so its total return is read from its stored closes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0127"
down_revision: str | None = "0123"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "security_prices",
        sa.Column("total_return_factor", sa.Numeric(30, 20), nullable=True),
    )
    op.create_check_constraint(
        "security_prices_total_return_factor_check",
        "security_prices",
        "total_return_factor IS NULL OR (total_return_factor > 0 AND source <> 'manual')",
    )
    op.execute("DELETE FROM price_answered WHERE source IN ('tiingo', 'eodhd')")


def downgrade() -> None:
    op.drop_constraint(
        "security_prices_total_return_factor_check", "security_prices", type_="check"
    )
    op.drop_column("security_prices", "total_return_factor")
