"""The retired event ``transaction.split_backing_posted`` leaves stored
webhooks (DESIGN decision 221).

The old split model's pending carry was the only thing that emitted it, and
it is gone, so the event type left the registry. An OpenClaw subscription is
checked against the registry on every edit, so a stored name the registry no
longer has would refuse every edit of it (even turning it off). As 0102 did
for ``account.reconciliation_withdrawn``, the name is removed from every
subscription's ``event_types``; a subscription that named only that event is
left with none: it receives nothing, as it would have, and an edit must name
its events.

Data only, no schema change. The downgrade does not put the name back.

Revision ID: 0103
Revises: 0102
Create Date: 2026-12-05

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0103"
down_revision: str | None = "0102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_SQL = """
UPDATE webhook_subscriptions
   SET event_types = array_remove(event_types, 'transaction.split_backing_posted')
 WHERE 'transaction.split_backing_posted' = ANY (event_types);
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    pass
