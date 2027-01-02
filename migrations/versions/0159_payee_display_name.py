"""Keep an optional payee display correction apart from the matching name (#1841)."""

from alembic import op

revision = "0159"
down_revision = "0158"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE payees ADD COLUMN display_name_enc bytea,
                           ADD COLUMN display_name_bidx text,
                           ADD CONSTRAINT payees_display_name_pair
                           CHECK ((display_name_enc IS NULL) = (display_name_bidx IS NULL));
        CREATE INDEX ix_payees_display_name_bidx ON payees (display_name_bidx)
            WHERE display_name_bidx IS NOT NULL;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE payees DROP COLUMN display_name_bidx, DROP COLUMN display_name_enc;
    """)
