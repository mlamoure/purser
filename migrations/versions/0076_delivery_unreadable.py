"""A delivery whose event cannot be read is retried and then passed, never
stalled (issue #757, decision 162).

``webhook_deliveries.unreadable_since`` is when a delivery (an admin
webhook's or an agent subscription's) first could not be built because a
stored value did not decrypt while the process's key matched the database.
It is retried and passed (``failed``) only once it has been unreadable for
24 hours and tried at least five times; a delivery that reads again clears
it. ``webhook_deliveries.skipped_at`` is set on exactly the rows passed that
way (with the audit row that says so), so the log, the admin list and an
agent's renewal tell a skipped event from one that failed for any other
reason.

``webhook_deliveries.match_pending`` marks an agent delivery queued for an
event whose payload could not be read at fan-out, before its subscription's
filters could be applied: the delivery applies them once the event reads,
and a row whose event does not match is closed unsent.

NULL and false on every existing row. The downgrade first fails every
``match_pending`` row still waiting: the code before this revision would send
it without applying the subscription's filters. DESIGN section 3.1 is updated in the
same PR.

Revision ID: 0076
Revises: 0075
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0076"
down_revision: str | None = "0075"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE webhook_deliveries ADD COLUMN unreadable_since TIMESTAMPTZ")
    op.execute(
        "ALTER TABLE webhook_deliveries ADD COLUMN match_pending BOOLEAN NOT NULL DEFAULT false"
    )
    op.execute("ALTER TABLE webhook_deliveries ADD COLUMN skipped_at TIMESTAMPTZ")
    # The admin list and a renewal count and name these per subscription;
    # they are rare, so the index stays small.
    op.execute(
        "CREATE INDEX webhook_deliveries_unreadable ON webhook_deliveries"
        " (event_subscription_id, status) WHERE unreadable_since IS NOT NULL"
    )


def downgrade() -> None:
    # A row queued before its filters could be applied must not reach code
    # that would deliver it unfiltered.
    op.execute(
        "UPDATE webhook_deliveries SET status = 'failed' WHERE match_pending AND status = 'pending'"
    )
    op.execute("DROP INDEX webhook_deliveries_unreadable")
    op.execute("ALTER TABLE webhook_deliveries DROP COLUMN skipped_at")
    op.execute("ALTER TABLE webhook_deliveries DROP COLUMN match_pending")
    op.execute("ALTER TABLE webhook_deliveries DROP COLUMN unreadable_since")
