"""The AI categorization ask record (issue #776, decision 161).

``ai_category_asks`` holds one row per answer the AI provider gave about one
transaction's category. The automatic categorization pass reads it two ways:

- a row already asked with the current provider and model is not sent again
  (``ai_category_asks_transaction``), so a row the model could not place is
  paid for once, not on every sync;
- the ``auto`` rows of a ledger day are that day's count against the new
  ``ai_daily_limit`` setting (``ai_category_asks_auto_day``).

A request a person makes for chosen rows (``POST /categorize/ask``) is
recorded with ``trigger = 'request'`` and is not counted against the limit. A
provider failure (transport, timeout, a non-200 answer) is not an answer and
writes no row. The table stores no payee, description or amount: only the
transaction, the provider and model, the outcome, and the offered entry the
model chose with its confidence.

The table starts empty: rows asked before this revision are asked once more,
within the daily limit. An ask goes with its transaction (``ON DELETE
CASCADE``), as the guarded account delete expects. DESIGN section 3 is
updated in the same PR.

Revision ID: 0075
Revises: 0074
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0075"
down_revision: str | None = "0074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE ai_category_asks (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  transaction_id UUID NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
  asked_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  ledger_day     DATE NOT NULL,
  provider       TEXT NOT NULL,
  model          TEXT NOT NULL,
  trigger        TEXT NOT NULL CHECK (trigger IN ('auto', 'request')),
  outcome        TEXT NOT NULL
                 CHECK (outcome IN ('applied', 'unchanged', 'below_confidence',
                                    'no_answer', 'refused')),
  suggested_path TEXT,
  confidence     DOUBLE PRECISION,
  CONSTRAINT ai_category_asks_answer_shape
    CHECK ((suggested_path IS NULL) = (confidence IS NULL)
           AND (suggested_path IS NULL) = (outcome = 'no_answer'))
);
CREATE INDEX ai_category_asks_transaction
  ON ai_category_asks (transaction_id, provider, model);
CREATE INDEX ai_category_asks_auto_day
  ON ai_category_asks (ledger_day) WHERE trigger = 'auto';
"""

DOWNGRADE_DDL = """
DROP TABLE IF EXISTS ai_category_asks;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
