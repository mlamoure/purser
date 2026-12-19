"""A batch of position events is a kind of holdings capture (#909, decision 368).

``holdings_captures.kind`` takes ``events``: one committed all-or-nothing
batch of position events (``POST /positions/{id}/events/batch``, MCP
``record_position_events``). Its ``request_hash`` under the existing unique
index ``holdings_captures_request_once`` is what makes the exact request
again a no-op answered with the first result, also for a concurrent
duplicate. The downgrade refuses while any such row exists: it would
destroy the record a retry is answered from.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0129"
down_revision: str | None = "0128"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE holdings_captures DROP CONSTRAINT holdings_captures_kind_check, "
        "ADD CONSTRAINT holdings_captures_kind_check "
        "CHECK (kind IN ('lots', 'awards', 'events'))"
    )


def downgrade() -> None:
    op.execute(
        """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM holdings_captures WHERE kind = 'events') THEN
    RAISE EXCEPTION 'batches of position events exist; a downgrade below 0129 would destroy '
      'them (restore a pre-0129 backup instead)';
  END IF;
END $$;
ALTER TABLE holdings_captures DROP CONSTRAINT holdings_captures_kind_check,
  ADD CONSTRAINT holdings_captures_kind_check CHECK (kind IN ('lots', 'awards'));
"""
    )
