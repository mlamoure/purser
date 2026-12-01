"""A later bank row backs a split's unbacked [Account] line (issue #627,
DESIGN decision 180, amending 118).

- ``suggestions.kind`` gains ``split_backing``: a bank row (or one day's rows
  from one fetch) that may be the other side of a split's unbacked
  ``[Account]`` line. Accept attaches it; reject is remembered.
- ``suggestions.source`` gains ``automatic``: the record of an automatic
  attach at import (an exact, unique match), written already accepted, so a
  detach can be remembered and the attach is listed under Done for you.

No ``transactions`` change: attaching uses the existing void-with-lineage
(``superseded_by``), and the split's events carry the prior statuses.

The downgrade refuses while a ``split_backing`` card exists, and says what a
downgrade loses. The cards are the only record of which rows a person
detached or rejected (the older code would attach or offer nothing, but a
later upgrade would offer them again). Rows already attached STAY attached:
they keep backing their lines on the older code, which counts them as rows
named when splitting. The older code does not read
``transaction.split_backing_added``, so un-splitting such a split there
restores an attached pending row as posted. To downgrade anyway: detach any
attached pending row first (Undo on its card, or a re-split that leaves it
out), then ``DELETE FROM suggestions WHERE kind = 'split_backing'`` and run the
downgrade again.

The CHECKs are rewritten whole: the lists are 0078's (``sign_change``, #801)
and 0058's sources, plus this migration's values, and
``tests/test_migration_split_backing.py`` checks that every kind and source
valid before stays valid after the upgrade and the downgrade.

DESIGN.md section 3 is updated in the same PR.

Revision ID: 0085
Revises: 0084
Create Date: 2026-11-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0085"
down_revision: str | None = "0084"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule', 'price_change', 'sign_change', 'split_backing'));
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_source_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_source_check
  CHECK (source IN ('detected', 'agent', 'account_added', 'confirm', 'mark', 'automatic'));
"""

DOWNGRADE_DDL = """
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_source_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_source_check
  CHECK (source IN ('detected', 'agent', 'account_added', 'confirm', 'mark'));
ALTER TABLE suggestions DROP CONSTRAINT IF EXISTS suggestions_kind_check;
ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
  CHECK (kind IN ('schedule', 'transfer_link', 'match', 'transfer_pair', 'split',
                  'trade_rule', 'price_change', 'sign_change'));
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    held = op.get_bind().execute(
        sa.text("SELECT COUNT(*) FROM suggestions WHERE kind = 'split_backing'")
    )
    if int(held.scalar_one()):
        raise RuntimeError(
            "split_backing suggestions exist: they remember which bank rows were attached to, "
            "detached from or rejected for split lines (#627), and downgrading past 0085 "
            "forgets that. Rows attached to split lines stay attached on the older code, which "
            "does not read transaction.split_backing_added: un-splitting such a split there "
            "restores an attached pending row as posted. To downgrade anyway, detach any "
            "attached pending row first (Undo on its card, or a re-split that leaves it out), "
            "then run DELETE FROM suggestions WHERE kind = 'split_backing'; and run the "
            "downgrade again."
        )
    op.execute(DOWNGRADE_DDL)
