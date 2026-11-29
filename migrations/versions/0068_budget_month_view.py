"""The budget read view: readmodel.v1_budget_month (issue #706, decision 145).

One row per budget, budgeted category and month with the amount in effect,
so Grafana and direct-SQL readers can set a budget beside
``readmodel.v1_spending_by_category_month``. The amount follows
``purser.core.budgets`` exactly (DESIGN section 3.8, decision 143):

- a monthly line: the version in effect on the month's first day (the latest
  dated on or before it), its ``month_amounts`` element for that calendar
  month when one is set, else its ``amount``; none before the budget's
  ``starts_on``;
- a yearly line: the version in effect on January 1 of the month's year, its
  amount times the month's days over the year's days, rounded half to even
  to four places (exact integer arithmetic); from January 1 of the start's
  year, since a yearly line is judged on the whole calendar year;
- a version with no amount ends the line: no row.

In the one month a line can have both (a yearly line ended mid-year and a
monthly one begun later that year) the amount is their sum and ``period``
reads ``monthly``. Months run from January of the start's year through
December of the next calendar year after the ledger day (or of the start's
year when that is later). Same grant as the other readmodel views; DESIGN
section 3.1 is updated in the same PR. No stored row changes; the downgrade
drops the view.

Revision ID: 0068
Revises: 0067
Create Date: 2026-11-28

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0068"
down_revision: str | None = "0067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE VIEW readmodel.v1_budget_month AS
WITH months AS (
  SELECT b.id AS budget_id, b.name, b.is_active, b.starts_on, gs::date AS month
  FROM budgets b
  CROSS JOIN LATERAL generate_series(
    make_date(EXTRACT(YEAR FROM b.starts_on)::int, 1, 1),
    make_date(GREATEST(EXTRACT(YEAR FROM readmodel.ledger_today())::int + 1,
                       EXTRACT(YEAR FROM b.starts_on)::int), 12, 1),
    interval '1 month'
  ) gs
),
lines AS (
  SELECT DISTINCT budget_id, account_id FROM budget_lines
),
parts AS (
  SELECT
    m.budget_id, m.name, m.is_active, m.month, l.account_id,
    -- The monthly version in effect on the month's first day.
    CASE
      WHEN m.month >= m.starts_on AND mv.period = 'monthly' AND mv.amount IS NOT NULL
        THEN COALESCE(mv.month_amounts[EXTRACT(MONTH FROM m.month)::int], mv.amount)
    END AS monthly_amount,
    -- The yearly version in effect on January 1, times days(month) / days(year):
    -- q = floor(n / d), then half to even on the remainder (n, d integers).
    CASE
      WHEN yv.period = 'yearly' AND yv.amount IS NOT NULL THEN (
        SELECT (y.q + CASE
                  WHEN 2 * (y.n - y.q * y.d) > y.d THEN 1
                  WHEN 2 * (y.n - y.q * y.d) < y.d THEN 0
                  WHEN mod(y.q, 2) = 0 THEN 0
                  ELSE 1
                END) / 10000
        FROM (
          SELECT f.n, f.d, div(f.n, f.d) AS q
          FROM (
            SELECT yv.amount * 10000
                     * ((m.month + interval '1 month')::date - m.month) AS n,
                   (make_date(EXTRACT(YEAR FROM m.month)::int + 1, 1, 1)
                     - make_date(EXTRACT(YEAR FROM m.month)::int, 1, 1))::numeric AS d
          ) f
        ) y
      )
    END AS yearly_amount
  FROM months m
  JOIN lines l ON l.budget_id = m.budget_id
  LEFT JOIN LATERAL (
    SELECT v.period, v.amount, v.month_amounts
    FROM budget_lines v
    WHERE v.budget_id = m.budget_id AND v.account_id = l.account_id
      AND v.effective_from <= m.month
    ORDER BY v.effective_from DESC
    LIMIT 1
  ) mv ON true
  LEFT JOIN LATERAL (
    SELECT v.period, v.amount
    FROM budget_lines v
    WHERE v.budget_id = m.budget_id AND v.account_id = l.account_id
      AND v.effective_from <= make_date(EXTRACT(YEAR FROM m.month)::int, 1, 1)
    ORDER BY v.effective_from DESC
    LIMIT 1
  ) yv ON true
)
SELECT
  p.budget_id,
  p.name AS budget_name,
  p.is_active,
  to_char(p.month, 'YYYY-MM') AS month,
  a.path::text AS category_path,
  CASE WHEN a.type = 'category_income' THEN 'income' ELSE 'expense' END AS kind,
  CASE WHEN p.monthly_amount IS NOT NULL THEN 'monthly' ELSE 'yearly' END AS period,
  (COALESCE(p.monthly_amount, 0) + COALESCE(p.yearly_amount, 0))::numeric(20,4) AS amount
FROM parts p
JOIN accounts a ON a.id = p.account_id
WHERE p.monthly_amount IS NOT NULL OR p.yearly_amount IS NOT NULL;

GRANT SELECT ON readmodel.v1_budget_month TO purser_read;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute("DROP VIEW readmodel.v1_budget_month")
