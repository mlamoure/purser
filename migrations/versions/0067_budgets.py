"""Tracking budgets (issue #706, DESIGN §3.8, decision 143).

- ``budgets``: a named set of targets. At most one is active (partial unique
  index ``budgets_one_active``); an archived budget is never active (CHECK);
  names are unique among unarchived budgets regardless of case.
  ``starts_on`` is the first day of a month: monthly lines have no budget
  before it.
- ``budget_lines``: effective-dated versions of a target on one category, so
  an edit never rewrites a past period. Unique per (budget, category,
  effective_from); a monthly version is dated the first of a month, a yearly
  one January 1. ``amount`` NULL ends the line from ``effective_from``;
  ``month_amounts`` holds twelve per-calendar-month amounts (monthly versions
  with an amount only), a NULL element falling back to ``amount``.

Self-contained: it adds two tables and touches nothing else, so it can be
renumbered at merge without other changes.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0067
Revises: 0066
Create Date: 2026-11-28

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0067"
down_revision: str | None = "0066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE budgets (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name           TEXT NOT NULL,
  notes          TEXT,
  starts_on      DATE NOT NULL,
  is_active      BOOLEAN NOT NULL DEFAULT false,
  archived_at    TIMESTAMPTZ,
  copied_from_id UUID REFERENCES budgets(id) ON DELETE SET NULL,
  created_by     UUID REFERENCES api_tokens(id),
  updated_by     UUID REFERENCES api_tokens(id),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT budgets_name_not_blank CHECK (btrim(name) <> ''),
  CONSTRAINT budgets_starts_on_month CHECK (EXTRACT(DAY FROM starts_on) = 1),
  CONSTRAINT budgets_archived_inactive CHECK (archived_at IS NULL OR NOT is_active)
);
CREATE UNIQUE INDEX budgets_one_active ON budgets ((true)) WHERE is_active;
CREATE UNIQUE INDEX budgets_name_lower_key ON budgets (lower(name)) WHERE archived_at IS NULL;

CREATE TABLE budget_lines (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  budget_id      UUID NOT NULL REFERENCES budgets(id) ON DELETE CASCADE,
  account_id     UUID NOT NULL REFERENCES accounts(id),
  effective_from DATE NOT NULL,
  period         TEXT NOT NULL,
  amount         NUMERIC(20,4),
  month_amounts  NUMERIC(20,4)[],
  created_by     UUID REFERENCES api_tokens(id),
  updated_by     UUID REFERENCES api_tokens(id),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT budget_lines_version_uniq UNIQUE (budget_id, account_id, effective_from),
  CONSTRAINT budget_lines_period_values CHECK (period IN ('monthly', 'yearly')),
  CONSTRAINT budget_lines_effective_month CHECK (EXTRACT(DAY FROM effective_from) = 1),
  CONSTRAINT budget_lines_yearly_january
    CHECK (period = 'monthly' OR EXTRACT(MONTH FROM effective_from) = 1),
  CONSTRAINT budget_lines_amount_nonnegative CHECK (amount IS NULL OR amount >= 0),
  CONSTRAINT budget_lines_month_amounts_shape CHECK (
    month_amounts IS NULL
    OR (period = 'monthly' AND amount IS NOT NULL
        AND array_ndims(month_amounts) = 1
        AND array_lower(month_amounts, 1) = 1
        AND cardinality(month_amounts) = 12)),
  CONSTRAINT budget_lines_month_amounts_nonnegative
    CHECK (month_amounts IS NULL OR 0 <= ALL (month_amounts))
);
-- The category "in use" check and per-category reads.
CREATE INDEX budget_lines_account ON budget_lines (account_id);
"""

DOWNGRADE_DDL = """
DROP TABLE budget_lines;
DROP TABLE budgets;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
