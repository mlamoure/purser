"""Project ledger changes in the token's claim windows for this request."""

import json
from bisect import bisect_left
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import LargeBinary, and_, func, or_, select, type_coerce
from sqlalchemy.orm import Session, aliased

from purser import audit, privacy, transaction_identity
from purser.admin import grants
from purser.agent_ui import requests
from purser.agent_ui.schemas import (
    Change,
    ChangesOut,
    EntityKey,
    PanelChangesOut,
    Record,
    ReportedChange,
    Undo,
)
from purser.core.ledger import Origin
from purser.models import (
    Account,
    AgentRequest,
    AgentRequestClaim,
    AgentRequestEntry,
    ApiToken,
    AuditLog,
)

# Audit details are an administrative surface. Each non-admin projection
# uses only ledger records already visible to a principal with read scope.
_PUBLIC_ENTITIES = {
    "transaction",
    "account",
    "budget",
    "schedule",
    "rule",
    "category",
    "position",
    "position_event",
    "holding",
    "asset",
    "lot",
    "payee",
    "match",
    "merge",
}
_VISIBLE_FIELDS = frozenset(
    [
        "action",
        "after",
        "before",
        "lines",
        "month_amounts",
        "removed",
        "account",
        "account_id",
        "account_path",
        "active",
        "amount",
        "amount_type",
        "amount_min",
        "amount_max",
        "amount_exact",
        "archived_at",
        "as_of",
        "at",
        "balance",
        "booked_on",
        "budget",
        "budget_id",
        "category",
        "category_id",
        "category_path",
        "cash_transaction_id",
        "closed_at",
        "counterparty_account_id",
        "cost_basis",
        "created_at",
        "currency",
        "date",
        "description",
        "direction",
        "dtstart",
        "effective_from",
        "ended_at",
        "event_id",
        "field",
        "holdings_source",
        "id",
        "investment_group",
        "investment_kind",
        "kind",
        "lot_id",
        "market_value",
        "memo",
        "name",
        "next_due",
        "note",
        "occurrence_date",
        "origin",
        "path",
        "payee",
        "payee_id",
        "period",
        "postings",
        "price",
        "prior_status",
        "quantity",
        "reason",
        "replacement_id",
        "reversal_id",
        "rrule",
        "schedule_id",
        "shares",
        "source",
        "start",
        "status",
        "symbol",
        "target",
        "tax_treatment",
        "transaction_id",
        "type",
    ]
)


def _fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _fields(child) for key, child in value.items() if key in _VISIBLE_FIELDS}
    if isinstance(value, list):
        return [_fields(child) for child in value]
    return value


def _scrub_values(value: Any, withheld: set[str]) -> Any:
    if isinstance(value, dict):
        return {
            key: _scrub_values(child, withheld)
            for key, child in value.items()
            if not (
                (
                    privacy.AMOUNT in withheld
                    and (
                        "amount" in key
                        or key in {"balance", "cost_basis", "market_value", "price", "target"}
                    )
                )
                or (
                    privacy.DESCRIPTION in withheld
                    and key in {"description", "memo", "name", "note"}
                )
                or (privacy.PAYEE in withheld and key in {"payee", "payee_id"})
            )
        }
    if isinstance(value, list):
        return [_scrub_values(child, withheld) for child in value]
    if isinstance(value, str) and privacy.AMOUNT in withheld and not _is_uuid(value):
        scrubbed = privacy.scrub_amounts(value)
        if scrubbed != value:
            privacy.note(left_out={privacy.AMOUNT})
        return scrubbed
    return value


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _flat(
    session: Session,
    shape: dict[str, Any],
) -> tuple[UUID, str, Decimal, str] | None:
    postings = shape.get("postings")
    if not isinstance(postings, list) or len(postings) != 2:
        return None
    legs: dict[UUID, tuple[Decimal, str]] = {}
    for posting in postings:
        if not isinstance(posting, dict):
            return None
        try:
            account_id = UUID(posting["account_id"])
            legs[account_id] = (Decimal(posting["amount"]), posting["currency"])
        except (KeyError, ValueError, TypeError, InvalidOperation):
            return None
    accounts = session.scalars(select(Account).where(Account.id.in_(legs))).all()
    if len(accounts) != 2 or accounts[0].is_virtual == accounts[1].is_virtual:
        return None
    category, cash = accounts if accounts[0].is_virtual else accounts[::-1]
    amount, currency = legs[cash.id]
    return cash.id, category.path, amount, currency


def _category(shape: dict[str, Any]) -> str | None:
    direct = shape.get("category") or shape.get("category_path")
    return direct if isinstance(direct, str) else None


def _transaction_edit(
    session: Session,
    transaction_id: UUID,
    before: dict[str, Any],
    after: dict[str, Any],
    withheld: set[str],
) -> Undo | None:
    if after.get("payee_selected") or any(
        before.get(field) != after.get(field) for field in ("date", "status", "payee")
    ):
        return None
    args: dict[str, Any] = {"transaction_id": str(transaction_id)}
    if before.get("description") != after.get("description"):
        # Bank text is not edited by hand (decision 413): nothing to undo with.
        return None
    old_category: str | None
    new_category: str | None
    if "postings" in before or "postings" in after:
        old, new = _flat(session, before), _flat(session, after)
        if old is None or new is None or old[0] != new[0] or old[3] != new[3]:
            return None
        _, old_category, old_amount, _ = old
        _, new_category, new_amount, _ = new
        if old_amount != new_amount:
            if privacy.AMOUNT in withheld:
                return None
            args["amount"] = str(old_amount)
    else:
        old_category, new_category = _category(before), _category(after)
        if before.get("amount") != after.get("amount"):
            return None
    if old_category and new_category and old_category != new_category:
        args["category"] = old_category
    if len(args) > 1:
        return Undo(tool="update_transaction", arguments=args)
    return None


def _budget_undo(
    entity_id: UUID | None,
    after: dict[str, Any],
    withheld: set[str],
) -> Undo | None:
    if entity_id is None or privacy.AMOUNT in withheld:
        return None
    lines = after.get("lines")
    if not isinstance(lines, list) or not lines:
        return None
    restore = []
    for line in lines:
        # Only an overwritten version contains the complete old target.
        if not isinstance(line, dict) or line.get("action") != "changed":
            return None
        previous = line.get("before")
        if not isinstance(previous, dict) or not isinstance(previous.get("amount"), str):
            return None
        if previous.get("period") == "monthly" and "month_amounts" not in previous:
            return None
        restore.append(
            {
                "category": line["category"],
                "effective_from": line["effective_from"],
                **previous,
            }
        )
    return Undo(tool="save_budget", arguments={"budget": str(entity_id), "lines": restore})


def _undo(
    session: Session,
    action: str,
    entity_id: UUID | None,
    before: dict[str, Any],
    after: dict[str, Any],
    withheld: set[str],
    *,
    original_revision: bool,
) -> Undo | None:
    if action == "budget.lines":
        return _budget_undo(entity_id, after, withheld)
    if action == "asset.value_change" and isinstance(tx_id := after.get("transaction_id"), str):
        return Undo(tool="reverse_value_change", arguments={"transaction_id": tx_id})
    if action == "position.record" and isinstance(event_id := after.get("event_id"), str):
        return Undo(tool="reverse_position_event", arguments={"event_id": event_id})
    if entity_id is None or not action.startswith("transaction."):
        return None
    args: dict[str, Any] = {"transaction_id": str(entity_id)}
    if action in {"transaction.void", "transaction.void_posted", "transaction.void_recorded"}:
        return Undo(tool="void_transaction", arguments={**args, "restore": True})
    if (
        action == "transaction.create"
        and original_revision
        and after.get("origin")
        in {
            Origin.AGENT,
            Origin.HUMAN,
        }
    ):
        return Undo(
            tool="void_transaction",
            arguments={**args, "reason": "other", "note": "Undo this manual transaction"},
        )
    if action == "transaction.split":
        if flat := _flat(session, before):
            return Undo(tool="unsplit_transaction", arguments={**args, "category": flat[1]})
        return None
    if action in {"transaction.categorize", "transaction.update", "transaction.correct"}:
        return _transaction_edit(session, entity_id, before, after, withheld)
    if action == "transaction.memo" and privacy.DESCRIPTION not in withheld:
        # The memo it replaced; set_memo with none removes an added one (decision 413).
        previous = before.get("memo")
        return Undo(
            tool="set_memo",
            arguments={**args, **({"memo": previous} if isinstance(previous, str) else {})},
        )
    return None


def _window_end(
    claim: AgentRequestClaim,
    request: AgentRequest,
    now: datetime,
) -> datetime:
    if claim.ended_at is not None:
        return claim.ended_at
    return min(request.lease_until or now, now)


def _has_overlap(
    session: Session,
    request_id: UUID,
    windows: list[tuple[AgentRequestClaim, datetime]],
) -> bool:
    other = aliased(AgentRequestClaim)
    if not windows:
        return False
    # Closed and presently leased windows use the same half-open intervals.
    matching = or_(
        *(
            and_(
                other.token_id == claim.token_id,
                other.claimed_at < end,
                func.coalesce(other.ended_at, AgentRequest.lease_until) > claim.claimed_at,
            )
            for claim, end in windows
        )
    )
    return (
        session.execute(
            select(other.id)
            .join(AgentRequest, AgentRequest.id == other.request_id)
            .where(other.request_id != request_id, matching)
            .limit(1)
        ).first()
        is not None
    )


def _record(
    session: Session,
    windows: list[tuple[AgentRequestClaim, datetime]],
    token: ApiToken,
    withheld: set[str],
) -> list[Record]:
    if not windows:
        return []
    # The OR terms are ranges over audit_log_actor_at (actor_token_id, at).
    in_window = or_(
        *(
            and_(
                AuditLog.actor_token_id == claim.token_id,
                AuditLog.at >= claim.claimed_at,
                AuditLog.at < end,
            )
            for claim, end in windows
        )
    )
    query = (
        select(
            AuditLog.id,
            AuditLog.seq,
            AuditLog.at,
            AuditLog.entity_type,
            AuditLog.entity_id,
            AuditLog.action,
            type_coerce(AuditLog.before_after, LargeBinary),
        )
        .where(
            in_window,
            AuditLog.kind == audit.KIND_CHANGE,
            AuditLog.entity_type != "agent_request",
        )
        .order_by(*audit.oldest_first())
    )
    if not grants.acts_as_admin(session, token):
        # Access and configuration rows are the audit log's, which only an
        # administrator in the browser opens (decision 378).
        query = query.where(AuditLog.entity_type.in_(_PUBLIC_ENTITIES))
    rows = session.execute(query).all()
    public_ids = transaction_identity.references(
        session,
        {row.entity_id for row in rows if row.entity_type == "transaction" and row.entity_id},
    )
    result = []
    for audit_id, seq, at, kind, entity_id, action, ciphertext in rows:
        raw = requests.plaintext(session, ciphertext)
        shape = json.loads(raw) if raw else {}
        original_revision = False
        if kind == "transaction" and entity_id is not None:
            public_id = public_ids.get(entity_id)
            original_revision = entity_id == public_id
            entity_id = public_id or entity_id
        before, after = _fields(shape.get("before")), _fields(shape.get("after"))
        if kind == "position":
            kind = "holding"
        undo = _undo(
            session,
            action,
            entity_id,
            shape.get("before") or {},
            shape.get("after") or {},
            withheld,
            original_revision=original_revision,
        )
        if undo is not None and undo.arguments != _scrub_values(undo.arguments, withheld):
            undo = None
        result.append(
            Record(
                audit_id=audit_id,
                seq=seq,
                at=at,
                entity_type=kind,
                entity_id=entity_id,
                action=action,
                before=_scrub_values(before, withheld),
                after=_scrub_values(after, withheld),
                undo=undo,
            )
        )
    return result


def get(
    session: Session,
    request_id: UUID,
    token: ApiToken,
    *,
    withheld: set[str] | None = None,
    panel: bool = False,
) -> ChangesOut:
    withheld = withheld or set()
    row = requests._row(session, request_id)
    now = requests._instant(session)
    windows = [
        (claim, _window_end(claim, row, now))
        for claim in session.scalars(
            select(AgentRequestClaim).where(
                AgentRequestClaim.request_id == row.id,
            )
        )
    ]
    record = _record(session, windows, token, withheld)
    answers = session.scalars(
        select(AgentRequestEntry)
        .where(
            AgentRequestEntry.request_id == row.id,
            AgentRequestEntry.kind == "answer",
        )
        .order_by(AgentRequestEntry.seq.desc())
    ).all()
    reported = []
    anchors = requests._context(session, row)[0] if privacy.AMOUNT in withheld else []
    known = requests._known_amounts(anchors, withheld)
    for entry in answers:
        raw = requests.plaintext(session, entry.changes_enc)
        for item in json.loads(raw) if raw is not None else ():
            change = Change.model_validate(item)
            resolved = requests._reference(session, change, withheld=withheld)
            text = requests._text(change.note, withheld, known) or ""
            if privacy.AMOUNT in withheld:
                text = privacy.scrub_amounts(text)
            reported.append(
                ReportedChange(
                    kind=change.kind,
                    id=resolved.id if resolved else change.id,
                    note=text,
                    label=resolved.label if resolved else None,
                    not_found=resolved is None,
                    answer_id=entry.id,
                )
            )
    known_ids: set[tuple[str, UUID]] = {(item.kind, item.id) for item in reported}
    unreported = []
    for item in record:
        if item.entity_id is not None and (item.entity_type, item.entity_id) not in known_ids:
            unreported.append(EntityKey(kind=item.entity_type, id=item.entity_id))
            known_ids.add((item.entity_type, item.entity_id))
    changes = ChangesOut(
        reported=reported,
        record=record,
        unreported=unreported,
        overlap=_has_overlap(session, row.id, windows),
    )
    if not panel:
        return changes

    answer_ids = {(entry.at, entry.author_token): entry.id for entry in answers}
    record_times = sorted(item.at for item in record)
    answer_record_counts: dict[UUID, int] = {}
    active_record_count = 0
    # Each request has at most one claim window at a time. The answer and its
    # window close at the same instant, so earlier attempts stay in the thread
    # record without being counted in a later answer's footer.
    for window, end in windows:
        count = bisect_left(record_times, end) - bisect_left(record_times, window.claimed_at)
        if window.ended_at is None:
            active_record_count = count
        elif window.ended_by == "answer" and (answer_id := answer_ids.get((end, window.token_id))):
            answer_record_counts[answer_id] = count
    return PanelChangesOut(
        **changes.model_dump(),
        answer_record_counts=answer_record_counts,
        active_record_count=active_record_count,
    )
