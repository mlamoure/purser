"""Closed lots: dispositions a capture owns (#1324, decision 366).

A broker's closed-lot report records a sale on an account whose holdings
come from the feed (decision 328). Each closed row becomes a
``lot_dispositions`` row owned by its capture (``capture_id``) instead of an
event: it draws on a lot Purser held at the sale, or stands with no lot,
carrying its own ``acquired_on``. ``occurrence`` tells identical sales apart
(the same acquisition day, sale day and shares), ``wash_sale_adjustment`` is
the broker's disallowed loss (shown, never applied), and ``voided_at`` undoes
one. 0046's CHECK that a row with no lot carries no cost, gain or term binds
event rows only. The append-only trigger keeps its name
(``lot_dispositions_immutable``; ``admin/account_delete.py`` disables it by
name): only its function changes, to let a capture row be voided once.
``raw_fetches.source`` takes ``lot_csv`` (a lot CSV file, archived raw-first).
The downgrade refuses while any capture row or lot CSV archive exists.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0130"
down_revision: str | None = "0129"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SOURCES = "'simplefin', 'plaid', 'qif', 'csv', 'capture', 'quicken'"

UPGRADE = f"""
ALTER TABLE lot_dispositions
  ALTER COLUMN event_id DROP NOT NULL,
  ADD COLUMN capture_id UUID REFERENCES holdings_captures(id),
  ADD COLUMN acquired_on DATE,
  ADD COLUMN occurrence INTEGER,
  ADD COLUMN wash_sale_adjustment NUMERIC(20,4),
  ADD COLUMN voided_at TIMESTAMPTZ,
  DROP CONSTRAINT lot_dispositions_unallocated_shape,
  ADD CONSTRAINT lot_dispositions_unallocated_shape
    CHECK (capture_id IS NOT NULL OR lot_id IS NOT NULL
           OR (cost_basis IS NULL AND realized_gain IS NULL AND term IS NULL)),
  ADD CONSTRAINT lot_dispositions_one_origin
    CHECK ((event_id IS NULL) <> (capture_id IS NULL)),
  ADD CONSTRAINT lot_dispositions_capture_shape
    CHECK (CASE WHEN capture_id IS NOT NULL
                THEN acquired_on IS NOT NULL AND occurrence >= 1 AND method = 'specific'
                ELSE acquired_on IS NULL AND occurrence IS NULL
                     AND wash_sale_adjustment IS NULL AND voided_at IS NULL END);
CREATE UNIQUE INDEX lot_dispositions_closed_once
  ON lot_dispositions (position_id, acquired_on, disposed_on, quantity, occurrence)
  WHERE capture_id IS NOT NULL AND voided_at IS NULL;

CREATE OR REPLACE FUNCTION lot_dispositions_append_only() RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.capture_id IS NOT NULL AND OLD.voided_at IS NULL
     AND NEW.voided_at IS NOT NULL
     AND (to_jsonb(NEW) - 'voided_at') = (to_jsonb(OLD) - 'voided_at') THEN
    RETURN NEW;  -- a closed lot voided, once
  END IF;
  RAISE EXCEPTION 'lot dispositions are append-only; reverse the event, or void a closed lot';
END $$ LANGUAGE plpgsql;

ALTER TABLE raw_fetches DROP CONSTRAINT IF EXISTS raw_fetches_source_check;
ALTER TABLE raw_fetches ADD CONSTRAINT raw_fetches_source_check
  CHECK (source IN ({SOURCES}, 'lot_csv'));
"""

DOWNGRADE = f"""
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM lot_dispositions WHERE capture_id IS NOT NULL)
     OR EXISTS (SELECT 1 FROM raw_fetches WHERE source = 'lot_csv') THEN
    RAISE EXCEPTION 'closed lots or lot CSV archives exist; a downgrade below 0130 would '
      'destroy them (restore a pre-0130 backup instead)';
  END IF;
END $$;
ALTER TABLE raw_fetches DROP CONSTRAINT IF EXISTS raw_fetches_source_check;
ALTER TABLE raw_fetches ADD CONSTRAINT raw_fetches_source_check CHECK (source IN ({SOURCES}));
CREATE OR REPLACE FUNCTION lot_dispositions_append_only() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'lot dispositions are append-only; reverse the event instead';
END $$ LANGUAGE plpgsql;
DROP INDEX lot_dispositions_closed_once;
ALTER TABLE lot_dispositions
  DROP CONSTRAINT lot_dispositions_capture_shape,
  DROP CONSTRAINT lot_dispositions_one_origin,
  DROP CONSTRAINT lot_dispositions_unallocated_shape,
  ADD CONSTRAINT lot_dispositions_unallocated_shape
    CHECK (lot_id IS NOT NULL OR (cost_basis IS NULL AND realized_gain IS NULL AND term IS NULL)),
  DROP COLUMN voided_at,
  DROP COLUMN wash_sale_adjustment,
  DROP COLUMN occurrence,
  DROP COLUMN acquired_on,
  DROP COLUMN capture_id,
  ALTER COLUMN event_id SET NOT NULL;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
