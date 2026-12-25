"""A void records no reason (issue #1574, decision 427).

Drops ``reason``, ``duplicate_of`` and ``duplicate_of_hash`` from
``transaction_voids``, with the two checks that read ``reason`` (Postgres
drops a check with its column). Every void stays as it is, live or restored,
with its note; the reason a past void was given stays in ``audit_log``.

The downgrade brings the columns back empty. The older schema wants a reason
on every posted void, so each gets ``information_only``, the one reason that
needs neither a note nor another row.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0144
Revises: 0143
Create Date: 2026-12-24

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0144"
down_revision: str | None = "0143"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
ALTER TABLE transaction_voids
  DROP COLUMN reason,
  DROP COLUMN duplicate_of,
  DROP COLUMN duplicate_of_hash;
"""
    )


def downgrade() -> None:
    op.execute(
        """
ALTER TABLE transaction_voids
  ADD COLUMN reason TEXT CHECK (reason IN ('duplicate', 'information_only', 'other')),
  ADD COLUMN duplicate_of UUID REFERENCES transactions(id),
  ADD COLUMN duplicate_of_hash TEXT;
UPDATE transaction_voids SET reason = 'information_only' WHERE prior_status = 'posted';
ALTER TABLE transaction_voids
  ADD CONSTRAINT transaction_voids_posted_reason
    CHECK (prior_status = 'pending' OR reason IS NOT NULL),
  ADD CONSTRAINT transaction_voids_other_note
    CHECK (reason IS DISTINCT FROM 'other' OR note_enc IS NOT NULL);
"""
    )
