"""Reconciliation is one entry to the bank's figure (DESIGN decision 215).

A reconciliation is now a plain record of one reconcile: the date, the basis,
the bank's figure, the difference it posted, its transaction and the review
acceptance. Nothing re-checks it, and the same date may be reconciled again
(the second reconcile posts whatever difference remains).

- ``account_reconciliations_one_per_date`` (UNIQUE ``(account_id, as_of)``) is
  dropped: two records on one date are fine. It was the only index leading
  with ``account_id``, so ``account_reconciliations_account_id`` takes its
  place for the reads by account (the account lists' "last reconciled", an
  asset's "last valued", the account delete's foreign-key check).
- ``accounts.reconciled_through`` is dropped, and with it the CHECK
  ``accounts_virtual_reconciled_null``. "Last reconciled" is read from the
  records (the newest date among those that still stand); on every account
  it equals the old marker, which only ever moved forward to the newest
  record, until a person voids a reconciliation's adjustment.
- The event type ``account.reconciliation_withdrawn`` is removed from every
  webhook subscription's ``event_types`` (the host command that emitted it is
  gone). An OpenClaw subscription is checked against the registry on every
  edit, so a stored name the registry no longer has would refuse every edit
  of it. A subscription that named only that event is left with none: it
  receives nothing, as it would have, and an edit must name its events.

No posting is written: every balance reads exactly as before.

The downgrade re-adds the column (each account's newest record, the old
marker's rule), its CHECK and the unique constraint, and drops the index. It
refuses while two records share an account and a date. Any repeat of a date
after this upgrade (an agent's retry, a value set twice in a day) creates
one, and no command deletes a record, so after the first such repeat the
downgrade is one-way in practice: an operator would have to delete the extra
records by hand in SQL (keeping the one whose adjustment, if any, should
stand) before downgrading. The webhook event name is not put back.

Revision ID: 0102
Revises: 0097
Create Date: 2026-12-05

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0102"
down_revision: str | None = "0097"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE account_reconciliations
  DROP CONSTRAINT account_reconciliations_one_per_date;
CREATE INDEX account_reconciliations_account_id ON account_reconciliations (account_id);
ALTER TABLE accounts DROP CONSTRAINT accounts_virtual_reconciled_null;
ALTER TABLE accounts DROP COLUMN reconciled_through;
UPDATE webhook_subscriptions
   SET event_types = array_remove(event_types, 'account.reconciliation_withdrawn')
 WHERE 'account.reconciliation_withdrawn' = ANY (event_types);
"""

DOWNGRADE_DDL = """
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM account_reconciliations
    GROUP BY account_id, as_of HAVING count(*) > 1
  ) THEN
    RAISE EXCEPTION 'account_reconciliations holds two or more records for one account and '
      'date (a date reconciled again after 0102); the older code allows one per date. '
      'Delete the extra records by hand, keeping the one whose adjustment should stand, '
      'before downgrading past 0102';
  END IF;
END $$;
ALTER TABLE accounts ADD COLUMN reconciled_through DATE;
UPDATE accounts a
   SET reconciled_through = r.as_of
  FROM (SELECT account_id, max(as_of) AS as_of
          FROM account_reconciliations GROUP BY account_id) r
 WHERE r.account_id = a.id;
ALTER TABLE accounts
  ADD CONSTRAINT accounts_virtual_reconciled_null
  CHECK (NOT is_virtual OR reconciled_through IS NULL);
DROP INDEX account_reconciliations_account_id;
ALTER TABLE account_reconciliations
  ADD CONSTRAINT account_reconciliations_one_per_date UNIQUE (account_id, as_of);
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
