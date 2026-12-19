"""A person's or an agent's memo on a transaction (issue #1487, decision 413).

``transaction_memos``: the person's own note on a register row, Quicken's
"Memo". Keyed by the row's public identity (``stable_id``, shared by its
revisions), so the memo follows a correction, a pending row's posted
successor, a conversion and an undone match's reopened entry without any
writer copying it. A side table because the posted guard makes every
``transactions`` column immutable once posted, and a memo is an annotation:
setting it on a posted row writes no correction. Descriptions are not
touched (decision 413: no data change; the description stays the bank's
text). A schedule's open occurrences take its memo as their own, as new ones
do when they are made: the same ciphertext under the same key.

DESIGN.md section 3.1 is updated in the same PR.

Revision ID: 0142
Revises: 0141
Create Date: 2026-12-18

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0142"
down_revision: str | None = "0141"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE transaction_memos (
  stable_id  UUID PRIMARY KEY,
  memo_enc   BYTEA NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO transaction_memos (stable_id, memo_enc)
SELECT DISTINCT ON (t.stable_id) t.stable_id, s.memo_enc
  FROM transactions t
  JOIN schedules s ON s.id = t.schedule_id
 WHERE s.memo_enc IS NOT NULL
   AND t.status IN ('expected', 'pending')
   AND t.superseded_by IS NULL
 ORDER BY t.stable_id, t.created_at DESC
ON CONFLICT DO NOTHING;
"""

DOWNGRADE_DDL = "DROP TABLE transaction_memos;"


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
