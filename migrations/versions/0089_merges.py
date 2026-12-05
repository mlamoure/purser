"""Merges: a destination's bank rows settle split entries (issue #1042,
DESIGN decision 185; replaces decisions 118's and 180's split backing).

- ``equity.split_clearing``: the system account a merge re-points a settled
  split entry's leg and its bank row's category leg to (the money in transit
  between the split's date and the bank's).
- ``merges`` / ``merge_entries`` / ``merge_rows``: a merge (``feed_rows``:
  split entries and the destination's rows with an equal total) or a kept
  set of entries (``kept``: the feed will not send their row). Entries are
  keyed by the split's correction root, rows by theirs and by their bank
  identity.
- The retired household setting ``split_backing_auto_attach`` loses its
  ``app_settings`` row: a split entry now settles as an ordinary match,
  automatically when certain.

**The conversion is not in this migration** (it adds schema only, so a
later migration that changes a table the models map cannot break the
upgrade). Every backed ``[Account]`` line (decision 118: bank rows voided
into the split, ``superseded_by`` it) becomes a merge when the application
starts after the migrations (``purser.merges.convert_pending``, at
``purser serve`` / ``purser worker`` start): same balances, same income
and spending; only the destination's daily history moves to the bank's
dates. Since decision 221 that start is the last pass: a line it cannot
convert — its account or the split's closed, its rows no longer what backs
it, an error — is marked Kept (no ledger change) and logged.
``purser merges preflight`` reports beforehand what will convert and what
will be kept.

**The downgrade** refuses while any merge of bank rows stands (decision
221: the old shape's writer is gone), naming the merges and the remedy
(unmerge them). Otherwise it drops kept records (a kept entry is an
unbacked line there), strips the ``merge_id`` key from split_backing card
drafts (the older draft model refuses it), and drops the tables.
``equity.split_clearing`` goes when nothing ever posted to it; otherwise it
stays (its postings are history in correction pairs, netting to zero;
nothing posts to it there). It is the contributors' path (users roll back
by restoring the pre-upgrade backup; there is no product downgrade).

DESIGN.md section 3 is updated in the same PR.

Revision ID: 0089
Revises: 0088
Create Date: 2026-12-01

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0089"
down_revision: str | None = "0088"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
INSERT INTO accounts (name, type, is_virtual, path, description)
SELECT 'Split entries in transit', 'equity', true, CAST('equity.split_clearing' AS ltree),
       'System account: a split entry''s money between the split''s date and the date of '
       || 'the bank row that settled it. Zero once both dates have passed. Not a category.'
WHERE NOT EXISTS (
    SELECT 1 FROM accounts WHERE path = CAST('equity.split_clearing' AS ltree));

CREATE TABLE merges (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind           TEXT NOT NULL CHECK (kind IN ('feed_rows', 'kept')),
    account_id     UUID NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    automatic      BOOLEAN NOT NULL DEFAULT false,
    converted      BOOLEAN NOT NULL DEFAULT false,
    suggestion_id  UUID REFERENCES suggestions(id) ON DELETE SET NULL,
    created_by     UUID REFERENCES api_tokens(id) ON DELETE SET NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    unmerged_at    TIMESTAMPTZ,
    unmerged_by    UUID REFERENCES api_tokens(id) ON DELETE SET NULL,
    unmerge_reason TEXT
);
CREATE INDEX merges_account_live_idx ON merges (account_id) WHERE unmerged_at IS NULL;

CREATE TABLE merge_entries (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    merge_id         UUID NOT NULL REFERENCES merges(id) ON DELETE CASCADE,
    split_root       UUID NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
    position         SMALLINT NOT NULL,
    amount           NUMERIC(20,4) NOT NULL CHECK (amount <> 0),
    memo_enc         BYTEA,
    starting_posted  NUMERIC(20,4),
    starting_pending NUMERIC(20,4)
);
CREATE INDEX merge_entries_split_idx ON merge_entries (split_root);
CREATE INDEX merge_entries_merge_idx ON merge_entries (merge_id);

CREATE TABLE merge_rows (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    merge_id          UUID NOT NULL REFERENCES merges(id) ON DELETE CASCADE,
    row_root          UUID REFERENCES transactions(id) ON DELETE SET NULL,
    position          SMALLINT NOT NULL,
    bank_key          TEXT NOT NULL,
    amount            NUMERIC(20,4) NOT NULL CHECK (amount <> 0),
    prior_category_id UUID REFERENCES accounts(id) ON DELETE SET NULL
);
CREATE INDEX merge_rows_row_idx ON merge_rows (row_root);
CREATE INDEX merge_rows_merge_idx ON merge_rows (merge_id);

DELETE FROM app_settings WHERE key = 'split_backing_auto_attach';
"""

DOWNGRADE_DDL = """
DROP TABLE merge_rows;
DROP TABLE merge_entries;
DROP TABLE merges;
DELETE FROM accounts a WHERE a.path = CAST('equity.split_clearing' AS ltree)
  AND NOT EXISTS (SELECT 1 FROM postings p WHERE p.account_id = a.id);
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    conn = op.get_bind()
    live = conn.execute(
        sa.text(
            "SELECT m.id FROM merges m WHERE m.unmerged_at IS NULL AND m.kind = 'feed_rows' "
            "ORDER BY m.id"
        )
    ).scalars()
    held = [str(m) for m in live]
    if held:
        # The old shape's writer is gone (decision 221): a live merge cannot
        # be turned back into split backing, and dropping it would count its
        # money twice.
        raise RuntimeError(
            f"{len(held)} merge(s) settle split entries with bank rows "
            f"({', '.join(held[:10])}{'...' if len(held) > 10 else ''}): the older version "
            "cannot represent them, and a downgrade would count that money twice. Unmerge "
            "them first (DELETE /merges/<id>, or the unmerge tool), then run the downgrade "
            "again; their split entries and rows are then unbacked lines and bank rows there."
        )
    from sqlalchemy.orm import Session

    from purser.models import Suggestion

    session = Session(bind=conn)
    for card in session.execute(
        sa.select(Suggestion).where(Suggestion.kind == "split_backing")
    ).scalars():
        try:
            draft = dict(card.draft or {})
        except Exception:  # a draft that does not read is left as it is
            continue
        if "merge_id" in draft:
            card.draft = {k: v for k, v in draft.items() if k != "merge_id"}
    session.flush()
    op.execute(DOWNGRADE_DDL)
