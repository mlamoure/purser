"""Plaid: one starting balance when an account's history lands (issue #688, decision 194).

A feed-holdings brokerage account's investment history now lands at once,
with one ``account_starting_balances`` row (decision 123) set on the broker's
trusted cash, or on Purser's own cash when there is none; its rows never
wait. The separate ``brokerage_opening_cash`` table goes. Plaid was never
released (it ships switched off), so nothing is converted: an opening cash
recorded before keeps its ledger entry and stops being kept in step. DESIGN
section 3.1 is updated in the same PR.

The downgrade creates the table again, empty; the opening cash it held does
not come back.

Revision ID: 0096
Revises: 0095
Create Date: 2026-12-04

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0096"
down_revision: str | None = "0095"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
DROP TABLE brokerage_opening_cash;
"""

DOWNGRADE_DDL = """
CREATE TABLE brokerage_opening_cash (
  account_id     UUID PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  transaction_id UUID REFERENCES transactions(id) ON DELETE SET NULL,
  raw_fetch_id   UUID NOT NULL REFERENCES raw_fetches(id),
  anchor         TEXT NOT NULL CHECK (anchor IN ('broker', 'ledger')),
  balance_date   DATE NOT NULL,
  reported       NUMERIC(20,4),
  holdings_value NUMERIC(20,4),
  target_cash    NUMERIC(20,4) NOT NULL,
  amount         NUMERIC(20,4) NOT NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT brokerage_opening_cash_target CHECK (
    (anchor = 'broker' AND target_cash = reported - holdings_value)
    OR (anchor = 'ledger' AND reported IS NULL AND holdings_value IS NULL))
);
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
