"""Project ledger changes in the token's claim windows for this request."""

import json
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, get_args
from uuid import UUID

from sqlalchemy import LargeBinary, and_, func, or_, select, type_coerce
from sqlalchemy.orm import Session, aliased

from purser import audit, privacy, transaction_identity
from purser.admin import grants
from purser.agent_ui import requests
from purser.agent_ui.schemas import (
    ChangesOut,
    EntityKey,
    EntityKind,
    PanelChangesOut,
    Record,
    Ref,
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

_REFERENCE_KINDS = frozenset(get_args(EntityKind.__value__))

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
    "tag",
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
        "cleared",
        "cash_transaction_id",
        "closed_at",
        "color",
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
        "estimate_basis",
        "estimate_window",
        "later_estimate",
        "later_window",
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
        "payment_amount",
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
        "tags",
        "target",
        "tax_treatment",
        "transaction_id",
        "type",
    ]
)


def _fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            # A tag by its name, which is never withheld (#1728).
            key: [tag["name"] for tag in child] if key == "tags" else _fields(child)
            for key, child in value.items()
            if key in _VISIBLE_FIELDS
            # A reviewed edit's own record keeps only their ids.
            and (key != "tags" or all(isinstance(tag, dict) for tag in child))
            and (key != "cleared" or isinstance(child, bool))
        }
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
                        # A schedule's payment_amount is a sizing method, as in
                        # the ordinary schedule read.
                        ("amount" in key and key != "payment_amount")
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
            arguments={**args, "note": "Undo this manual transaction"},
        )
    if action == "transaction.split":
        if flat := _flat(session, before):
            return Undo(tool="unsplit_transaction", arguments={**args, "category": flat[1]})
        return None
    if action in {"transaction.categorize", "transaction.update", "transaction.correct"}:
        return _transaction_edit(session, entity_id, before, after, withheld)
    if action == "transaction.tags":
        return _tags_undo(entity_id, before, after)
    if action == "transaction.memo" and privacy.DESCRIPTION not in withheld:
        # The memo it replaced; set_memo with none removes an added one (decision 413).
        previous = before.get("memo")
        return Undo(
            tool="set_memo",
            arguments={**args, **({"memo": previous} if isinstance(previous, str) else {})},
        )
    return None


def _tags_undo(entity_id: UUID, before: dict[str, Any], after: dict[str, Any]) -> Undo | None:
    """The call that gives the transaction its earlier tags back. None when a
    split's lines are part of it: set_tags takes a tag off every line too."""
    was, now = ([t["id"] for t in side.get("tags", ())] for side in (before, after))
    add, remove = [t for t in was if t not in now], [t for t in now if t not in was]
    lines = after.get("lines", [])
    on_lines = {t["id"] for line in lines for t in line["tags"]}
    if before.get("lines", []) != lines or on_lines & set(remove) or not add + remove:
        return None
    return Undo(
        tool="set_tags",
        arguments={
            "transaction_ids": [str(entity_id)],
            **({"add": list(add)} if add else {}),
            **({"remove": list(remove)} if remove else {}),
        },
    )


def _overlapping_claims(
    session: Session,
    request_id: UUID,
    open_end: datetime,
) -> set[UUID]:
    claim = AgentRequestClaim
    other = aliased(AgentRequestClaim)
    # Closed and presently leased windows use the same half-open intervals.
    matching = (
        select(other.id)
        .join(AgentRequest, AgentRequest.id == other.request_id)
        .where(
            other.request_id != request_id,
            other.token_id == claim.token_id,
            other.claimed_at < func.coalesce(claim.ended_at, open_end),
            func.coalesce(other.ended_at, AgentRequest.lease_until) > claim.claimed_at,
        )
        .exists()
    )
    return set(session.scalars(select(claim.id).where(claim.request_id == request_id, matching)))


def _changed_counts(record: list[Record]) -> Counter[UUID | None]:
    entities: dict[UUID | None, set[tuple[str | None, UUID]]] = defaultdict(set)
    for item in record:
        key = (
            (item.entity_type, item.entity_id)
            if item.entity_id is not None
            else (None, item.audit_id)
        )
        entities[item.answer_id].add(key)
    return Counter({answer_id: len(keys) for answer_id, keys in entities.items()})


def _record(
    session: Session,
    windows: list[tuple[AgentRequestClaim, datetime]],
    token: ApiToken,
    withheld: set[str],
    assigned: dict[UUID, UUID | None],
) -> tuple[list[Record], Counter[UUID]]:
    claim_counts: Counter[UUID] = Counter()
    if not windows:
        return [], claim_counts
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
    starts = [claim.claimed_at for claim, _ in windows]
    labels: dict[tuple[str, UUID], str | None] = {}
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
        label = None
        if entity_id is not None and kind in _REFERENCE_KINDS:
            key = (kind, entity_id)
            if key not in labels:
                ref = Ref.model_validate({"kind": kind, "id": entity_id})
                resolved = requests._reference(session, ref, withheld=withheld)
                labels[key] = resolved.label if resolved else None
            label = labels[key]
        claim, _ = windows[bisect_right(starts, at) - 1]
        claim_counts[claim.id] += 1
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
        # A tag's own record is its name and description, never withheld.
        scrub: set[str] = set() if kind == "tag" else withheld
        result.append(
            Record(
                audit_id=audit_id,
                seq=seq,
                at=at,
                entity_type=kind,
                entity_id=entity_id,
                action=action,
                before=_scrub_values(before, scrub),
                after=_scrub_values(after, scrub),
                undo=undo,
                answer_id=assigned[claim.id],
                label=label,
            )
        )
    return result, claim_counts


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
    open_end = min(row.lease_until or now, now)
    windows = [(claim, claim.ended_at or open_end) for claim in requests._claims(session, row.id)]
    answers = session.scalars(
        select(AgentRequestEntry)
        .where(
            AgentRequestEntry.request_id == row.id,
            AgentRequestEntry.kind == "answer",
        )
        .order_by(AgentRequestEntry.seq.desc())
    ).all()
    answer_ids = {(entry.at, entry.author_token): entry.id for entry in answers}
    # A claim closes at its answer's timestamp. Earlier attempts that ended
    # without answering join that answer, or stay pending until there is one.
    next_answer = None
    assigned: dict[UUID, UUID | None] = {}
    answered_windows: dict[UUID, UUID] = {}
    overlapping = _overlapping_claims(session, row.id, open_end) if windows else set()
    overlap_answers: set[UUID] = set()
    for window, end in reversed(windows):
        if window.ended_by == "answer" and (answer_id := answer_ids.get((end, window.token_id))):
            next_answer = answer_id
            answered_windows[answer_id] = window.id
            if window.id in overlapping:
                overlap_answers.add(answer_id)
        assigned[window.id] = next_answer
    record, claim_counts = _record(session, windows, token, withheld, assigned)
    audited_payees = {item.entity_id for item in record if item.entity_type == "payee"}
    reported = []
    anchors = requests._context(session, row)[0] if privacy.AMOUNT in withheld else []
    known = requests._known_amounts(anchors, withheld)
    for entry in answers:
        answer_report = []
        for change in requests._reported_changes(session, entry):
            if change.kind == "payee":
                # An alias is reported by its audited source ID, even after merging.
                entity_id, label = change.id, None
                not_found = change.id not in audited_payees
            else:
                ref = Ref(kind=change.kind, id=change.id)
                resolved = requests._reference(session, ref, withheld=withheld)
                entity_id = resolved.id if resolved else change.id
                label = resolved.label if resolved else None
                not_found = resolved is None
            text = requests._text(change.note, withheld, known) or ""
            if privacy.AMOUNT in withheld:
                text = privacy.scrub_amounts(text)
            answer_report.append(
                ReportedChange(
                    kind=change.kind,
                    id=entity_id,
                    note=text,
                    label=label,
                    not_found=not_found,
                    answer_id=entry.id,
                )
            )
        if panel:
            requests._qualify_labels(session, answer_report, withheld=withheld)
        reported.extend(answer_report)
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
        overlap=bool(overlapping),
    )
    if not panel:
        return changes

    changed = _changed_counts(record)
    active = next((claim.id for claim, _ in windows if claim.ended_at is None), None)
    return PanelChangesOut(
        **changes.model_dump(),
        answer_record_counts={
            entry.id: claim_counts[answered_windows[entry.id]]
            if entry.id in answered_windows
            else 0
            for entry in answers
        },
        active_record_count=claim_counts[active] if active is not None else 0,
        answer_changed={entry.id: changed[entry.id] for entry in answers},
        active_changed=changed[None],
        overlap_answers=[entry.id for entry in answers if entry.id in overlap_answers],
    )
