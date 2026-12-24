"""Allow pay-in-full schedules to use posted cycle spending."""

from collections.abc import Sequence

from alembic import op

revision: str = "0144"
down_revision: str | None = "0143"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _payment_check(extra: str) -> None:
    op.execute(f"""
        ALTER TABLE schedules DROP CONSTRAINT schedules_payment_amount_check,
        ADD CONSTRAINT schedules_payment_amount_check CHECK (
            payment_amount IN (
                'statement_balance', 'minimum_due', 'fixed', 'current_balance'{extra}
            )
        )
    """)


def upgrade() -> None:
    _payment_check(", 'cycle_to_date'")


def downgrade() -> None:
    op.execute(
        "UPDATE schedules SET payment_amount = 'statement_balance' "
        "WHERE payment_amount = 'cycle_to_date'"
    )
    _payment_check("")
