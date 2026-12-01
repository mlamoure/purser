"""A buy may link the lot a capture already holds; a lot's plan may be set
once (issue #639, decision 167).

- ``position_events.links_lot_id``: a ``buy`` that is the purchase of a lot
  the position already holds (adopted from a capture) names that lot instead
  of opening a second one. Set at insert like every column (the table stays
  append-only), on a buy that is not a reversal only
  (``position_events_link_is_buy``); a reversal releases the link by
  reversing the buy. One live link per lot is checked by the service under
  the account lock, because "live" depends on a later reversal row.
- ``lots_guard``: ``plan_bidx`` leaves the immutable identity columns and may
  be set ONCE from NULL, as the reference already may. A capture that matches
  a buy's plan-less lot gives it the broker's plan label; the
  (acquired_on, plan, ordinal) slot is guarded by ``lots_natural_uniq`` and
  checked by the planner first. ``lots_plan_pair`` keeps ``plan_enc`` with it.

The downgrade refuses while any event links a lot: dropping the column would
lose which lot the purchase is, and a linked buy dated on its capture's day
would then be ordered after the recount and counted twice (restore a
pre-0079 backup instead). A plan set after insert needs no refusal: the
older trigger only stops later changes, and the row it left is valid there.

DESIGN.md sections 3.1, 8, 10 and 12 are updated in the same PR.

Revision ID: 0079
Revises: 0078
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0079"
down_revision: str | None = "0078"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GUARD_HEAD = """
CREATE OR REPLACE FUNCTION lots_guard() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'lots are never deleted; void the lot instead';
  END IF;
  IF NEW.position_id IS DISTINCT FROM OLD.position_id
     OR NEW.acquired_on IS DISTINCT FROM OLD.acquired_on
     OR NEW.effective_on IS DISTINCT FROM OLD.effective_on
     OR NEW.quantity IS DISTINCT FROM OLD.quantity
     OR NEW.acquisition IS DISTINCT FROM OLD.acquisition
"""

_GUARD_TAIL = """
     OR NEW.ordinal IS DISTINCT FROM OLD.ordinal
     OR NEW.opened_by_event_id IS DISTINCT FROM OLD.opened_by_event_id
     OR NEW.capture_id IS DISTINCT FROM OLD.capture_id
     OR NEW.origin IS DISTINCT FROM OLD.origin
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'a lot''s identity and quantity are immutable; void it and record it again';
  END IF;
  IF OLD.external_ref_bidx IS NOT NULL
     AND NEW.external_ref_bidx IS DISTINCT FROM OLD.external_ref_bidx THEN
    RAISE EXCEPTION 'a lot''s reference is set once';
  END IF;
{plan_rule}
  IF OLD.voided_at IS NOT NULL AND (
       NEW.voided_at IS DISTINCT FROM OLD.voided_at
       OR NEW.basis_per_share IS DISTINCT FROM OLD.basis_per_share
       OR NEW.cost_basis IS DISTINCT FROM OLD.cost_basis{voided_plan}) THEN
    RAISE EXCEPTION 'a voided lot is read-only';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;
"""

_PLAN_ONCE = """
  IF OLD.plan_bidx IS NOT NULL AND NEW.plan_bidx IS DISTINCT FROM OLD.plan_bidx THEN
    RAISE EXCEPTION 'a lot''s plan is set once';
  END IF;"""

UPGRADE_DDL = (
    """
ALTER TABLE position_events ADD COLUMN links_lot_id UUID REFERENCES lots(id);
ALTER TABLE position_events
  ADD CONSTRAINT position_events_link_is_buy
  CHECK (links_lot_id IS NULL OR (kind = 'buy' AND reverses_id IS NULL));
CREATE INDEX position_events_links_lot
  ON position_events (links_lot_id) WHERE links_lot_id IS NOT NULL;
"""
    + _GUARD_HEAD
    + _GUARD_TAIL.format(
        plan_rule=_PLAN_ONCE, voided_plan="\n       OR NEW.plan_bidx IS DISTINCT FROM OLD.plan_bidx"
    )
)

DOWNGRADE_DDL = (
    """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM position_events WHERE links_lot_id IS NOT NULL) THEN
    RAISE EXCEPTION 'buy events link lots; a downgrade below 0079 would lose those links '
      '(restore a pre-0079 backup instead)';
  END IF;
END $$;
DROP INDEX IF EXISTS position_events_links_lot;
ALTER TABLE position_events DROP CONSTRAINT IF EXISTS position_events_link_is_buy;
ALTER TABLE position_events DROP COLUMN links_lot_id;
"""
    + _GUARD_HEAD
    + "     OR NEW.plan_bidx IS DISTINCT FROM OLD.plan_bidx"
    + _GUARD_TAIL.format(plan_rule="", voided_plan="")
)


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
