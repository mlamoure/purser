"""A security's asset mix (#1345, decision 348).

``security_mixes``: one row per symbol, keyed as holdings carry it
(``allocation.mix_key``: ASCII whitespace stripped, then a ticker upper-cased,
otherwise the text as sent), with its
share of each of eight asset classes in percent. CHECKs keep each share
between 0 and 100 and make the eight add up to exactly 100, so no code path
can store a partial mix. ``origin``: who set it, ``manual`` (a person) or
``agent``. No row: Purser does not know the mix, and the holding reads as
Unclassified.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0128"
down_revision: str | None = "0127"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CLASSES = (
    "us_stocks",
    "international_stocks",
    "bonds",
    "cash",
    "real_estate",
    "commodities",
    "crypto",
    "other",
)


def upgrade() -> None:
    op.create_table(
        "security_mixes",
        sa.Column("symbol", sa.Text(), primary_key=True),
        *(
            sa.Column(name, sa.Numeric(7, 4), nullable=False, server_default="0")
            for name in CLASSES
        ),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("symbol = btrim(symbol) AND symbol <> ''", name="security_mixes_symbol"),
        sa.CheckConstraint("origin IN ('manual', 'agent')", name="security_mixes_origin"),
        sa.CheckConstraint(
            " AND ".join(f"{name} BETWEEN 0 AND 100" for name in CLASSES),
            name="security_mixes_range",
        ),
        sa.CheckConstraint(" + ".join(CLASSES) + " = 100", name="security_mixes_sum"),
    )


def downgrade() -> None:
    op.drop_table("security_mixes")
