"""More ways to estimate a scheduled amount (issue #1900).

``schedules.estimate_basis`` takes an average over any number of payments
(``rolling_avg`` with the new ``estimate_window``), ``same_time_last_year``,
``typed`` and ``none``; ``schedules.later_estimate`` takes ``last_statement``.
DESIGN.md sections 6.1 and 6.7 say what each means. No row changes: a schedule
already saved keeps its settings and its figures.

Revision ID: 0166
Revises: 0165
"""

from alembic import op

revision = "0166"
down_revision = "0165"
branch_labels = None
depends_on = None

BASES = ("last", "rolling_avg_3", "rolling_avg_12", "counterparty_balance")
LATER = ("statement_average", "same_cycle_last_year", "fixed", "none")


def _check(column: str, values: tuple[str, ...]) -> None:
    allowed = ", ".join(f"'{value}'" for value in values)
    op.execute(f"ALTER TABLE schedules DROP CONSTRAINT schedules_{column}_check")
    op.execute(
        f"ALTER TABLE schedules ADD CONSTRAINT schedules_{column}_check"
        f" CHECK ({column} IN ({allowed}))"
    )


def upgrade() -> None:
    _check("estimate_basis", (*BASES, "rolling_avg", "same_time_last_year", "typed", "none"))
    _check("later_estimate", (*LATER, "last_statement"))
    op.execute(
        "ALTER TABLE schedules ADD COLUMN estimate_window SMALLINT"
        " CONSTRAINT schedules_estimate_window_check"
        " CHECK (estimate_window BETWEEN 1 AND 24)"
    )
    op.execute(
        "ALTER TABLE schedules ADD CONSTRAINT schedules_estimate_window_needs_average"
        " CHECK ((estimate_window IS NOT NULL) = (estimate_basis IS NOT DISTINCT FROM"
        " 'rolling_avg'))"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE schedules DROP COLUMN estimate_window")
    op.execute(
        "UPDATE schedules SET later_estimate = 'statement_average'"
        " WHERE later_estimate = 'last_statement'"
    )
    op.execute(
        "UPDATE schedules SET estimate_basis = 'rolling_avg_3'"
        " WHERE estimate_basis IN ('rolling_avg', 'same_time_last_year', 'typed', 'none')"
    )
    _check("estimate_basis", BASES)
    _check("later_estimate", LATER)
