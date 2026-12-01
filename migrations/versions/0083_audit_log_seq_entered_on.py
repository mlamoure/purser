"""audit_log.seq and transactions.entered_on (#824 rounds 3 and 4).

``audit_log.seq``: the order rows were written in. ``audit_log.at`` is
``now()``, the start of the writing transaction, so every row one transaction
writes carries the same ``at``, and ``id`` is a random UUID: nothing told
which of two such rows came last. "The latest categorization of a row" is
read from the audit trail (apply-history's automation test, the hand-entry
carry-over's "a person chose it", the register's provenance badge), and a
re-match inside an import writes a rule's categorization and a hand entry's
in one transaction.

- ``seq BIGINT``: filled from the sequence ``audit_log_seq`` on every new row.
  Existing rows stay NULL: the column is added without a default first, so a
  large audit log is not rewritten (a volatile default on ADD COLUMN fills
  every row), then the default is set for the rows written from now on.
  Readers order by ``(at, seq)``; rows from before this migration keep their
  ``at`` order.

``transactions.entered_on DATE``: the ledger day a hand entry was first
entered, set only on the copy an undone match leaves of a hand entry (and
carried to the copy of a copy). The late rule reads it in place of the day of
``created_at``, which stays the row's real creation time: the search text
cache finds new rows by ``created_at`` (decision 135), so a copy dated back
was invisible to search until the next full rebuild. NULL everywhere else,
and on every existing row: nothing to backfill.

Idempotent (``IF NOT EXISTS``): this branch once shipped the sequence and the
columns as revisions 0080 and 0082, so a database that ran one must not fail
here. Numbered after main's 0082 (``transaction_voids``, #637).

DESIGN.md section 3.1 is updated in the same change.

Revision ID: 0083
Revises: 0082
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0083"
down_revision: str | None = "0082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SEQUENCE IF NOT EXISTS audit_log_seq AS BIGINT")
    op.execute("ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS seq BIGINT")
    op.execute("ALTER TABLE audit_log ALTER COLUMN seq SET DEFAULT nextval('audit_log_seq')")
    op.execute("ALTER SEQUENCE audit_log_seq OWNED BY audit_log.seq")
    op.execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS entered_on DATE")


def downgrade() -> None:
    op.execute("ALTER TABLE transactions DROP COLUMN IF EXISTS entered_on")
    # Dropping the column drops the sequence it owns.
    op.execute("ALTER TABLE audit_log DROP COLUMN IF EXISTS seq")
