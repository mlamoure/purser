"""Permit explicitly scoped historical ledger corrections on closed accounts."""

from alembic import op

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None


def _guard(exception: str) -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION postings_closed_account_guard() RETURNS trigger AS $$
        DECLARE closed_path TEXT;
        BEGIN
          SELECT path::text INTO closed_path FROM accounts
            WHERE id = NEW.account_id AND closed_at IS NOT NULL;
          IF closed_path IS NOT NULL {exception} THEN
            RAISE EXCEPTION 'account % is closed (read-only)', closed_path;
          END IF;
          RETURN NEW;
        END $$ LANGUAGE plpgsql
    """)


def upgrade() -> None:
    op.execute("""CREATE TABLE historical_edits (
        id uuid PRIMARY KEY, anchor_id uuid REFERENCES transactions(id) ON DELETE SET NULL,
        preview_token text NOT NULL, result_enc bytea NOT NULL)""")
    op.execute("""CREATE TABLE historical_edit_fragments (
        void_id uuid PRIMARY KEY REFERENCES transaction_voids(id) ON DELETE CASCADE,
        edit_id uuid NOT NULL REFERENCES historical_edits(id) ON DELETE CASCADE
            DEFERRABLE INITIALLY DEFERRED)""")
    _guard("""AND NOT (NEW.account_id::text = ANY(string_to_array(
        coalesce(current_setting('purser.historical_accounts', true), ''), ',')))""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM historical_edits) THEN
        RAISE EXCEPTION 'historical edit receipts exist; restore a pre-upgrade backup to downgrade';
        END IF; END $$""")
    op.execute("DROP TABLE historical_edit_fragments")
    op.execute("DROP TABLE historical_edits")
    _guard("")
