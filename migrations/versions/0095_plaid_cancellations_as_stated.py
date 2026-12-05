"""Plaid: a cancellation is recorded as Plaid states it (issue #688, decision 193).

A ``cancel`` investment transaction is now a share movement like any other:
the quantity Plaid states and ``cancels_ref``, Plaid's id of the row it
cancels, which a reader finds by its identity on the same account. Nothing
is held for review, so this drops ``share_movement_resolutions`` and, on
``share_movements``, ``review``, ``cancels_id``, the constraint and the
indexes that went with them, and adds ``cancels_ref``. Plaid was never
released (it ships switched off), so nothing is converted: a cancellation
recorded before keeps no link. DESIGN section 3.1 is updated in the same PR.

The downgrade adds the columns and the table back, empty: review flags,
resolutions and their notes do not come back. It refuses while a
cancellation is stored (its old shape needs a link or the review flag).

Revision ID: 0095
Revises: 0094
Create Date: 2026-12-04

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0095"
down_revision: str | None = "0094"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
DROP TABLE share_movement_resolutions;
DROP INDEX share_movements_review;
DROP INDEX share_movements_cancelled_once;
ALTER TABLE share_movements DROP CONSTRAINT share_movements_cancel_shape;
ALTER TABLE share_movements DROP COLUMN review;
ALTER TABLE share_movements DROP COLUMN cancels_id;
ALTER TABLE share_movements ADD COLUMN cancels_ref TEXT;
"""

DOWNGRADE_DDL = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM share_movements WHERE kind = 'cancel') THEN
    RAISE EXCEPTION 'a cancellation is stored; a downgrade below 0095 cannot give it '
      'its old shape (restore a pre-0095 backup instead)';
  END IF;
END $$;
ALTER TABLE share_movements DROP COLUMN cancels_ref;
ALTER TABLE share_movements ADD COLUMN cancels_id UUID REFERENCES share_movements(id);
ALTER TABLE share_movements ADD COLUMN review TEXT CHECK (review IN
  ('type_missing', 'type_unknown', 'no_security', 'unresolved_cancel', 'amount_sign'));
ALTER TABLE share_movements ADD CONSTRAINT share_movements_cancel_shape CHECK (
  (kind = 'cancel') = (cancels_id IS NOT NULL OR review IS NOT DISTINCT FROM 'unresolved_cancel')
  AND (review IS DISTINCT FROM 'unresolved_cancel'
       OR (kind = 'cancel' AND cancels_id IS NULL AND quantity = 0)));
CREATE UNIQUE INDEX share_movements_cancelled_once
  ON share_movements (cancels_id) WHERE cancels_id IS NOT NULL;
CREATE INDEX share_movements_review ON share_movements (account_id)
  WHERE review IS NOT NULL;
CREATE TABLE share_movement_resolutions (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  movement_id    UUID NOT NULL REFERENCES share_movements(id) ON DELETE CASCADE,
  action         TEXT NOT NULL CHECK (action IN ('cancels', 'cash_only', 'acknowledged')),
  cancels_id     UUID REFERENCES share_movements(id) ON DELETE CASCADE,
  supersedes_id  UUID UNIQUE REFERENCES share_movement_resolutions(id) ON DELETE CASCADE,
  note_enc       BYTEA,
  actor_token_id UUID REFERENCES api_tokens(id) ON DELETE SET NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT share_movement_resolutions_cancels
    CHECK ((action = 'cancels') = (cancels_id IS NOT NULL)),
  CONSTRAINT share_movement_resolutions_not_itself CHECK (supersedes_id IS DISTINCT FROM id)
);
CREATE UNIQUE INDEX share_movement_resolutions_first
  ON share_movement_resolutions (movement_id) WHERE supersedes_id IS NULL;
CREATE INDEX share_movement_resolutions_movement ON share_movement_resolutions (movement_id);
CREATE TRIGGER share_movement_resolutions_immutable
  BEFORE UPDATE ON share_movement_resolutions
  FOR EACH ROW EXECUTE FUNCTION share_movements_append_only();
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
