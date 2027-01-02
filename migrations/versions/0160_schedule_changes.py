"""Reasons for changing a payment and proposals to edit a schedule (#1847).

Revision ID: 0160
Revises: 0159
Create Date: 2026-12-29
"""

from alembic import op

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None

KINDS = (
    "'schedule', 'transfer_link', 'match', 'transfer_pair', 'split', "
    "'trade_rule', 'price_change', 'sign_change', 'split_backing'"
)


def upgrade() -> None:
    op.execute(f"""
        ALTER TABLE transactions ADD COLUMN change_note_enc BYTEA;
        ALTER TABLE suggestions ADD COLUMN subject_schedule_id UUID
            REFERENCES schedules(id) ON DELETE CASCADE;
        CREATE INDEX suggestions_subject_schedule ON suggestions (subject_schedule_id)
            WHERE subject_schedule_id IS NOT NULL;
        CREATE UNIQUE INDEX suggestions_open_schedule_update
            ON suggestions (subject_schedule_id) WHERE kind = 'schedule_update' AND status = 'open';
        ALTER TABLE suggestions DROP CONSTRAINT suggestions_kind_check;
        ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check
            CHECK (kind IN ({KINDS}, 'schedule_update'));
    """)


def downgrade() -> None:
    op.execute(f"""
        DELETE FROM suggestions WHERE kind = 'schedule_update';
        ALTER TABLE suggestions DROP CONSTRAINT suggestions_kind_check;
        ALTER TABLE suggestions ADD CONSTRAINT suggestions_kind_check CHECK (kind IN ({KINDS}));
        ALTER TABLE suggestions DROP COLUMN subject_schedule_id;
        ALTER TABLE transactions DROP COLUMN change_note_enc;
    """)
