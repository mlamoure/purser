"""Re-derive stored net worth where a row's cash in transit had no value
(issue #1389, decision 375).

A hand-tracked holdings row whose shares have no value (no close, out of
range) now counts its cash in transit in net worth. Days already stored in
``net_worth_daily`` before this release left that cash out, and nothing
dirties them: this marks ``balance_watermark.networth_dirty_from`` from the
oldest such row, so ``networth.consume_watermark`` re-materializes from
there on its next run. Nothing is marked when there is no such row. No
schema change; the running balances are untouched.

DESIGN.md section 3 notes it beside ``balance_watermark``.

Revision ID: 0133
Revises: 0132
Create Date: 2026-12-15

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0133"
down_revision: str | None = "0132"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    earliest = conn.execute(
        sa.text(
            "SELECT min(as_of) FROM holdings_snapshots"
            " WHERE source = 'manual' AND in_transit IS NOT NULL AND market_value IS NULL"
        )
    ).scalar_one_or_none()
    if earliest is None:
        return
    conn.execute(
        sa.text(
            "UPDATE balance_watermark SET"
            " networth_dirty_from = LEAST(COALESCE(networth_dirty_from, :d), :d),"
            " updated_at = now()"
        ),
        {"d": earliest},
    )


def downgrade() -> None:
    """Nothing to undo: marking the watermark only re-derives stored days."""
