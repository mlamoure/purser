"""A subscription the delivery job cannot read is held, not ended (issue #735,
decision 150).

``event_subscriptions.unreadable_since`` is when the delivery job first
failed to read or judge a subscription (its stored URL, arguments or secret
did not decrypt, or judging it raised). While it is set the subscription
stays active and nothing is fanned out or sent for it; the job clears it on
the first cycle that reads the row again, and ends the subscription as
``faulted`` only once it has been set for 24 hours. NULL on every existing
row. DESIGN section 3.1 is updated in the same PR.

Revision ID: 0073
Revises: 0072
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0073"
down_revision: str | None = "0072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE event_subscriptions ADD COLUMN unreadable_since TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE event_subscriptions DROP COLUMN unreadable_since")
