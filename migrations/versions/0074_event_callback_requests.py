"""Receivers agents asked for, waiting for a person (issue #781, decision 159).

``event_callback_requests`` holds one row per (token, origin) for a webhook
receiver an agent named in ``events/subscribe`` that is not on the allowlist
of callback origins. An admin allows it with one click (the origin joins the
allowlist and the row is deleted) or dismisses it (the row stays, so a repeat
ask is not shown again). Nothing is ever sent to an origin on the strength of
a row here. Rows go with their token. DESIGN section 3.1 is updated in the
same PR.

Revision ID: 0074
Revises: 0073
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0074"
down_revision: str | None = "0073"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE event_callback_requests (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          token_id UUID NOT NULL REFERENCES api_tokens(id) ON DELETE CASCADE,
          origin TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'dismissed')),
          asks INTEGER NOT NULL DEFAULT 1 CHECK (asks >= 1),
          first_asked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          last_asked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          UNIQUE (token_id, origin)
        )
        """
    )
    op.execute("CREATE INDEX event_callback_requests_origin ON event_callback_requests (origin)")


def downgrade() -> None:
    op.execute("DROP TABLE event_callback_requests")
