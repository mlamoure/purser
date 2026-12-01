"""Void a posted bank row as a correction to zero, with restore (issue #637,
DESIGN decision 174).

``transaction_voids`` records each void a person or an agent makes (and each
one a replay re-applies): the row it took out of the books (``original_id``),
the zero row its correction wrote (``head_id``; NULL for a voided pending,
whose own status turned ``void``), the account and the original's keyed
``content_hash`` (so the void survives a purge of its rows and a replay
re-applies it), the bank line's first row (``bank_row_id``: where the
voided row's correction chain starts, the import row a pool of bank rows
reads; the voided row itself when it was never corrected), the status the
row had (``prior_status``), what the void took out of the account's starting
balance's stored posted and pending-inclusive sums and what its restore put
back (``starting_given_*``, ``starting_taken_*``; NULL when nothing), the
reason (``duplicate`` naming the row it duplicates and keeping that row's
bank hash in ``duplicate_of_hash``, so the refusal to void the kept copy
survives a purge; ``information_only``; ``other`` with a note), an encrypted
note, and who voided and restored it, when. ``posted_id`` closes a pending's
void when the bank posts that charge under the voided pending's own
identity: the posted row takes the identity over and counts (a voided
pending never holds back its posted form); ``restored_at`` is then when that
happened and ``restored_by`` is NULL.

A record is live while ``restored_at`` is NULL. At most one live record names
an original (``transaction_voids_live``). A guarded purge
(``purge-feed-rows --include-corrections``) NULLs ``original_id``,
``head_id``, ``bank_row_id`` and ``duplicate_of`` and keeps the account,
the hashes and the starting-balance moves: an orphaned
live record is what the replay looks for. ``duplicate_of`` may be NULL only
after such a purge, so no CHECK names it; the service requires it.

The downgrade refuses while a LIVE record exists (``restored_at IS NULL``):
restore every void first (a restore keeps its record, marked restored, so
restored and posted-closed records do not block). Dropping the table loses,
for every record in it: the reason, the encrypted note, who voided and
restored it and when, and the starting-balance moves the void and restore
recorded (the ``transaction.void*`` audit rows stay until retention prunes
them). With a void still live the older code would also have no restore (a
posted void's zero row stays zero and reads as an ordinary zero-amount row),
no pool exclusion (the import row behind a zero row could settle a bill
again, pair as a transfer or be picked as a pending's posted successor), and
a voided pending keeps its identity with status ``void``, so the older
importer would skip the bank's posted row of that charge and never import
it. Hence the refusal while any void is live.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0082
Revises: 0081
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0082"
down_revision: str | None = "0081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE transaction_voids (
  id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  original_id   UUID REFERENCES transactions(id),
  head_id       UUID REFERENCES transactions(id),
  bank_row_id   UUID REFERENCES transactions(id),
  account_id    UUID NOT NULL REFERENCES accounts(id),
  content_hash  TEXT,
  prior_status  TEXT NOT NULL CHECK (prior_status IN ('pending', 'posted')),
  reason        TEXT CHECK (reason IN ('duplicate', 'information_only', 'other')),
  duplicate_of  UUID REFERENCES transactions(id),
  duplicate_of_hash TEXT,
  note_enc      BYTEA,
  starting_given_posted  NUMERIC(20,4),
  starting_given_pending NUMERIC(20,4),
  starting_taken_posted  NUMERIC(20,4),
  starting_taken_pending NUMERIC(20,4),
  created_by    UUID REFERENCES api_tokens(id),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  restored_by   UUID REFERENCES api_tokens(id),
  restored_at   TIMESTAMPTZ,
  posted_id     UUID REFERENCES transactions(id),
  CONSTRAINT transaction_voids_posted_reason
    CHECK (prior_status = 'pending' OR reason IS NOT NULL),
  CONSTRAINT transaction_voids_other_note
    CHECK (reason IS DISTINCT FROM 'other' OR note_enc IS NOT NULL),
  CONSTRAINT transaction_voids_posted_head
    CHECK (prior_status = 'pending' OR (head_id IS NULL) = (original_id IS NULL)),
  CONSTRAINT transaction_voids_pending_no_head
    CHECK (prior_status = 'posted' OR head_id IS NULL)
);
CREATE UNIQUE INDEX transaction_voids_live ON transaction_voids (original_id)
  WHERE restored_at IS NULL AND original_id IS NOT NULL;
CREATE INDEX transaction_voids_live_head ON transaction_voids (head_id)
  WHERE restored_at IS NULL AND head_id IS NOT NULL;
CREATE INDEX transaction_voids_live_bank_row ON transaction_voids (bank_row_id)
  WHERE restored_at IS NULL AND bank_row_id IS NOT NULL;
CREATE INDEX transaction_voids_hash ON transaction_voids (account_id, content_hash)
  WHERE restored_at IS NULL;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(
        """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM transaction_voids WHERE restored_at IS NULL) THEN
    RAISE EXCEPTION 'transaction_voids holds live voids; restore every void before '
      'downgrading past 0082. Dropping the table loses each void''s reason and note, '
      'the starting-balance moves it recorded and restore itself; the older code would '
      'let the bank row behind a voided row settle a bill again, and would skip the '
      'posted row of a voided pending''s charge, never importing it';
  END IF;
END $$;
DROP TABLE transaction_voids;
"""
    )
