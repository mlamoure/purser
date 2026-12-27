"""Twelve Data as a price source (DESIGN section 8.3).

``security_prices.source`` and ``price_answered.source`` accept ``twelvedata``.
The downgrade deletes the rows that source wrote (closes and answered
ranges), as 0064 did for ``eodhd``, so the narrower checks hold.

Revision ID: 0152
Revises: 0151
Create Date: 2026-12-26

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0152"
down_revision: str | None = "0151"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _sources(sources: str) -> str:
    return f"""
ALTER TABLE security_prices DROP CONSTRAINT security_prices_source_values;
ALTER TABLE security_prices ADD CONSTRAINT security_prices_source_values
  CHECK (source IN ('manual', {sources}));
ALTER TABLE price_answered DROP CONSTRAINT price_answered_source_values;
ALTER TABLE price_answered ADD CONSTRAINT price_answered_source_values
  CHECK (source IN ({sources}));
"""


def upgrade() -> None:
    op.execute(_sources("'tiingo', 'eodhd', 'coinbase', 'twelvedata'"))


def downgrade() -> None:
    op.execute("DELETE FROM price_answered WHERE source = 'twelvedata'")
    op.execute("DELETE FROM security_prices WHERE source = 'twelvedata'")
    op.execute(_sources("'tiingo', 'eodhd', 'coinbase'"))
