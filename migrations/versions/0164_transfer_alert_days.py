"""Account transfer reminder settings and the split reminder start (issue #1884).

Revision ID: 0164
Revises: 0163
"""

from alembic import op

revision = "0164"
down_revision = "0163"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE accounts ADD COLUMN transfer_alert_days SMALLINT
          CHECK (transfer_alert_days IS NULL OR
                 (NOT is_virtual AND transfer_alert_days IN (0, 3, 7, 14, 30)));
        INSERT INTO app_settings (key, value)
          VALUES ('transfer_alert_split_start_on', to_jsonb(readmodel.ledger_today()));
    """)


def downgrade() -> None:
    op.execute("""
        DELETE FROM app_settings WHERE key = 'transfer_alert_split_start_on';
        ALTER TABLE accounts DROP COLUMN transfer_alert_days;
    """)
