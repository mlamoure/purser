"""Drop Memories (issue #744; withdraws DESIGN §3.6 and decision 48).

The feature (migration 0022, #176) served user-written notes to agents as
context. It is removed: schedules and rules now carry what its notes were
for, and no served skill used it. ``memories``, ``memory_links`` and
``rules.memory_id`` (a link no write path ever set) are dropped.

**Existing notes are deleted, not exported.** The downgrade recreates the
0022 schema empty; it cannot bring the notes back. DESIGN section 3 is
updated in the same PR.

Revision ID: 0071
Revises: 0070
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0071"
down_revision: str | None = "0070"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
DROP INDEX IF EXISTS rules_memory_id;
ALTER TABLE rules DROP COLUMN IF EXISTS memory_id;
DROP TABLE IF EXISTS memory_links;
DROP TABLE IF EXISTS memories;
"""

# The 0022 schema, verbatim, so a downgrade past this revision leaves the
# database in the shape revisions 0022-0070 expect.
DOWNGRADE_DDL = """
CREATE TABLE memories (
  id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  text_enc    BYTEA NOT NULL,
  state       TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('draft','active')),
  pinned      BOOLEAN NOT NULL DEFAULT false,
  archived_at TIMESTAMPTZ,
  created_by  UUID REFERENCES api_tokens(id),
  updated_by  UUID REFERENCES api_tokens(id),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT memories_draft_not_pinned   CHECK (state = 'active' OR NOT pinned),
  CONSTRAINT memories_draft_not_archived CHECK (state = 'active' OR archived_at IS NULL)
);

CREATE INDEX memories_serving ON memories (pinned DESC, updated_at DESC)
  WHERE state = 'active' AND archived_at IS NULL;

CREATE TABLE memory_links (
  id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  memory_id  UUID NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
  account_id UUID REFERENCES accounts(id),
  payee_id   UUID REFERENCES payees(id),
  CONSTRAINT memory_links_one_target CHECK ((account_id IS NULL) <> (payee_id IS NULL))
);

CREATE UNIQUE INDEX memory_links_uniq_account ON memory_links (memory_id, account_id)
  WHERE account_id IS NOT NULL;
CREATE UNIQUE INDEX memory_links_uniq_payee ON memory_links (memory_id, payee_id)
  WHERE payee_id IS NOT NULL;
CREATE INDEX memory_links_account ON memory_links (account_id) WHERE account_id IS NOT NULL;
CREATE INDEX memory_links_payee ON memory_links (payee_id) WHERE payee_id IS NOT NULL;

ALTER TABLE rules ADD COLUMN memory_id UUID REFERENCES memories(id);
CREATE INDEX rules_memory_id ON rules (memory_id) WHERE memory_id IS NOT NULL;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
