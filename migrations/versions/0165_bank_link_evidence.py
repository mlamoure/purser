"""Keep the evidence for an account's current bank link (issue #1887).

Revision ID: 0165
Revises: 0164
"""

from alembic import op

revision = "0165"
down_revision = "0164"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE accounts ADD COLUMN bank_link_evidence_enc BYTEA")
    op.execute("ALTER TABLE raw_fetches ADD COLUMN bank_link_check BOOLEAN NOT NULL DEFAULT FALSE")


def downgrade() -> None:
    op.execute("ALTER TABLE raw_fetches DROP COLUMN bank_link_check")
    op.execute("ALTER TABLE accounts DROP COLUMN bank_link_evidence_enc")
