"""A schedule's difference may stay uncategorized (issue #1838, decision 492).

``schedules.on_difference`` takes a fourth value, ``uncategorized``: the
difference goes on one added line with no category yet. A new split schedule
starts with it. No row changes here: a schedule keeps the rule it has, whether
someone chose it or never saw it. The column's default stays ``line``, which a
schedule without lines carries.

The downgrade refuses while a schedule uses the new value: the code before
this revision has no rule by that name.

Revision ID: 0162
Revises: 0161
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0162"
down_revision: str | None = "0161"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _allow(*rules: str) -> None:
    names = ", ".join(f"'{rule}'" for rule in rules)
    op.execute("ALTER TABLE schedules DROP CONSTRAINT schedules_on_difference_check")
    op.execute(
        "ALTER TABLE schedules ADD CONSTRAINT schedules_on_difference_check"
        f" CHECK (on_difference IN ({names}))"
    )


def upgrade() -> None:
    _allow("line", "category", "uncategorized", "ask")


def downgrade() -> None:
    used = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM schedules WHERE on_difference = 'uncategorized'"))
        .scalar_one()
    )
    if used:
        raise RuntimeError(
            f"{used} schedule(s) leave a difference uncategorized, which the code before revision"
            " 0162 does not know. Choose another rule first (PATCH /schedules/{id} with"
            " on_difference), then downgrade."
        )
    _allow("line", "category", "ask")
