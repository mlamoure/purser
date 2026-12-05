"""One amount option decides whether a bill matches on its own (DESIGN decision 197).

- ``schedules.amount_match`` is the one option for both kinds; a fixed amount
  starts at ``exact``, an estimated one (and a card payment sized from its
  statement) at ``any``. A schedule stored on ``exact`` becomes ``any`` once:
  an estimated or statement-sized one (its estimate settles on its own), and
  a fixed one whose ``on_price_change`` was ``ignore`` (it settled a changed
  amount silently, which is what ``any`` is). Every other fixed schedule keeps
  its stored option (``alert`` and ``ask`` become a plain ``exact``).
- ``schedules.on_price_change`` is dropped.
- The suggestions of kind ``price_change`` (open cards and their dismissals)
  are deleted, and the kind leaves ``suggestions_kind_check``.
- The ``app_settings`` rows ``price_change_min_amount``,
  ``price_change_min_percent``, ``price_change_confirm_after`` and
  ``price_change_default`` are deleted; nothing reads them.

DESIGN.md section 3 is updated in the same PR.

The downgrade adds ``on_price_change`` back at ``alert`` for every schedule
and the kind back to the CHECK. It cannot bring back what the upgrade deleted
or overwrote: each schedule's old ``on_price_change``, the schedules it moved
from ``exact`` to ``any``, the deleted ``price_change`` cards and dismissals,
and the removed settings' values (their defaults apply).

Revision ID: 0097
Revises: 0096
Create Date: 2026-12-05

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0097"
down_revision: str | None = "0096"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
UPDATE schedules
   SET amount_match = 'any', within_amount = NULL, within_percent = NULL
 WHERE amount_match = 'exact'
   AND (amount_type = 'estimated'
        OR payment_amount IN ('statement_balance', 'minimum_due', 'current_balance')
        OR on_price_change = 'ignore');
ALTER TABLE schedules
  DROP CONSTRAINT IF EXISTS schedules_on_price_change_check,
  DROP COLUMN on_price_change;
DELETE FROM suggestions WHERE kind = 'price_change';
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule', 'sign_change', 'split_backing'));
DELETE FROM app_settings
 WHERE key IN ('price_change_min_amount', 'price_change_min_percent',
               'price_change_confirm_after', 'price_change_default');
"""

DOWNGRADE_DDL = """
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule', 'price_change', 'sign_change', 'split_backing'));
ALTER TABLE schedules
  ADD COLUMN on_price_change TEXT NOT NULL DEFAULT 'alert',
  ADD CONSTRAINT schedules_on_price_change_check
    CHECK (on_price_change IN ('alert', 'ask', 'ignore'));
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
