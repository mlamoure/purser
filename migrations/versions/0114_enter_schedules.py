"""Enable automatic schedule entry and preserve terms on already entered rows."""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.orm import Session, load_only, selectinload

from purser import crypto
from purser.models import Schedule, ScheduleLine, Suggestion, Transaction

revision: str = "0114"
down_revision: str | None = "0115"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _fixed_entry_terms(schedule: Schedule, bank_text: str | None) -> dict[str, Any]:
    """The entry format at this revision, before schedule lines gained a mark."""
    return {
        "amount_match": schedule.amount_match,
        "within_amount": None if schedule.within_amount is None else str(schedule.within_amount),
        "within_percent": None if schedule.within_percent is None else str(schedule.within_percent),
        "match_days": schedule.match_days,
        "payee_match": schedule.payee_match,
        "payee_match_text": bank_text,
        "estimated": schedule.amount_type == "estimated",
        "date_estimated": schedule.date_type == "estimated",
        "amount_adopted": False,
        "on_difference": schedule.on_difference,
        "difference_account_id": (
            None if schedule.difference_account_id is None else str(schedule.difference_account_id)
        ),
        "lines": [
            {
                "account_id": str(line.account_id) if line.account_id else None,
                "amount": str(line.amount),
                "memo": line.memo,
                "takes_difference": line.takes_difference,
            }
            for line in schedule.lines
        ],
    }


def upgrade() -> None:
    op.add_column("transactions", sa.Column("entry_terms_enc", sa.LargeBinary()))
    op.execute("UPDATE schedules SET autopost_policy = 'auto_post'")
    op.alter_column("schedules", "autopost_policy", server_default="auto_post")
    op.drop_constraint("schedules_autopost_policy_check", "schedules", type_="check")
    op.create_check_constraint(
        "schedules_autopost_policy_check",
        "schedules",
        "autopost_policy IN ('auto_post', 'wait_for_match')",
    )
    with Session(bind=op.get_bind()) as session:
        fixed_lines = selectinload(Schedule.lines).load_only(
            ScheduleLine.account_id,
            ScheduleLine.amount,
            ScheduleLine.memo,
            ScheduleLine.takes_difference,
        )
        rule_columns = load_only(
            Schedule.id,
            Schedule.amount_match,
            Schedule.within_amount,
            Schedule.within_percent,
            Schedule.match_days,
            Schedule.payee_match,
            Schedule.amount_type,
            Schedule.date_type,
            Schedule.on_difference,
            Schedule.difference_account_id,
        )
        owners = {
            row.id: row
            for row in session.scalars(sa.select(Schedule).options(rule_columns, fixed_lines))
        }
        # Read as this revision stores it: the model's column came with 0150.
        bank_texts = {
            row.id: None if row.enc is None else crypto.decrypt(bytes(row.enc))
            for row in session.execute(
                sa.text("SELECT id, payee_match_text_enc AS enc FROM schedules")
            )
        }
        for entry in session.scalars(
            sa.select(Transaction)
            .options(load_only(Transaction.schedule_id))
            .where(
                Transaction.schedule_id.is_not(None),
                Transaction.status == "pending",
                Transaction.superseded_by.is_(None),
            )
        ):
            assert entry.schedule_id is not None
            entry.entry_terms = _fixed_entry_terms(
                owners[entry.schedule_id], bank_texts[entry.schedule_id]
            )
        for suggestion in session.scalars(
            sa.select(Suggestion)
            .options(load_only(Suggestion.draft))
            .where(Suggestion.kind == "schedule", Suggestion.status == "open")
        ):
            if "autopost_policy" in suggestion.draft:
                suggestion.draft = {**suggestion.draft, "autopost_policy": "auto_post"}
        session.flush()


def downgrade() -> None:
    op.drop_constraint("schedules_autopost_policy_check", "schedules", type_="check")
    op.create_check_constraint(
        "schedules_autopost_policy_check",
        "schedules",
        "autopost_policy IN ('auto_post', 'wait_for_match', 'reminder_only')",
    )
    op.alter_column("schedules", "autopost_policy", server_default="wait_for_match")
    op.drop_column("transactions", "entry_terms_enc")
