"""Plaid investment transactions: share movements and opening cash (issue #688 slice 2).

- ``share_movements``: the share movements a provider states (Plaid's
  investment transactions), APPEND-ONLY like ``position_events`` (a BEFORE
  UPDATE trigger refuses every edit). A cancellation is a new row naming the
  one it cancels (``cancels_id``), never an edit. ``identity_hash`` is the
  keyed hash of the provider's row id, UNIQUE, so a re-import adds nothing.
  They are not ``position_events``: those belong to accounts whose holdings
  are entered in Purser (decision 88).
- ``share_movement_resolutions``: a person's resolution of a movement held
  for review (an unresolved cancellation named or accepted as cash only, an
  adjustment acknowledged), append-only; a later one supersedes an earlier
  one (``supersedes_id``), the head of the chain is current. The note is
  Fernet ciphertext like every note a person writes.
- ``brokerage_opening_cash``: the cash a feed-holdings brokerage account held
  before its first delivered row, anchored on one day ``B``: the broker's
  cash that day (balance less holdings, agreeing with the provider's
  reported cash; ``anchor = 'broker'``) or, when no figure is trusted and the
  true-up is off, Purser's own cash that day before the rows landed
  (``anchor = 'ledger'``), less every row dated on or before ``B``. One
  system entry against ``equity.opening_balances``, re-derived (through the
  correction pair) whenever such a row arrives or goes, so no balance from
  ``B`` on ever moves.
- ``plaid_items.history_pull_until``: until when every sync asks for the
  whole 24-month window (seven days after linking or after an account of the
  Item is mapped); ``transactions_through``: when Purser last received a
  whole answer (NULL, so every existing link gets one full-window pull after
  this upgrade); ``history_partial_count`` / ``history_retry_after``: the
  back-off after answers that were not whole.
- A hand-tracked account a Plaid link already feeds takes Plaid's cash rows
  from the upgrade day on (``feed_start``). The downgrade does not reset the
  ``feed_start`` values the upgrade set: they are ordinary feed starts a
  person can move.

The downgrade refuses while a share movement or an opening cash exists.
DESIGN section 3.1 is updated in the same PR.

Revision ID: 0087
Revises: 0086
Create Date: 2026-11-30

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0087"
down_revision: str | None = "0086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE share_movements (
  id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  account_id       UUID NOT NULL REFERENCES accounts(id),
  kind             TEXT NOT NULL CHECK (kind IN
                   ('buy', 'sell', 'transfer_in', 'transfer_out', 'split', 'adjustment',
                    'cancel')),
  occurred_on      DATE NOT NULL,
  occurred_at      TIMESTAMPTZ,
  posted_on        DATE NOT NULL,
  symbol           TEXT NOT NULL,
  security_ref     TEXT,
  quantity         NUMERIC(20,6) NOT NULL,
  price            NUMERIC(20,6),
  amount           NUMERIC(20,4),
  fees             NUMERIC(20,4),
  currency         TEXT,
  provider_type    TEXT,
  provider_subtype TEXT,
  cash_identity    TEXT NOT NULL,
  cancels_id       UUID REFERENCES share_movements(id),
  review           TEXT CHECK (review IN
                   ('type_missing', 'type_unknown', 'no_security', 'unresolved_cancel',
                    'amount_sign')),
  source           TEXT NOT NULL CHECK (source IN ('plaid')),
  identity_hash    TEXT NOT NULL UNIQUE,
  raw_fetch_id     UUID NOT NULL REFERENCES raw_fetches(id),
  created_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT share_movements_sign CHECK (
    (kind IN ('buy', 'transfer_in') AND quantity > 0)
    OR (kind IN ('sell', 'transfer_out') AND quantity < 0)
    OR (kind IN ('split', 'adjustment') AND quantity <> 0)
    OR kind = 'cancel'),
  -- A resolved cancellation names its movement and takes back its quantity;
  -- an unresolved one names none and moves nothing.
  CONSTRAINT share_movements_cancel_shape CHECK (
    (kind = 'cancel') = (cancels_id IS NOT NULL OR review IS NOT DISTINCT FROM 'unresolved_cancel')
    AND (review IS DISTINCT FROM 'unresolved_cancel'
         OR (kind = 'cancel' AND cancels_id IS NULL AND quantity = 0))),
  CONSTRAINT share_movements_price_nonnegative CHECK (price IS NULL OR price >= 0)
);
-- A movement is cancelled at most once.
CREATE UNIQUE INDEX share_movements_cancelled_once
  ON share_movements (cancels_id) WHERE cancels_id IS NOT NULL;
CREATE INDEX share_movements_account ON share_movements (account_id, occurred_on);
-- Its cash row, read through the identity they share (the cash row's
-- transactions.content_hash): survives a purge and a replay, and a cash row
-- that arrives after the movement.
CREATE INDEX share_movements_cash ON share_movements (cash_identity);
CREATE INDEX share_movements_review ON share_movements (account_id)
  WHERE review IS NOT NULL;

CREATE FUNCTION share_movements_append_only() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'share movements are append-only; a cancellation is a new row';
END $$ LANGUAGE plpgsql;

CREATE TRIGGER share_movements_immutable
  BEFORE UPDATE ON share_movements
  FOR EACH ROW EXECUTE FUNCTION share_movements_append_only();

-- A person's resolution of a movement held for review (an unresolved
-- cancellation, an adjustment with no type or no security, a trade whose
-- cash sign disagrees with its type). APPEND-ONLY too: one per movement.
CREATE TABLE share_movement_resolutions (
  id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  movement_id    UUID NOT NULL REFERENCES share_movements(id) ON DELETE CASCADE,
  action         TEXT NOT NULL CHECK (action IN ('cancels', 'cash_only', 'acknowledged')),
  cancels_id     UUID REFERENCES share_movements(id) ON DELETE CASCADE,
  -- A later resolution supersedes an earlier one of the same movement; the
  -- current one is the head of the chain (nothing supersedes it).
  supersedes_id  UUID UNIQUE REFERENCES share_movement_resolutions(id) ON DELETE CASCADE,
  note_enc       BYTEA,
  actor_token_id UUID REFERENCES api_tokens(id) ON DELETE SET NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  CONSTRAINT share_movement_resolutions_cancels
    CHECK ((action = 'cancels') = (cancels_id IS NOT NULL)),
  CONSTRAINT share_movement_resolutions_not_itself CHECK (supersedes_id IS DISTINCT FROM id)
);
-- One first resolution per movement; every later one supersedes the head.
CREATE UNIQUE INDEX share_movement_resolutions_first
  ON share_movement_resolutions (movement_id) WHERE supersedes_id IS NULL;
CREATE INDEX share_movement_resolutions_movement ON share_movement_resolutions (movement_id);
CREATE TRIGGER share_movement_resolutions_immutable
  BEFORE UPDATE ON share_movement_resolutions
  FOR EACH ROW EXECUTE FUNCTION share_movements_append_only();

CREATE TABLE brokerage_opening_cash (
  account_id     UUID PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  transaction_id UUID REFERENCES transactions(id) ON DELETE SET NULL,
  raw_fetch_id   UUID NOT NULL REFERENCES raw_fetches(id),
  anchor         TEXT NOT NULL CHECK (anchor IN ('broker', 'ledger')),
  balance_date   DATE NOT NULL,
  reported       NUMERIC(20,4),
  holdings_value NUMERIC(20,4),
  target_cash    NUMERIC(20,4) NOT NULL,
  amount         NUMERIC(20,4) NOT NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- broker: the broker's balance less its holdings on B (the true-up's
  -- trusted figure); ledger: Purser's own cash on B as it stood before the
  -- rows landed (no trusted figure: the true-up is off).
  CONSTRAINT brokerage_opening_cash_target CHECK (
    (anchor = 'broker' AND target_cash = reported - holdings_value)
    OR (anchor = 'ledger' AND reported IS NULL AND holdings_value IS NULL))
);

ALTER TABLE plaid_items ADD COLUMN history_pull_until TIMESTAMPTZ;
UPDATE plaid_items SET history_pull_until = linked_at + interval '7 days';
ALTER TABLE plaid_items ALTER COLUMN history_pull_until SET NOT NULL;
ALTER TABLE plaid_items
  ALTER COLUMN history_pull_until SET DEFAULT now() + interval '7 days';
ALTER TABLE plaid_items ADD COLUMN transactions_through TIMESTAMPTZ;
-- Back-off after answers that are not whole (more than the pages one sync
-- reads, or a rate limit part way): the next attempt waits until this.
ALTER TABLE plaid_items ADD COLUMN history_partial_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE plaid_items ADD COLUMN history_retry_after TIMESTAMPTZ;

-- A hand-tracked account a Plaid link feeds takes Plaid's cash rows from the
-- day it took them on (feed_start); an account already mapped takes them
-- from the upgrade, so no row a person entered by hand is counted twice.
UPDATE accounts SET feed_start = current_date
  FROM connections
  WHERE accounts.connection_id = connections.id
    AND connections.provider = 'plaid'
    AND accounts.holdings_source = 'manual'
    AND accounts.feed_start IS NULL;
"""

DOWNGRADE_DDL = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM share_movements)
     OR EXISTS (SELECT 1 FROM brokerage_opening_cash) THEN
    RAISE EXCEPTION 'share movements or an opening cash exist; a downgrade below 0087 '
      'cannot keep them (restore a pre-0087 backup instead)';
  END IF;
END $$;
ALTER TABLE plaid_items DROP COLUMN history_retry_after;
ALTER TABLE plaid_items DROP COLUMN history_partial_count;
ALTER TABLE plaid_items DROP COLUMN transactions_through;
ALTER TABLE plaid_items DROP COLUMN history_pull_until;
DROP TABLE brokerage_opening_cash;
DROP TABLE share_movement_resolutions;
DROP TABLE share_movements;
DROP FUNCTION share_movements_append_only();
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
