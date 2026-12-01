"""A connection names a known bank-feed provider (issue #688, slice 1a).

The provider seam dispatches on ``connections.provider`` (which provider
fetches for a connection) and on ``raw_fetches.source`` (which provider reads
an archived fetch back). The column has existed since 0001 as ``TEXT NOT NULL
DEFAULT 'simplefin'``, and since 0010 purged the retired ``'direct'`` rows
every connection is a SimpleFIN one, so there is nothing to backfill. This
migration makes the value structural: a CHECK that admits only the providers
Purser has (``'simplefin'``), widened by the slice that adds one. A
connection with any other provider is refused loudly rather than relabelled.
``raw_fetches`` is unchanged: its CHECKs already pair ``source = 'simplefin'``
with a connection. DESIGN section 3.1 is updated in the same PR.

Revision ID: 0081
Revises: 0080
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0081"
down_revision: str | None = "0080"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
DO $$
DECLARE
  unknown INT;
BEGIN
  SELECT count(*) INTO unknown FROM connections WHERE provider <> 'simplefin';
  IF unknown > 0 THEN
    RAISE EXCEPTION
      'connections_provider: % connection(s) name a provider other than simplefin', unknown;
  END IF;
END $$;

ALTER TABLE connections
  ADD CONSTRAINT connections_provider_check CHECK (provider IN ('simplefin'));
"""

DOWNGRADE_DDL = """
ALTER TABLE connections DROP CONSTRAINT IF EXISTS connections_provider_check;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
