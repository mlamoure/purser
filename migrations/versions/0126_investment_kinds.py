"""Investment account kind, group and tax type; award and lot names a person
set (issue #1343, decisions 336 and 337).

- ``accounts.investment_kind`` / ``investment_group`` / ``tax_treatment``:
  set on every brokerage account and on nothing else
  (``accounts_investment_brokerage``). Existing brokerage accounts start as
  brokerage / brokerage / taxable; the person or their agent sets the kind.
- ``awards.plan_set_by_person`` / ``lots.plan_set_by_person``: the name was
  set through the API (``PATCH /awards/{id}``, ``PATCH /lots/{id}``), so a
  later capture keeps it.
- ``lots_plan_pair`` is dropped: a lot's capture identity stays
  ``plan_bidx`` (set once, 0079), and the label a person sets is ``plan_enc``
  alone, so either may be set without the other.

The downgrade refuses while any lot's label and identity disagree in a way
the restored pair constraint would reject (restore a pre-0126 backup
instead).

DESIGN.md sections 3.1, 8 and 12 are updated in the same PR.

Revision ID: 0126
Revises: 0125
Create Date: 2026-12-13

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0126"
down_revision: str | None = "0125"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE accounts
  ADD COLUMN investment_kind TEXT,
  ADD COLUMN investment_group TEXT,
  ADD COLUMN tax_treatment TEXT;
UPDATE accounts
   SET investment_kind = 'brokerage', investment_group = 'brokerage', tax_treatment = 'taxable'
 WHERE type = 'brokerage';
ALTER TABLE accounts
  ADD CONSTRAINT accounts_investment_kind_values CHECK (investment_kind IN (
    'brokerage', 'stock_plan', 'traditional_ira', 'roth_ira', '401k', 'roth_401k', 'hsa',
    '529', 'other')),
  ADD CONSTRAINT accounts_investment_group_values
    CHECK (investment_group IN ('brokerage', 'retirement', 'other')),
  ADD CONSTRAINT accounts_tax_treatment_values
    CHECK (tax_treatment IN ('taxable', 'tax_deferred', 'tax_free')),
  ADD CONSTRAINT accounts_investment_brokerage CHECK (
    (type = 'brokerage') = (investment_kind IS NOT NULL)
    AND (type = 'brokerage') = (investment_group IS NOT NULL)
    AND (type = 'brokerage') = (tax_treatment IS NOT NULL));
ALTER TABLE awards ADD COLUMN plan_set_by_person BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE lots ADD COLUMN plan_set_by_person BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE lots DROP CONSTRAINT lots_plan_pair;
"""

DOWNGRADE_DDL = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM lots WHERE (plan_enc IS NULL) <> (plan_bidx IS NULL)) THEN
    RAISE EXCEPTION 'lots carry a name a person set apart from their capture identity; a '
      'downgrade below 0126 cannot keep both (restore a pre-0126 backup instead)';
  END IF;
END $$;
ALTER TABLE lots ADD CONSTRAINT lots_plan_pair CHECK ((plan_enc IS NULL) = (plan_bidx IS NULL));
ALTER TABLE lots DROP COLUMN plan_set_by_person;
ALTER TABLE awards DROP COLUMN plan_set_by_person;
ALTER TABLE accounts
  DROP CONSTRAINT accounts_investment_brokerage,
  DROP CONSTRAINT accounts_tax_treatment_values,
  DROP CONSTRAINT accounts_investment_group_values,
  DROP CONSTRAINT accounts_investment_kind_values,
  DROP COLUMN tax_treatment,
  DROP COLUMN investment_group,
  DROP COLUMN investment_kind;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
