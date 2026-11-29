"""MCP Events webhook subscriptions (issue #721, decision 150).

``event_subscriptions`` holds one row per MCP Events webhook subscription:
the protocol's subscription key ``(principal, callback URL, event name,
canonical arguments)`` derives ``handle`` (the ``sub_...`` id the protocol
returns), the owning token is the principal, the callback URL, arguments and
signing secrets are encrypted at rest, and ``(cursor_at, cursor_id)`` is the
fan-out position over the events stream's ``(at, id)`` keyset. Rows are kept
when a subscription ends (``status = 'ended'`` with a reason), like an admin
webhook's ``active = false``.

``webhook_deliveries`` serves both kinds of subscription: ``subscription_id``
becomes nullable, ``event_subscription_id`` is added, and a CHECK keeps
exactly one of them set. Existing rows are admin-webhook deliveries and
satisfy it unchanged. DESIGN section 3.1 is updated in the same PR.

Revision ID: 0070
Revises: 0069
Create Date: 2026-11-28

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0070"
down_revision: str | None = "0069"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE event_subscriptions (
  id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  handle                TEXT NOT NULL UNIQUE,
  token_id              UUID NOT NULL REFERENCES api_tokens(id),
  event_name            TEXT NOT NULL,
  arguments_enc         BYTEA NOT NULL,
  url_enc               BYTEA NOT NULL,
  origin                TEXT NOT NULL,
  callback_key          TEXT NOT NULL,
  secret_enc            BYTEA NOT NULL,
  previous_secret_enc   BYTEA,
  previous_secret_until TIMESTAMPTZ,
  cursor_at             TIMESTAMPTZ NOT NULL,
  cursor_id             UUID NOT NULL,
  verified_at           TIMESTAMPTZ,
  expires_at            TIMESTAMPTZ NOT NULL,
  status                TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'ended')),
  ended_at              TIMESTAMPTZ,
  end_reason            TEXT CHECK (end_reason IN (
                          'unsubscribed', 'expired', 'revoked', 'removed',
                          'destination_not_allowed', 'retired', 'faulted')),
  last_delivery_at      TIMESTAMPTZ,
  last_error            TEXT,
  failed_since          TIMESTAMPTZ,
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
  refreshed_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT event_subscriptions_ended_shape CHECK (
    (status = 'active') = (ended_at IS NULL AND end_reason IS NULL))
);
CREATE INDEX event_subscriptions_live ON event_subscriptions (status, expires_at);
CREATE INDEX event_subscriptions_callback ON event_subscriptions (callback_key);

ALTER TABLE webhook_deliveries ALTER COLUMN subscription_id DROP NOT NULL;
ALTER TABLE webhook_deliveries
  ADD COLUMN event_subscription_id UUID REFERENCES event_subscriptions(id);
ALTER TABLE webhook_deliveries ADD CONSTRAINT webhook_deliveries_one_subscription
  CHECK (num_nonnulls(subscription_id, event_subscription_id) = 1);
CREATE UNIQUE INDEX webhook_deliveries_event_subscription_event
  ON webhook_deliveries (event_subscription_id, event_id)
  WHERE event_subscription_id IS NOT NULL;
"""

DOWNGRADE_DDL = """
DELETE FROM webhook_deliveries WHERE event_subscription_id IS NOT NULL;
DROP INDEX webhook_deliveries_event_subscription_event;
ALTER TABLE webhook_deliveries DROP CONSTRAINT webhook_deliveries_one_subscription;
ALTER TABLE webhook_deliveries DROP COLUMN event_subscription_id;
ALTER TABLE webhook_deliveries ALTER COLUMN subscription_id SET NOT NULL;
DROP TABLE event_subscriptions;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
