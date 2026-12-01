"""Balance adjustments are never spending: the read model's spending view
leaves them out (issue #983, DESIGN decision 182).

The balance-adjustments category, ``expenses.reconciliation_adjustments``,
holds the difference a reconcile posts (decision 61) and the lines a file
import's request names balance-only (a loan's first balance and payoff, a
reconcile plug, a cash plug). It corrects the record of a balance, so every
report of spending leaves its subtree out; ``readmodel.v1_spending_by_
category_month`` (Grafana and SQL readers) does the same. Its rows stay in
the ledger and in ``readmodel.v2_transactions_flat``, each on its date.

No table changes. DESIGN.md section 3 is updated in the same PR.

Downgrade restores the view as 0004 created it, the category counted again.

Revision ID: 0086
Revises: 0085
Create Date: 2026-11-30

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0086"
down_revision: str | None = "0085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VIEW = """
CREATE OR REPLACE VIEW readmodel.v1_spending_by_category_month AS
SELECT
  to_char(t.date, 'YYYY-MM') AS month,
  a.path::text AS category_path,
  SUM(p.amount) AS total,
  COUNT(DISTINCT t.id) AS transaction_count
FROM postings p
JOIN accounts a ON a.id = p.account_id
JOIN transactions t ON t.id = p.transaction_id
WHERE a.is_virtual
  AND a.type = 'category_expense'
  AND t.status IN ('pending', 'posted'){extra}
GROUP BY 1, 2;
"""

UPGRADE_DDL = _VIEW.format(
    extra="\n  AND NOT (a.path <@ CAST('expenses.reconciliation_adjustments' AS ltree))"
)
DOWNGRADE_DDL = _VIEW.format(extra="")


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
