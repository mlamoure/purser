"""Plaid as a second bank-feed provider: links and holdings (issue #688 slice 1b).

- ``connections.access_url_enc`` becomes ``credential_enc``: the connection's
  credential whatever its provider (SimpleFIN's access URL, a Plaid Item's
  access token). Same bytes, same Fernet key; nothing is re-encrypted.
- ``connections_provider_check`` admits ``'plaid'``.
- ``raw_fetches.source`` admits ``'plaid'``, and a Plaid fetch, like a
  SimpleFIN one, names its connection (``raw_fetches_source_connection``).
- ``plaid_items``: one row per Plaid connection, kept when the link is
  removed so Purser's count of the Items it created stays true, with the
  accounts it last knew (name, mask, type, last balance date): the duplicate
  check compares them, and a sync that gets no account list from Plaid
  carries them.
- ``plaid_link_sessions``: each Hosted Link session Purser started, its
  purpose (``new`` or ``repair``) and how it ended. The link token and the
  hosted URL are held encrypted only while the session waits (CHECK); at
  most one new link waits at a time (a unique partial index).
- ``audit_log_connection_sync``: a partial index for each connection's
  latest sync row. Not ``CONCURRENTLY``: env.py runs every revision in the
  one transaction that holds the migration lock, where Postgres refuses it.

The downgrade refuses while a Plaid connection, link session or fetch
exists (``raw_fetches`` is append-only, so a Plaid fetch can never be
narrowed away). DESIGN section 3.1 is updated in the same PR.

Revision ID: 0084
Revises: 0083
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0084"
down_revision: str | None = "0083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
ALTER TABLE connections RENAME COLUMN access_url_enc TO credential_enc;
ALTER TABLE connections DROP CONSTRAINT connections_provider_check;
ALTER TABLE connections
  ADD CONSTRAINT connections_provider_check CHECK (provider IN ('simplefin', 'plaid'));

ALTER TABLE raw_fetches DROP CONSTRAINT IF EXISTS raw_fetches_source_check;
ALTER TABLE raw_fetches
  ADD CONSTRAINT raw_fetches_source_check
  CHECK (source IN ('simplefin', 'plaid', 'qif', 'csv', 'capture', 'quicken'));
ALTER TABLE raw_fetches DROP CONSTRAINT raw_fetches_source_connection;
ALTER TABLE raw_fetches
  ADD CONSTRAINT raw_fetches_source_connection
  CHECK ((source IN ('simplefin', 'plaid')) = (connection_id IS NOT NULL));

CREATE TABLE plaid_items (
  connection_id      UUID PRIMARY KEY REFERENCES connections(id),
  item_id            TEXT NOT NULL UNIQUE,
  institution_id     TEXT,
  institution_name   TEXT,
  environment        TEXT NOT NULL CHECK (environment IN ('sandbox', 'production')),
  products           TEXT[] NOT NULL,
  billed_products    TEXT[],
  accounts           JSONB NOT NULL DEFAULT '[]'::jsonb,
  consent_expires_at TIMESTAMPTZ,
  linked_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  removed_at         TIMESTAMPTZ
);

CREATE TABLE plaid_link_sessions (
  id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  purpose          TEXT NOT NULL CHECK (purpose IN ('new', 'repair')),
  connection_id    UUID REFERENCES connections(id),
  environment      TEXT NOT NULL CHECK (environment IN ('sandbox', 'production')),
  state            TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN
                   ('waiting', 'linked', 'repaired', 'exited', 'expired', 'duplicate', 'failed')),
  link_token_enc   BYTEA,
  hosted_url_enc   BYTEA,
  expires_at       TIMESTAMPTZ NOT NULL,
  institution_id   TEXT,
  institution_name TEXT,
  accounts         INTEGER,
  outcome          TEXT,
  created_by       UUID REFERENCES api_tokens(id) ON DELETE SET NULL,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at      TIMESTAMPTZ,
  CONSTRAINT plaid_link_sessions_repair_names_connection
    CHECK (purpose <> 'repair' OR connection_id IS NOT NULL),
  CONSTRAINT plaid_link_sessions_bearer_only_while_waiting
    CHECK ((state = 'waiting') = (link_token_enc IS NOT NULL)
           AND (hosted_url_enc IS NULL OR state = 'waiting'))
);
CREATE INDEX plaid_link_sessions_waiting ON plaid_link_sessions (created_at)
  WHERE state = 'waiting';
-- One new link waiting at a time, whatever races the application lock.
CREATE UNIQUE INDEX plaid_link_sessions_one_new_waiting ON plaid_link_sessions ((true))
  WHERE purpose = 'new' AND state = 'waiting';
-- Each connection's latest sync row (feed health, Needs attention's bank
-- connections): one index scan per connection, not a scan of the audit log.
CREATE INDEX audit_log_connection_sync ON audit_log (entity_id, at DESC, id DESC)
  WHERE action = 'connection.sync';
"""

DOWNGRADE_DDL = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM connections WHERE provider = 'plaid')
     OR EXISTS (SELECT 1 FROM plaid_link_sessions)
     OR EXISTS (SELECT 1 FROM raw_fetches WHERE source = 'plaid') THEN
    RAISE EXCEPTION 'Plaid links or fetches exist; a downgrade below 0084 cannot keep them '
      '(restore a pre-0084 backup instead)';
  END IF;
END $$;
DROP INDEX IF EXISTS audit_log_connection_sync;
DROP TABLE plaid_link_sessions;
DROP TABLE plaid_items;
ALTER TABLE raw_fetches DROP CONSTRAINT raw_fetches_source_connection;
ALTER TABLE raw_fetches
  ADD CONSTRAINT raw_fetches_source_connection
  CHECK ((source = 'simplefin') = (connection_id IS NOT NULL));
ALTER TABLE raw_fetches DROP CONSTRAINT IF EXISTS raw_fetches_source_check;
ALTER TABLE raw_fetches
  ADD CONSTRAINT raw_fetches_source_check
  CHECK (source IN ('simplefin', 'qif', 'csv', 'capture', 'quicken'));
ALTER TABLE connections DROP CONSTRAINT connections_provider_check;
ALTER TABLE connections
  ADD CONSTRAINT connections_provider_check CHECK (provider IN ('simplefin'));
ALTER TABLE connections RENAME COLUMN credential_enc TO access_url_enc;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
