"""Admin webhooks: filters, corrections, an authorization header and an
OpenClaw preset (issue #1014, decision 184).

New columns on ``webhook_subscriptions``:

- ``kind``: ``generic`` (Purser's own signed body, the default) or
  ``openclaw`` (OpenClaw's agent hook payload, ``POST <gateway>/hooks/agent``).
- ``filters_enc``: Fernet over the subscription's filters (account,
  category, amount bounds, direction, text terms); text terms can hold a
  person's words, so the whole set is encrypted. NULL: no filters.
- ``include_corrections``: whether ``transaction.posted`` events that restate
  a posted row (a correction pair's reversal and replacement, a row brought
  back by an unsplit) are delivered. False for new subscriptions; **true on
  every subscription that exists at the upgrade**, so nothing a receiver gets
  today goes missing.
- ``auth_header_name`` and ``auth_header_value_enc``: a header sent with every
  delivery; the value is Fernet ciphertext like the secret (``rotate-key``
  re-encrypts it). Both or neither.
- ``openclaw_enc``: Fernet over the preset's options (agent, delivery
  channel and recipient, the person's instruction). NULL for ``generic``.
- ``cursor_id``: with ``cursor_at``, the ``(at, id)`` keyset position of a
  judged subscription's bounded fan-out; the zero id on every existing row.
- ``watching_since``: when the subscription started watching (created, or
  last turned back on); the upgrade's time on existing rows. A correction of
  a row first posted before it is never news to the subscription.
- ``event_type_starts``: where an event type an edit added starts, so adding
  a type never replays its history.

``events_entity`` is built with a plain ``CREATE INDEX`` (every revision runs
in one transaction, so not ``CONCURRENTLY``): inserts into ``events`` wait
while it builds, which takes a moment on a large events table.

``events_entity`` indexes events by ``(entity_id, type)``: whether a webhook
was told about an earlier version of a row, and whether a row's predecessor
announced a posting, are looked up by the row.

``webhook_deliveries.match_pending`` now also marks an admin webhook's
delivery queued before its filters could be applied (the event did not
decrypt at fan-out).

The downgrade refuses while an active subscription uses a filter, an
authorization header or the OpenClaw preset: the code before this revision
would send every event to it, unfiltered and unauthenticated. It fails admin
deliveries still waiting for their filters (as 0076's downgrade does for
agents'). DESIGN section 3.1 is updated in the same PR.

Revision ID: 0088
Revises: 0087
Create Date: 2026-11-30

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0088"
down_revision: str | None = "0087"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
ALTER TABLE webhook_subscriptions
  ADD COLUMN kind TEXT NOT NULL DEFAULT 'generic' CHECK (kind IN ('generic', 'openclaw')),
  ADD COLUMN filters_enc BYTEA,
  -- Existing subscriptions keep every event they get today; the default then
  -- turns to false for new ones.
  ADD COLUMN include_corrections BOOLEAN NOT NULL DEFAULT true,
  ADD COLUMN auth_header_name TEXT,
  ADD COLUMN auth_header_value_enc BYTEA,
  ADD COLUMN openclaw_enc BYTEA,
  -- A judged subscription's position: the (cursor_at, cursor_id) keyset.
  ADD COLUMN cursor_id UUID NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000',
  -- When it started watching (created, or last turned back on).
  ADD COLUMN watching_since TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- Where an event type added by an edit starts: {type: instant or null}.
  ADD COLUMN event_type_starts JSONB NOT NULL DEFAULT '{}',
  ADD CONSTRAINT webhook_subscriptions_auth_header_pair
    CHECK ((auth_header_name IS NULL) = (auth_header_value_enc IS NULL)),
  ADD CONSTRAINT webhook_subscriptions_openclaw_options
    CHECK ((kind = 'openclaw') = (openclaw_enc IS NOT NULL))
"""
    )
    op.execute(
        "ALTER TABLE webhook_subscriptions ALTER COLUMN include_corrections SET DEFAULT false"
    )
    # Whether a webhook was told about a row's earlier versions, and whether
    # a row's predecessor announced a posting, look events up by the row.
    op.execute("CREATE INDEX events_entity ON events (entity_id, type) WHERE entity_id IS NOT NULL")


def downgrade() -> None:
    bind = op.get_bind()
    in_use = bind.execute(
        sa.text(
            "SELECT count(*) FROM webhook_subscriptions WHERE active AND (filters_enc IS NOT NULL"
            " OR auth_header_name IS NOT NULL OR kind <> 'generic')"
        )
    ).scalar_one()
    if in_use:
        raise RuntimeError(
            f"{in_use} active webhook subscription(s) use filters, an authorization header or the"
            " OpenClaw preset, which the code before revision 0088 would ignore (it would send"
            " every event, unfiltered and unauthenticated). Turn them off first"
            " (DELETE /webhooks/{id}), then downgrade."
        )
    # A row queued before its filters could be applied must not reach code
    # that would deliver it unfiltered.
    op.execute(
        "UPDATE webhook_deliveries SET status = 'failed'"
        " WHERE subscription_id IS NOT NULL AND match_pending AND status = 'pending'"
    )
    op.execute("DROP INDEX events_entity")
    op.execute(
        """
ALTER TABLE webhook_subscriptions
  DROP COLUMN event_type_starts,
  DROP COLUMN watching_since,
  DROP COLUMN cursor_id,
  DROP CONSTRAINT webhook_subscriptions_openclaw_options,
  DROP CONSTRAINT webhook_subscriptions_auth_header_pair,
  DROP COLUMN openclaw_enc,
  DROP COLUMN auth_header_value_enc,
  DROP COLUMN auth_header_name,
  DROP COLUMN include_corrections,
  DROP COLUMN filters_enc,
  DROP COLUMN kind
"""
    )
