"""Proposals to edit an existing schedule. The schedule lock serializes its cards."""

import json
import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Unpack, cast, get_type_hints

from pydantic import TypeAdapter
from pydantic_core import to_jsonable_python
from sqlalchemy import Numeric, select
from sqlalchemy.orm import Session

from purser import crypto, schedule_lines, schedules, suggestions, tags
from purser.ledger import LedgerError
from purser.ledger.payees import named_payees
from purser.models import Account, ApiToken, Schedule, ScheduleLine, Suggestion
from purser.schedules import ScheduleEdit, ScheduleRuleEdit

UNCHANGED = "The proposal does not change the schedule."
CHANGED = "The schedule changed. Review the current schedule."
REPLACED = "A newer proposal replaced this change."
ENDED = "The schedule ended."
_REFERENCE_FIELDS = {
    "id",
    "account_id",
    "payee_id",
    "difference_account_id",
    "currency",
    "next_due",
    "created_at",
    "status",
    "ended_at",
    "source",
}
# The two amount choices, shown beside the settings they stand for.
_CHOICE_FIELDS = ("amount_from", "estimate_from", "estimate_count")
_EDIT_TYPES = {
    key: TypeAdapter(annotation)
    for key, annotation in get_type_hints(ScheduleEdit).items()
    if key not in ("lines", "tag_list")
}


def _columns(row: Schedule | ScheduleLine) -> dict[str, Any]:
    return {attribute.key: getattr(row, attribute.key) for attribute in row.__mapper__.column_attrs}


def _wire_value(schedule: Schedule, key: str, value: Any) -> Any:
    if isinstance(value, Decimal):
        column = schedule.__mapper__.column_attrs[key].columns[0]
        scale = column.type.scale if isinstance(column.type, Numeric) else None
        # Match PostgreSQL NUMERIC when MCP gives an amount with extra places.
        rounded = (
            value.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
            if scale is not None
            else value
        )
        return format(rounded, "f")
    return to_jsonable_python(value)


def fields(session: Session, schedule: Schedule, payee: str | None) -> dict[str, Any]:
    """Canonical rule fields, with stable IDs and plain decimal money strings."""
    values = {
        key: _wire_value(schedule, key, value)
        for key, value in _columns(schedule).items()
        if key not in _REFERENCE_FIELDS
    }
    choice = schedules.amount_fields(session, schedule)
    values.update({key: choice[key] for key in _CHOICE_FIELDS})
    values.update(schedule_lines._shape(schedule, session))
    for line in values["lines"]:
        line["amount"] = format(Decimal(line["amount"]), ".4f")
    values["payee"] = payee
    values["tags"] = [tag.name for tag in tags.ordered(schedule.tags)]
    return values


def _preview(
    session: Session,
    schedule: Schedule,
    edit: ScheduleEdit,
) -> tuple[dict[str, Any], dict[str, Any]]:
    current_payee = schedule.payee.name if schedule.payee else None
    before = fields(session, schedule, current_payee)
    draft = Schedule(**_columns(schedule), payee=schedule.payee)
    draft.tags = list(schedule.tags)
    draft.lines = [
        ScheduleLine(**_columns(line), account=line.account, tags=list(line.tags))
        for line in schedule.lines
    ]
    changes = edit.copy()
    lines = changes.pop("lines", None)
    on_difference = changes.pop("on_difference", None)
    difference_target = changes.pop("difference_target", None)
    difference_sent = changes.pop("difference_sent", False)
    # The card's own setting, refused in ``propose``.
    changes.pop("statement_close_day", None)
    changes.pop("statement_close_day_set", None)
    _, _, payee = schedules._configure_schedule(session, draft, **cast(ScheduleRuleEdit, changes))
    if payee is not None and payee != current_payee:
        named = session.scalars(named_payees(payee)).first()
        payee = named.name if named is not None else payee
    schedule_lines.configure(
        session,
        draft,
        lines=lines,
        on_difference=on_difference,
        difference_target=difference_target,
        difference_sent=difference_sent,
    )
    after = fields(session, draft, payee)
    keys = [key for key in after if after[key] != before[key]]
    return {key: before[key] for key in keys}, {key: after[key] for key in keys}


def _store_edit(edit: ScheduleEdit) -> dict[str, Any]:
    stored = {
        key: to_jsonable_python(value)
        for key, value in edit.items()
        if key not in ("lines", "tag_list")
    }
    if (sent := edit.get("tag_list")) is not None:
        stored["tag_ids"] = [str(tag.id) for tag in sent]
    if (lines := edit.get("lines")) is not None:
        stored["lines"] = [
            {
                "account_id": str(line.account.id),
                "amount": str(line.amount),
                "memo": line.memo,
                "takes_difference": line.takes_difference,
                "settled": line.settled,
                "from_loan_terms": line.from_loan_terms,
                "tag_ids": to_jsonable_python(line.tag_ids),
            }
            for line in lines
        ]
    return stored


def _ids(stored: list[str]) -> tuple[uuid.UUID, ...]:
    return tuple(uuid.UUID(tag_id) for tag_id in stored)


def _load_edit(session: Session, schedule: Schedule, stored: dict[str, Any]) -> ScheduleEdit:
    values = {
        key: _EDIT_TYPES[key].validate_python(value)
        for key, value in stored.items()
        if key not in ("lines", "tag_ids")
    }
    if "tag_ids" in stored:
        values["tag_list"] = tags.by_ids(session, _ids(stored["tag_ids"]))
    if "lines" in stored:
        owner = session.get(Account, schedule.account_id)
        assert owner is not None
        lines = []
        for line in stored["lines"]:
            account = session.get(Account, uuid.UUID(line["account_id"]))
            if account is None:
                raise LedgerError("A split line's account was removed.")
            account = schedule_lines._target(session, schedule_lines.target_of(account), owner)
            lines.append(
                schedule_lines.Line(
                    account,
                    Decimal(line["amount"]),
                    line["memo"],
                    line["takes_difference"],
                    line["settled"],
                    line["from_loan_terms"],
                    # None (a card from before line tags has none) keeps them.
                    _ids(line["tag_ids"]) if line.get("tag_ids") is not None else None,
                )
            )
        values["lines"] = lines
    return cast(ScheduleEdit, values)


def _open_card(session: Session, schedule_id: uuid.UUID) -> Suggestion | None:
    return session.scalar(
        select(Suggestion)
        .where(
            Suggestion.subject_schedule_id == schedule_id,
            Suggestion.kind == suggestions.KIND_SCHEDULE_UPDATE,
            Suggestion.status == suggestions.STATUS_OPEN,
        )
        .with_for_update()
    )


def propose(
    session: Session,
    *,
    schedule_id: uuid.UUID,
    token: ApiToken,
    note: str | None,
    edit: ScheduleEdit,
) -> Suggestion:
    schedules._require_write(token, "proposing a schedule change")
    if edit.get("statement_close_day_set"):
        raise LedgerError(
            "statement_close_day is the card's own setting, so a proposal does not carry it: "
            "set it on the card, or change the schedule directly"
        )
    schedule = schedules.get_schedule(session, schedule_id, lock=True)
    if schedule.status == "ended":
        raise LedgerError(ENDED)
    current, proposed = _preview(session, schedule, edit)
    if not proposed:
        raise LedgerError(UNCHANGED)
    comparison = json.dumps([current, proposed], sort_keys=True, separators=(",", ":"))
    fingerprint = f"schedule_update:{schedule.id}:{crypto.blind_index(comparison)}:"
    rejected = session.scalar(
        select(Suggestion.id)
        .where(
            Suggestion.subject_schedule_id == schedule.id,
            Suggestion.fingerprint.startswith(fingerprint),
            Suggestion.status == suggestions.STATUS_REJECTED,
        )
        .limit(1)
    )
    if rejected is not None:
        raise LedgerError("This change was already rejected.")
    note = (note or "").strip() or None
    if (existing := _open_card(session, schedule.id)) is not None:
        if (
            existing.draft["current"] == current
            and existing.draft["proposed"] == proposed
            and (existing.evidence or {}).get("note") == note
        ):
            return existing
        _withdraw(session, existing, reason=REPLACED, actor=token.id)
    return suggestions._create(
        session,
        kind=suggestions.KIND_SCHEDULE_UPDATE,
        source="agent",
        draft={
            "schedule_id": str(schedule.id),
            "current": current,
            "proposed": proposed,
            "_edit": _store_edit(edit),
        },
        fingerprint=f"{fingerprint}{uuid.uuid4()}",
        subject_schedule_id=schedule.id,
        subject_account_id=schedule.account_id,
        subject_payee_id=schedule.payee_id,
        counterparty_account_id=schedule.counterparty_account_id,
        evidence={"note": note} if note else None,
        confidence=None,
        detector=None,
        detector_version=None,
        actor_token_id=token.id,
        event_payload={"schedule_id": str(schedule.id)},
    )


def _withdraw(
    session: Session,
    row: Suggestion,
    *,
    reason: str,
    actor: uuid.UUID | None,
) -> None:
    if suggestions._withdraw_orphan(session, row, actor_token_id=actor, reason=reason):
        row.evidence = {**(row.evidence or {}), "withdrawal_reason": reason}
        session.flush()


def withdraw_changed(session: Session, schedule: Schedule, *, actor: uuid.UUID | None) -> None:
    row = _open_card(session, schedule.id)
    if row is None:
        return
    if schedule.status == "ended":
        _withdraw(session, row, reason=ENDED, actor=actor)
        return
    values = fields(session, schedule, schedule.payee.name if schedule.payee else None)
    if any(values[key] != before for key, before in row.draft["current"].items()):
        _withdraw(session, row, reason=CHANGED, actor=actor)


def withdrew(row: Suggestion) -> suggestions.SuggestionWithdrawn:
    reason = (row.evidence or {}).get("withdrawal_reason", CHANGED)
    return suggestions.SuggestionWithdrawn(f"schedule_change_withdrawn: {reason}")


def accept(session: Session, row: Suggestion, schedule: Schedule, token: ApiToken) -> Schedule:
    withdraw_changed(session, schedule, actor=token.id)
    if row.status != suggestions.STATUS_OPEN:
        raise withdrew(row)
    try:
        edit = _load_edit(session, schedule, row.draft["_edit"])
        current, proposed = _preview(session, schedule, edit)
    except LedgerError:
        current, proposed = {}, {}
    if (current, proposed) != (row.draft["current"], row.draft["proposed"]):
        _withdraw(session, row, reason=CHANGED, actor=token.id)
        raise withdrew(row)
    # It is decided before the edit can end the schedule during materialization.
    # This status and the rule update are committed together by the caller.
    row.status = suggestions.STATUS_ACCEPTED
    session.flush()
    return schedules.update_schedule(
        session, schedule_id=schedule.id, token=token, via_suggestion=row.id, **edit
    ).schedule


def submit(
    session: Session,
    *,
    schedule_id: uuid.UUID,
    token: ApiToken,
    propose_only: bool,
    note: str | None,
    **edit: Unpack[ScheduleEdit],
) -> schedules.UpdatedSchedule | Suggestion:
    if propose_only:
        return propose(session, schedule_id=schedule_id, token=token, note=note, edit=edit)
    return schedules.update_schedule(session, schedule_id=schedule_id, token=token, **edit)


def value_paths(prefix: str, names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        f"{prefix}draft.{side}.{name}" for side in ("current", "proposed") for name in names
    )


DESCRIPTION_FIELDS = ("name", "payee", "memo", "payee_match_texts[].text", "lines[].memo")
AMOUNT_FIELDS = ("amount", "within_amount", "lines[].amount")
