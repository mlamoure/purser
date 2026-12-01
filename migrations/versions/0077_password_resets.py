"""One-time password reset codes (issue #785, decision 164).

A password could be set only when its user was created; a forgotten one locked
the account for good, and a sole administrator out of the installation. A
reset code lets the person choose a new password on Purser's own page: an
administrator issues one from Settings, Users, and ``purser reset-password``
issues one on the host. Each user has at most one outstanding code.

The code is stored as a SHA-256 digest of its normalized form, not encrypted
like the setup code (0072): it is shown once, when it is issued, and nothing
ever prints it again, so nothing needs to read it back. The table starts
empty; existing users, passwords and sessions are untouched. DESIGN section 3
is updated in the same PR.

Revision ID: 0077
Revises: 0076
Create Date: 2026-11-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0077"
down_revision: str | None = "0076"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL = """
CREATE TABLE password_resets (
  user_id    UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  code_hash  TEXT NOT NULL,
  issued_via TEXT NOT NULL CHECK (issued_via IN ('admin', 'host')),
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

DOWNGRADE_DDL = """
DROP TABLE IF EXISTS password_resets;
"""


def upgrade() -> None:
    op.execute(UPGRADE_DDL)


def downgrade() -> None:
    op.execute(DOWNGRADE_DDL)
