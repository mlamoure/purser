"""Remember explicit approval of the user's role on a signed-in device (#1443)."""

from collections.abc import Sequence

from alembic import op

revision: str = "0143"
down_revision: str | None = "0142"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing device grants, including pending codes, retain their original permissions.
    op.execute("ALTER TABLE oauth_grants ADD COLUMN role_access BOOLEAN NOT NULL DEFAULT false")


def downgrade() -> None:
    op.execute("ALTER TABLE oauth_grants DROP COLUMN role_access")
