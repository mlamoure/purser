"""A target asset mix per scope (issue #1347, decision 373).

``target_mixes``: the person's target asset mix for a scope the Investments
page shows: all investment accounts (``account_id`` and ``investment_group``
both null), an account group, or one investment account. At most one per
scope (``target_mixes_one_per_scope``, on the scope's key: the account id,
the group or ``all``); no scope inherits another's. The classes are decision
348's, in percent, CHECKed between 0 and 100 and to add up to exactly 100,
as ``security_mixes``' are. ``origin``: who set it, ``manual`` (a person) or
``agent``. Purser shows the drift from it and never says what to do.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0132
Revises: 0131
Create Date: 2026-12-14

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0132"
down_revision: str | None = "0131"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE target_mixes (
  id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id           UUID REFERENCES accounts(id) ON DELETE CASCADE,
  investment_group     TEXT CONSTRAINT target_mixes_group
                       CHECK (investment_group IN ('brokerage', 'retirement', 'other')),
  us_stocks            NUMERIC(7,4) NOT NULL DEFAULT 0,
  international_stocks NUMERIC(7,4) NOT NULL DEFAULT 0,
  bonds                NUMERIC(7,4) NOT NULL DEFAULT 0,
  cash                 NUMERIC(7,4) NOT NULL DEFAULT 0,
  real_estate          NUMERIC(7,4) NOT NULL DEFAULT 0,
  commodities          NUMERIC(7,4) NOT NULL DEFAULT 0,
  crypto               NUMERIC(7,4) NOT NULL DEFAULT 0,
  other                NUMERIC(7,4) NOT NULL DEFAULT 0,
  origin               TEXT NOT NULL CONSTRAINT target_mixes_origin
                       CHECK (origin IN ('manual', 'agent')),
  updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT target_mixes_one_key CHECK (account_id IS NULL OR investment_group IS NULL),
  CONSTRAINT target_mixes_range CHECK (
    us_stocks BETWEEN 0 AND 100 AND international_stocks BETWEEN 0 AND 100
    AND bonds BETWEEN 0 AND 100 AND cash BETWEEN 0 AND 100
    AND real_estate BETWEEN 0 AND 100 AND commodities BETWEEN 0 AND 100
    AND crypto BETWEEN 0 AND 100 AND other BETWEEN 0 AND 100),
  CONSTRAINT target_mixes_sum CHECK (
    us_stocks + international_stocks + bonds + cash + real_estate
    + commodities + crypto + other = 100)
);
CREATE UNIQUE INDEX target_mixes_one_per_scope
  ON target_mixes ((COALESCE(account_id::text, investment_group, 'all')));
"""

DOWNGRADE_DDL = "DROP TABLE target_mixes;"


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
