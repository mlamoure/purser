"""A budget's notes are encrypted (issue #1598, decision 439).

``budgets.notes`` was the one note a person writes that the database held
readable. It becomes ``notes_enc`` (Fernet, like every other note): each
stored note is encrypted here, then the readable column is dropped. The name
stays readable, like an account's or a category's. The downgrade decrypts the
notes back.

DESIGN.md section 9.10 and SCHEMA.md are updated in the same PR.

Revision ID: 0146
Revises: 0145
Create Date: 2026-12-24

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from purser import crypto

revision: str = "0146"
down_revision: str | None = "0145"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    crypto.ensure_key()  # fail before any DDL
    bind = op.get_bind()
    op.execute("ALTER TABLE budgets ADD COLUMN notes_enc BYTEA")
    # A household has a handful of budgets, so one read holds them all.
    for row in bind.execute(sa.text("SELECT id, notes FROM budgets WHERE notes IS NOT NULL")).all():
        bind.execute(
            sa.text("UPDATE budgets SET notes_enc = :notes WHERE id = :id"),
            {"notes": crypto.encrypt(row.notes), "id": row.id},
        )
    op.execute("ALTER TABLE budgets DROP COLUMN notes")


def downgrade() -> None:
    crypto.ensure_key()
    bind = op.get_bind()
    op.execute("ALTER TABLE budgets ADD COLUMN notes TEXT")
    for row in bind.execute(
        sa.text("SELECT id, notes_enc FROM budgets WHERE notes_enc IS NOT NULL")
    ).all():
        bind.execute(
            sa.text("UPDATE budgets SET notes = :notes WHERE id = :id"),
            {"notes": crypto.decrypt(bytes(row.notes_enc)), "id": row.id},
        )
    op.execute("ALTER TABLE budgets DROP COLUMN notes_enc")
