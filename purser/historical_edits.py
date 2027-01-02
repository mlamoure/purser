"""Reviewed corrections of posted ledger entries (DESIGN §3.3).

The preview exercises the same correction, unmerge and matching operations as
the apply, inside a rolled-back savepoint. The receipt keeps each source and
its inverse; original import rows and their raw envelopes remain available.
"""

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session

from purser import (
    audit,
    balances,
    events,
    hand_entries,
    ledger,
    lineage,
    locks,
    matching,
    merges,
    splits,
    tags,
    transaction_identity,
    transfers,
    voids,
)
from purser.core import ledger as core
from purser.core import matching as match_rules
from purser.models import (
    ApiToken,
    HistoricalEdit,
    HistoricalEditFragment,
    MergeEntry,
    Schedule,
    Suggestion,
    Transaction,
    TransactionVoid,
)

UID = uuid.UUID


class StaleEdit(ledger.LedgerError):
    """The reviewed entries or the edit have changed."""


class EditLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: str
    amount: Decimal = Field(decimal_places=4, max_digits=20)
    memo: str | None = Field(default=None, max_length=splits.MAX_MEMO_CHARS)
    takes_difference: bool | None = None
    backing_ids: list[UID] = Field(default_factory=list, max_length=splits.MAX_BACKING_ROWS)
    tags: list[str] | None = Field(
        default=None,
        description="the line's tags, each an id or a name. Left out, the line keeps the tags "
        "of the one it replaces; an empty list removes them",
    )


class HistoricalEditIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str | None = None
    amount: Decimal | None = Field(default=None, decimal_places=4, max_digits=20)
    date: date_type | None = None
    payee: str | None = None
    # No description: it is the bank's text, not edited by hand (decision 413).
    category: str | None = None
    lines: list[EditLine] | None = Field(default=None, min_length=2, max_length=splits.MAX_LINES)
    source_ids: list[UID] = Field(default_factory=list, max_length=splits.MAX_LINES)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def _head(session: Session, row_id: UID) -> Transaction:
    return ledger.get_transaction(session, lineage.current_rows(session, [row_id])[row_id])


def _children(session: Session, tx: Transaction) -> list[Transaction]:
    if not (transfers.is_transfer(tx) or splits.is_split(tx)):
        return []
    return list(
        session.scalars(
            select(Transaction)
            .where(
                Transaction.superseded_by == tx.id,
                Transaction.status == "void",
                transfers.linked_original_clause(),
            )
            .order_by(Transaction.id)
        )
    )


def _snapshot(row: Transaction) -> dict[str, Any]:
    return {
        "transaction_id": str(row.id),
        "date": str(row.date),
        "description": row.description,
        "payee": row.payee.name if row.payee else None,
        "status": row.status,
        "superseded_by": str(row.superseded_by) if row.superseded_by else None,
        "postings": [
            {
                "account": str(p.account.path),
                "amount": str(p.amount),
                "currency": p.currency.strip(),
                "memo": p.memo,
                "takes_difference": p.takes_difference,
                # Only when it has any: a receipt from before tags still agrees.
                **({"tags": sorted(str(t.tag_id) for t in p.tag_links)} if p.tag_links else {}),
            }
            for p in sorted(row.postings, key=lambda p: p.id)
        ],
    }


@dataclass
class Impact:
    affected: dict[UID, Transaction] = field(default_factory=dict)
    remove: dict[UID, dict[str, Any]] = field(default_factory=dict)
    keep_lines: dict[int, UID] = field(default_factory=dict)
    keep_legacy: dict[int, list[UID]] = field(default_factory=dict)
    memo_edits: dict[UID, str | None] = field(default_factory=dict)
    relationships: list[Any] = field(default_factory=list)

    def removes(self, kind: str, key: UID, ids: list[UID]) -> None:
        self.remove[key] = {
            "id": str(key),
            "kind": kind,
            "transaction_ids": sorted({str(i) for i in ids}),
        }


def _own(session: Session, tx: Transaction, account: str | None) -> Any:
    own = splits.own_leg(tx)
    if own is not None:
        if account and ledger.resolve_account(session, account).id != own.account_id:
            raise ledger.LedgerError(f"the entry belongs to {own.account.path}")
        return own
    leg = transfers._perspective_leg(session, tx, account)
    if leg.account.is_virtual:
        raise ledger.LedgerError("choose a real register account as the perspective")
    return leg


def _settlement_changes(
    session: Session,
    row: Transaction,
    expected: Transaction,
    edit: HistoricalEditIn,
    own: Any,
    bank_changed: bool,
) -> bool:
    if bank_changed:
        # An estimated bill can already accept a range of actual amounts.
        # Keep a correction inside the schedule's chosen tolerance on its
        # original side; a changed direction or an out-of-window date is new.
        rule = (
            matching.amount_match_rule(session.get(Schedule, expected.schedule_id))
            if expected.schedule_id
            else None
        )
        if rule is None:
            return True
        if (
            edit.date
            and edit.date != row.date
            and abs((edit.date - expected.date).days) > rule.days
        ):
            return True
        if edit.amount is not None and own is not None and edit.amount != own.amount:
            expected_leg = matching._match_input(expected, own.account_id)
            if (
                expected_leg is None
                or edit.amount * expected_leg.amount <= 0
                or not match_rules.within_tolerance(
                    rule, expected_leg.amount, edit.amount - expected_leg.amount
                )
            ):
                return True
    if own is None or not (edit.category or edit.lines):
        return False
    # A split is matched through its own deposit. A transfer can match
    # either side, and a transfer expected can name a particular counterparty.
    real_ids = {p.account_id for p in row.postings if not p.account.is_virtual}
    if row.split_account_id:
        real_ids = {row.split_account_id}
    shared = real_ids & {p.account_id for p in expected.postings if not p.account.is_virtual}
    target = core.parse_transfer_target(edit.category) if edit.category else None
    next_ids = {own.account_id}
    if target:
        next_ids.add(ledger.resolve_account(session, target).id)
    if not shared.intersection(next_ids):
        return True
    expected_ids = {p.account_id for p in expected.postings if not p.account.is_virtual}
    if len(expected_ids) != 2:
        return False
    # A transfer expected can be settled by one bank side alone. Preserve
    # that valid relationship unless a named counterparty is lost or changed.
    return (len(next_ids) == 2 or expected_ids <= real_ids) and expected_ids != next_ids


def _line_positions(
    before: list[dict[str, Any]], after: list[EditLine], target_ids: list[UID]
) -> dict[int, int]:
    """Pair existing account lines to their replacements. Reserve exact memo
    matches across the whole split before assigning renamed or moved lines."""
    candidates = {
        old: [
            new
            for new, item in enumerate(after)
            if target_ids[new] == line["account_id"]
            and item.amount == line["amount"]
            and (
                "backing_ids" not in item.model_fields_set
                or set(item.backing_ids) == set(line.get("backing_ids", []))
            )
        ]
        for old, line in enumerate(before)
        if line["kind"] == "account"
    }
    chosen: dict[int, int] = {}
    for stage in ("memo", "position", "unique"):
        for old, matches in candidates.items():
            if old in chosen:
                continue
            available = [new for new in matches if new not in chosen.values()]
            if stage == "memo":
                available = [new for new in available if after[new].memo == before[old]["memo"]]
            if stage == "position":
                available = [new for new in available if new == old]
            if len(available) == 1:
                chosen[old] = available[0]
            elif stage == "unique" and available and before[old].get("backing_ids"):
                raise ledger.LedgerError(
                    "several equal lines could hold this match; specify their backing IDs"
                )
    return chosen


def _inspect(session: Session, anchor: UID, edit: HistoricalEditIn) -> Impact:
    if not any(
        value is not None
        for value in (
            edit.amount,
            edit.date,
            edit.payee,
            edit.category,
            edit.lines,
        )
    ):
        raise ledger.LedgerError("supply a change to preview")
    if edit.category is not None and edit.lines is not None:
        raise ledger.LedgerError("choose a category or supply split lines")
    if edit.source_ids and (edit.lines is None or edit.amount is None):
        raise ledger.LedgerError(
            "reassembling fragments needs the intended deposit and split lines"
        )
    if edit.date and (problem := core.date_range_problem(edit.date)):
        raise ledger.LedgerError(problem)
    backing = [i for line in edit.lines or [] for i in line.backing_ids]
    sources = [anchor, *edit.source_ids]
    original = ledger.get_transaction(session, anchor)
    legacy_ids = {r.id for r in splits.current_backers(session, original)}
    ids = [*sources, *(i for i in dict.fromkeys(backing) if i not in legacy_ids)]
    if len(set(sources)) != len(sources) or set(sources).intersection(backing):
        raise ledger.LedgerError("each source and backing ID must be distinct")
    if len(backing) > splits.MAX_BACKING_ROWS:
        raise ledger.LedgerError("too many backing rows")
    result = Impact()
    source_ids = [anchor, *edit.source_ids]
    roots = lineage.lineage_roots(session, source_ids)
    rows = [ledger.get_transaction(session, i) for i in ids]
    targets = [
        ledger.resolve_account(session, core.parse_transfer_target(line.category) or line.category)
        for line in edit.lines or []
    ]
    for row in rows:
        if (
            _head(session, row.id).id != row.id
            or row.superseded_by is not None
            or row.status not in matching.MATCHABLE_STATUSES
        ):
            raise StaleEdit("a selected entry changed; read its current entry and preview again")
        ledger.refuse_corrected(session, row)
        result.affected[row.id] = row
    for index, row in enumerate(rows[: len(source_ids)]):
        if row.status != "posted":
            raise ledger.LedgerError("historical edits require posted source entries")
        if ledger.has_system_leg(row.postings) and not ledger.has_clearing_leg(row.postings):
            raise ledger.LedgerError("this system entry is corrected through its owning operation")
        if not any(p.amount for p in row.postings):
            raise ledger.LedgerError(
                "this fragment was already absorbed; undo its edit to restore it"
            )
        if edit.source_ids:
            root = ledger.get_transaction(session, roots[row.id])
            children = _children(session, row)
            if root.origin != "import" and not any(c.origin == "import" for c in children):
                raise ledger.LedgerError("reassembly requires imported source entries")
            own = _own(session, row, edit.account)
            if own.account_id != _own(session, rows[0], edit.account).account_id:
                raise ledger.LedgerError("all fragments must have a leg on the deposit account")
        children = _children(session, row)
        own = (
            _own(session, row, edit.account)
            if edit.amount is not None or edit.lines or edit.category
            else None
        )
        amount_change = own is not None and edit.amount is not None and edit.amount != own.amount
        bank_changed = bool(index or amount_change or (edit.date and edit.date != row.date))
        logical = splits.describe_lines(session, row)
        positions = (
            _line_positions(logical, edit.lines, [t.id for t in targets])
            if edit.lines and not index
            else {}
        )
        if children:
            result.affected.update((c.id, c) for c in children)
            if transfers.is_transfer(row):
                same_side = (
                    bool(ref := core.parse_transfer_target(edit.category or ""))
                    and ledger.resolve_account(session, str(ref)).id
                    in {p.account_id for p in row.postings if p is not own}
                    and len(row.postings) == 2
                )
                if bank_changed or (edit.category and not same_side) or edit.lines:
                    result.removes("transfer", row.id, [row.id, *(c.id for c in children)])
            elif bank_changed or edit.category or edit.lines:
                kept: set[UID] = set()
                if not bank_changed:
                    for old, new in positions.items():
                        if keys := logical[old].get("legacy_backing_ids"):
                            result.keep_legacy[new] = keys
                            kept.update(keys)
                released = [c.id for c in children if c.id not in kept]
                if released:
                    result.removes("legacy_backing", row.id, [row.id, *released])
        for match in matching._live_matches_on_lineage(session, [row]).get(row.id, []):
            result.relationships.append((match.id, match.state))
            result.affected[match.expected_id] = ledger.get_transaction(session, match.expected_id)
            # Unlinking a merge-created transfer voids the transfer itself.
            # Its settlement must be shown and journaled even when the
            # corrected amount still fits the expected entry's schedule.
            transfer_removed = (
                row.id in result.remove
                and result.remove[row.id]["kind"] == "transfer"
                and transfers._was_merge_created(session, row.id)
            )
            if (
                index
                or transfer_removed
                or _settlement_changes(
                    session, row, result.affected[match.expected_id], edit, own, bank_changed
                )
            ):
                ids = [row.id, match.expected_id, match.posted_id]
                result.removes("settlement", match.id, ids)
                result.affected.update((i, ledger.get_transaction(session, i)) for i in ids)
        held = merges.merge_of_rows(session, [row.id]).get(row.id)
        if held is not None:
            _include_merge(
                session, result, held, detach=bool(bank_changed or edit.category or edit.lines)
            )
        used_entries: set[UID] = set()
        for position, line in enumerate(logical):
            key = line.get("merge_id")
            if key is None:
                continue
            record = merges.get_merge(session, key)
            keep = not index and not edit.category
            if keep and edit.lines is not None:
                keep = position in positions
                if keep:
                    new = positions[position]
                    result.keep_lines[new] = key
                    split_root = lineage.correction_roots(session, [row.id])[row.id]
                    entries = [
                        e
                        for e in record.entries
                        if e.split_root == split_root
                        and e.amount == -line["amount"]
                        and e.id not in used_entries
                    ]
                    if entries:
                        entry = next((e for e in entries if e.memo == line["memo"]), entries[0])
                        used_entries.add(entry.id)
                        if entry.memo != edit.lines[new].memo:
                            result.memo_edits[entry.id] = edit.lines[new].memo
            _include_merge(session, result, record, detach=not keep)
    for backer in set(backing):
        backer_positions = [
            n for n, line in enumerate(edit.lines or []) for i in line.backing_ids if i == backer
        ]
        if len(backer_positions) > 1:
            held_ids = {result.keep_lines.get(n) for n in backer_positions}
            if (
                len(set(backer_positions)) != len(backer_positions)
                or None in held_ids
                or len(held_ids) != 1
                or held_ids & result.remove.keys()
            ):
                raise ledger.LedgerError("a new backing ID can match only one line")
    return result


def _lock_related(session: Session, rows: list[Transaction], account_ids: set[UID]) -> None:
    locks.lock_accounts(session, account_ids)
    # Match confirmation takes the expected row before the bank correction
    # chain. Acquire all expecteds first, then bank roots in stable order.
    related = matching._live_matches_on_lineage(session, rows)
    expected = {m.expected_id for group in related.values() for m in group}
    expected.update(r.id for r in rows if r.status == "expected")
    ledger.lock_rows(session, [ledger.get_transaction(session, i) for i in expected])
    roots = lineage.correction_roots(session, [r.id for r in rows if r.id not in expected])
    for root in sorted(set(roots.values())):
        matching.lock_bank_line(session, root)


def _include_merge(session: Session, result: Impact, record: Any, *, detach: bool) -> None:
    detail = merges.describe(session, record)
    result.relationships.append(detail)
    ids = [UID(item["transaction_id"]) for item in detail["entries"] + detail["rows"]]
    result.affected.update((i, ledger.get_transaction(session, i)) for i in ids)
    if detach:
        result.removes("merge", record.id, ids)


def _restore_merge_spec(session: Session, key: UID) -> dict[str, Any]:
    record = merges.get_merge(session, key)
    heads = lineage.current_rows(session, [e.split_root for e in record.entries])
    entries = []
    for head_id in sorted(set(heads.values())):
        for e in merges.split_entries(session, ledger.get_transaction(session, head_id)):
            if e.merge_id == key:
                entries.append(
                    {
                        "id": str(head_id),
                        "account": str(e.account.id),
                        "amount": str(e.amount),
                        "memo": e.memo,
                    }
                )
    return {
        "original_id": str(record.id),
        "automatic": record.automatic,
        "converted": record.converted,
        "suggestion": str(record.suggestion_id) if record.suggestion_id else None,
        "kind": record.kind,
        "account": str(record.account_id),
        "entries": entries,
        "rows": [str(r.id) for r in merges.record_rows(session, record)],
    }


def _correct(
    session: Session,
    row: Transaction,
    token: ApiToken,
    specs: list[core.PostingSpec],
    split: UID | None,
    edit: HistoricalEditIn | None = None,
    *,
    description: str | None = None,
) -> Transaction:
    """``description``: bank text the ledger itself rewrites (an import's
    override); no person's edit carries one (decision 413)."""
    children = _children(session, row)
    tags_before = tags.snapshots(session, [row.id])[row.id]
    head = ledger.reverse_and_replace_with_specs(
        session,
        tx=row,
        token=token,
        replacement_specs=specs,
        split_account_id=split,
        date=edit.date if edit else None,
        description=description,
        payee_name=edit.payee if edit else None,
        origin=core.Origin(row.origin)
        if edit and not (edit.lines or edit.category or edit.amount is not None)
        else None,
        action="transaction.historical_correction",
        audit_extra={
            "category_selected": bool(edit and edit.category),
            **({"payee_selected": True} if edit and edit.payee is not None else {}),
        },
    )
    chosen = bool(edit and edit.lines)
    tags.record_line_changes(session, head.id, tags_before, token.id, chosen=chosen)
    legs = hand_entries.flat_category(head) if edit and edit.category else None
    if legs is not None and not hand_entries.is_categorized(head):
        # The person took the category back. A category this edit names is read
        # from its audit row instead, which its Undo steps past.
        hand_entries.keep_choice(session, head, legs[1].account)
    # The linked bank originals follow the corrected transfer/split, so the
    # existing unlink operation can still restore them on their bank dates.
    head.entered_on = row.entered_on
    splits.carry_folded(session, children, head)
    return head


def _postings(
    session: Session, row: Transaction, edit: HistoricalEditIn, impact: Impact
) -> tuple[list[core.PostingSpec], UID | None]:
    if edit.amount is None and edit.category is None and edit.lines is None:
        return ledger._specs_of(row), row.split_account_id
    own = _own(session, row, edit.account)
    amt = core.quantize(edit.amount if edit.amount is not None else own.amount)
    currency = own.currency.strip()
    if edit.lines is not None:
        if sum(bool(line.takes_difference) for line in edit.lines) > 1:
            raise ledger.LedgerError("choose one category line to take the difference")
        requested: list[core.PostingSpec] = []
        written: list[tuple[str, Decimal, str | None]] = []
        for n, line in enumerate(edit.lines):
            ref = core.parse_transfer_target(line.category)
            target = ledger.resolve_account(session, ref or line.category)
            if bool(ref) == target.is_virtual:
                raise ledger.LedgerError(
                    "write account lines in brackets and categories without brackets"
                )
            ledger.refuse_system_account(target)
            if target.currency.strip() != currency and not target.is_virtual:
                raise ledger.LedgerError("currency mismatch (v1 has no FX)")
            ledger.check_category_currency(currency, target)
            if target.id == own.account_id or not line.amount:
                raise ledger.LedgerError("a split line must be nonzero and name another account")
            if line.takes_difference and ref:
                raise ledger.LedgerError("only a category line takes the difference")
            if line.backing_ids and not ref:
                raise ledger.LedgerError("only account lines have backing")
            path = f"[{target.path}]" if ref else str(target.path)
            written.append((path, core.quantize(line.amount), line.memo or None))
            key = impact.keep_lines.get(n)
            if (
                key
                and key not in impact.remove
                and merges.get_merge(session, key).kind == merges.KIND_FEED_ROWS
            ):
                target = ledger.split_clearing_account(session)
            requested.append(
                core.PostingSpec(
                    target.id,
                    -core.quantize(line.amount),
                    currency,
                    line.memo,
                    bool(line.takes_difference),
                )
            )
        kept = splits.kept_tags(splits.describe_lines(session, row), written)
        tagged = [
            replace(
                spec,
                tags=was
                if line.tags is None
                else tuple(t.id for t in tags.resolve(session, line.tags)),
            )
            for spec, line, was in zip(requested, edit.lines, kept, strict=True)
        ]
        specs = [core.PostingSpec(own.account_id, amt, currency), *tagged]
        if not core.is_balanced(specs):
            raise ledger.LedgerError("the split lines must sum to the intended deposit")
        return specs, own.account_id
    if not amt:
        raise ledger.LedgerError("a zero-net deposit needs offsetting split lines")
    if edit.category is None and splits.is_split(row):
        if amt == own.amount:
            return ledger._specs_of(row), row.split_account_id
        raise ledger.LedgerError("supply the split lines for the new deposit amount")
    if edit.category is None and transfers.is_transfer(row):
        if len(row.postings) != 2:
            raise ledger.LedgerError("supply the split lines for the loan payment")
        other = next(p for p in row.postings if p is not own)
        return [
            core.PostingSpec(own.account_id, amt, currency),
            core.PostingSpec(other.account_id, -amt, currency),
        ], None
    if edit.category:
        ref = core.parse_transfer_target(edit.category)
        target = ledger.resolve_account(session, ref or edit.category)
        ledger.refuse_system_account(target)
        if bool(ref) == target.is_virtual or target.id == own.account_id:
            raise ledger.LedgerError("choose a category or another account in brackets")
        if ref and target.currency.strip() != currency:
            raise ledger.LedgerError("currency mismatch (v1 has no FX)")
        ledger.check_category_currency(currency, target)
    else:
        target = next(p.account for p in row.postings if p is not own)
    return core.expand_flat(
        account_id=own.account_id, category_id=target.id, amount=amt, currency=currency
    ), None


def _record_lines(session: Session, row: Transaction, lines: list[dict[str, Any]]) -> None:
    own = splits.own_leg(row)
    assert own is not None
    events.emit(
        session,
        type_=splits.EVENT_SPLIT,
        entity_type="transaction",
        entity_id=row.id,
        payload={
            "seq": splits._next_seq(session, row.id),
            "transaction_id": str(row.id),
            "replaces_id": None,
            "account": str(own.account.path),
            "amount": str(own.amount),
            "lines": lines,
            "restored_ids": [],
        },
    )
    session.flush()


def _apply_changes(
    session: Session,
    anchor: UID,
    edit: HistoricalEditIn,
    impact: Impact,
    token: ApiToken,
    receipt_id: UID,
) -> tuple[Transaction, list[dict[str, Any]]]:
    inverse: list[dict[str, Any]] = []
    released_expecteds: set[UID] = set()
    row_ids = [anchor, *edit.source_ids]
    sources = dict(zip(row_ids, row_ids, strict=True))
    # Release a settlement before unlinking its transfer (unlink would
    # otherwise release it on its own, losing the expected clone's identity).
    order = {"settlement": 0, "merge": 1, "legacy_backing": 2, "transfer": 3}
    for key, item in sorted(impact.remove.items(), key=lambda kv: (order[kv[1]["kind"]], kv[0])):
        kind = item["kind"]
        if kind == "settlement":
            m = matching.get_match(session, key)
            expected = m.expected_id
            old_state = m.state
            if m.state == "confirmed":
                released_expecteds.add(expected)
                expected = matching.release_settlement(
                    session,
                    match=m,
                    actor_token_id=token.id,
                    reason="historical_edit",
                    keep_pin=True,
                    restore_category=False,
                ).id
            else:
                matching._rescind(session, m, reason="historical_edit", actor_token_id=token.id)
            inverse.append(
                {
                    "op": "match",
                    "expected": str(expected),
                    "posted": str(_head(session, m.posted_id).id),
                    "state": old_state,
                    "reason": m.review_reason or "returned",
                }
            )
        elif kind == "merge":
            from purser import split_backing

            record = merges.get_merge(session, key)
            card_info = split_backing._unmerge_card(session, record)
            card = card_info[0] if card_info else None
            restore = _restore_merge_spec(session, key)
            if card:
                restore["card"] = {
                    "status": card.status,
                    "draft": card.draft,
                    "decided_at": card.decided_at.isoformat() if card.decided_at else None,
                    "decided_by": str(card.decided_by) if card.decided_by else None,
                    "note": card.decision_note,
                    "scope": card.reject_scope,
                    "result_type": card.result_entity_type,
                    "result_id": str(card.result_entity_id) if card.result_entity_id else None,
                }
            inverse.append({"op": "merge", **restore})
            merges.unmerge(session, merge_id=key, token=token)
            card_info = split_backing._unmerge_card(session, record)
            if card_info and card_info[0]:
                inverse[-1]["card_id"] = str(card_info[0].id)
        elif kind == "transfer":
            tx = ledger.get_transaction(session, key)
            output = transfers.unlink_transfer(
                session, transfer_id=key, token=token, released_expecteds=released_expecteds
            )
            clones = [ledger.get_transaction(session, UID(i)) for i in output["resurrected_ids"]]
            inverse.append(
                {
                    "op": "transfer",
                    "id": str(key),
                    "voided": output["transfer_voided"],
                    "rows": [str(c.id) for c in clones],
                }
            )
            side = _own(session, tx, edit.account).account_id
            candidates = [c for c in clones if any(p.account_id == side for p in c.postings)]
            if len(candidates) > 1 or (output["transfer_voided"] and len(candidates) != 1):
                raise ledger.LedgerError("name the register side of the transfer to edit")
            if not output["transfer_voided"]:
                # A bank row converted to [Account] supplies one bank side
                # itself. Return its synthetic counterposting to the original
                # category when the other bank side comes back as a clone.
                ancestors = lineage.correction_ancestry(session, [key])[key]
                old_rows = {r.id: r for r in merges._load(session, ancestors)}
                flat = next(
                    (
                        old_rows[i]
                        for i in ancestors
                        if splits.own_leg(old_rows[i]) is not None
                        and old_rows[i].split_account_id is None
                    ),
                    None,
                )
                converted = transfers._converted_bank_lines(session, [tx])
                if flat and (flat.origin == "import" or matching.bank_line_ids(session, [flat])):
                    original_leg = splits.own_leg(flat)
                    assert original_leg is not None
                    converted.add((tx.id, original_leg.account_id))
                if converted:
                    from purser.feed.importer import _uncategorized

                    own_id = next(iter(converted))[1]
                    own_leg = next(p for p in tx.postings if p.account_id == own_id)
                    category = (
                        next((p.account for p in flat.postings if p.account.is_virtual), None)
                        if flat
                        else None
                    )
                    if category is None or ledger.is_system_account(category):
                        category = _uncategorized(session, income=own_leg.amount > 0)
                    separated = transfers.convert_to_category(
                        session,
                        tx=tx,
                        category_ref=str(category.path),
                        keep_account_ref=str(own_leg.account.path),
                        token=token,
                    )
                    inverse.append(
                        {
                            "op": "correct",
                            "original": str(tx.id),
                            "edited": str(separated.id),
                            "lines": [],
                        }
                    )
                    sources[key] = separated.id
            if candidates:
                sources[key] = candidates[0].id
        elif kind == "legacy_backing":
            tx = _head(session, key)
            children = [
                c
                for c in splits.current_backers(session, tx)
                if str(c.id) in item["transaction_ids"]
            ]
            lines = splits.describe_lines(session, tx)
            clones = splits.detach_rows(
                session, head=tx, rows=children, token=token, reason="historical_edit"
            )
            clone_of = {old.id: str(new.id) for old, new in zip(children, clones, strict=True)}
            inverse.append(
                {
                    "op": "legacy",
                    "id": str(tx.id),
                    "lines": [
                        {
                            "target": line["target"],
                            "amount": str(line["amount"]),
                            "rows": [
                                clone_of[i]
                                for i in line.get("legacy_backing_ids", [])
                                if i in clone_of
                            ],
                            "kept": [
                                {
                                    "id": str(i),
                                    "status": splits._prior_statuses(session, tx.id).get(
                                        str(i), "posted"
                                    ),
                                }
                                for i in line.get("legacy_backing_ids", [])
                                if i not in clone_of
                            ],
                        }
                        for line in lines
                    ],
                }
            )
    for entry_id, memo in impact.memo_edits.items():
        entry = session.get(MergeEntry, entry_id)
        assert entry is not None
        if entry.merge_id not in impact.remove:
            inverse.append({"op": "line_memo", "entry": str(entry_id), "memo": entry.memo})
            entry.memo = memo
    head = _head(session, sources[anchor])
    for index, key in enumerate(row_ids):
        row = _head(session, sources[key])
        if row.status != "posted":
            raise ledger.LedgerError("the selected bank side is pending; edit its posted entry")
        if index:
            specs = [replace(s, amount=Decimal(0)) for s in ledger._specs_of(row)]
            marker = row.split_account_id
        else:
            specs, marker = _postings(session, row, edit, impact)
        prior = splits._prior_statuses(session, row.id) if row.split_account_id else {}
        old_lines = [
            {
                "target": line["target"],
                "amount": str(line["amount"]),
                "backing": [
                    {"id": str(i), "status": prior.get(str(i), "posted")}
                    for i in line.get("legacy_backing_ids", [])
                ],
            }
            for line in splits.describe_lines(session, row)
        ]
        edited = _correct(session, row, token, specs, marker, None if index else edit)
        inverse.append(
            {"op": "correct", "original": str(row.id), "edited": str(edited.id), "lines": old_lines}
        )
        if index:
            own = _own(session, row, edit.account)
            root = lineage.correction_roots(session, [row.id])[row.id]
            marker_row = TransactionVoid(
                original_id=row.id,
                bank_row_id=root,
                head_id=edited.id,
                account_id=own.account_id,
                prior_status="posted",
                note="Absorbed into a corrected transaction",
                content_hash=voids._bank_hash(session, row),
                created_by=token.id,
            )
            session.add(marker_row)
            session.flush()
            session.add(HistoricalEditFragment(void_id=marker_row.id, edit_id=receipt_id))
            inverse[-1]["void_id"] = str(marker_row.id)
        if index == 0:
            head = edited
    if edit.lines:
        event_lines = []
        prior = splits._prior_statuses(session, head.id)
        for n, requested in enumerate(edit.lines):
            ref = core.parse_transfer_target(requested.category)
            target = ledger.resolve_account(session, ref or requested.category)
            event_lines.append(
                {
                    "target": f"[{target.path}]" if ref else str(target.path),
                    "amount": str(core.quantize(requested.amount)),
                    "backing": [
                        {"id": str(i), "status": prior.get(str(i), "posted")}
                        for i in impact.keep_legacy.get(n, [])
                    ],
                }
            )
        _record_lines(session, head, event_lines)
        for n, line in enumerate(edit.lines):
            if n in impact.keep_lines and impact.keep_lines[n] not in impact.remove:
                continue
            ids = [
                _head(session, i).id
                for i in line.backing_ids
                if i not in impact.keep_legacy.get(n, [])
            ]
            if ids:
                new_merge = merges.merge(
                    session, entries=[merges.EntryRef(head.id, n + 1)], row_ids=ids, token=token
                )
                inverse.append({"op": "unmerge", "id": str(new_merge["merge_id"])})
                head = _head(session, head.id)
    return head, inverse


def _totals(rows: list[Transaction]) -> dict[tuple[str, str], Decimal]:
    out: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for row in rows:
        if row.status in matching.MATCHABLE_STATUSES:
            for p in row.postings:
                if p.account.is_virtual:
                    continue
                out[(str(p.account.path), p.currency.strip())] += p.amount
    return out


def _edit_accounts(session: Session, rows: list[Transaction], edit: HistoricalEditIn) -> set[UID]:
    ids = {p.account_id for row in rows for p in row.postings}
    for line in edit.lines or []:
        ref = core.parse_transfer_target(line.category)
        if ref:
            ids.add(ledger.resolve_account(session, ref).id)
    if edit.category and (ref := core.parse_transfer_target(edit.category)):
        ids.add(ledger.resolve_account(session, ref).id)
    return ids


def _watch(session: Session, ids: set[UID]) -> str:
    rows = [ledger.get_transaction(session, i) for i in sorted(ids)]
    now = lineage.current_rows(session, ids)
    held = matching._live_matches_on_lineage(session, rows)
    state = [
        (
            _snapshot(r),
            str(now[r.id]),
            sorted((str(m.id), m.state) for m in held.get(r.id, [])),
            [str(c.id) for c in _children(session, r)],
            sorted(
                str(m.id)
                for m in [*merges.merges_of_split(session, r), *merges.kept_of_split(session, r)]
            ),
        )
        for r in rows
    ]
    return digest(state)


def _card_state(session: Session, ids: list[str]) -> str:
    cards = session.scalars(
        select(Suggestion).where(Suggestion.id.in_(list(map(UID, ids)))).order_by(Suggestion.id)
    )
    return digest(
        [
            (
                c.id,
                c.status,
                c.draft,
                c.reject_scope,
                c.decided_at,
                c.decided_by,
                c.result_entity_id,
            )
            for c in cards
        ]
    )


def _run(
    session: Session,
    anchor: UID,
    edit: HistoricalEditIn,
    token: ApiToken,
    *,
    approved: str | None,
    public_hash: str | None = None,
    remove_matches: bool,
    retry: UID | None,
) -> dict[str, Any]:
    survey = _inspect(session, anchor, edit)
    first = list(survey.affected.values())
    accounts = _edit_accounts(session, first, edit)
    _lock_related(session, first, accounts)
    session.expire_all()
    impact = _inspect(session, anchor, edit)
    if set(impact.affected) != set(survey.affected):
        raise StaleEdit(
            "the entries or their matches changed while opening the edit; preview again"
        )
    rows = [impact.affected[i] for i in sorted(impact.affected)]
    before = _totals(rows)
    snapshots = [_snapshot(row) for row in rows]
    display = []
    logical = merges.assign_postings_many(session, [(row, list(row.postings)) for row in rows])
    for row, snapshot in zip(rows, snapshots, strict=True):
        shown = []
        for posting, data in zip(
            sorted(row.postings, key=lambda p: p.id), snapshot["postings"], strict=True
        ):
            if posting.id in logical:
                shown.append({**data, "account": str(logical[posting.id][0].path)})
            elif data["account"] != ledger.SPLIT_CLEARING_PATH:
                shown.append(data)
        display.append({**snapshot, "postings": shown})
    removal = [impact.remove[i] for i in sorted(impact.remove)]
    accounts = _edit_accounts(session, rows, edit)
    request_hash = public_hash or digest([anchor, edit.model_dump(mode="json", exclude_unset=True)])
    if approved is not None and removal and not remove_matches:
        raise StaleEdit("confirm Remove match and save edit to apply this preview")
    created: list[Transaction] = []

    def remember(_session: Session, obj: Any) -> None:
        if isinstance(obj, Transaction):
            created.append(obj)

    event.listen(session, "pending_to_persistent", remember)
    try:
        with ledger.historical_accounts(session, accounts):
            head, inverse = _apply_changes(
                session, anchor, edit, impact, token, retry or uuid.uuid4()
            )
            merges.follow_starting_figures(session, [*rows, head])
            session.flush()
    finally:
        event.remove(session, "pending_to_persistent", remember)
    # Every newly written posting and each old entry whose status changed
    # contributes once; unrelated concurrent deposits cannot affect this diff.
    session.expire_all()
    after = _totals(rows + created)
    deltas = [
        {"account": path, "currency": c, "amount": str(diff)}
        for path, c in sorted(before.keys() | after.keys())
        if (diff := after.get((path, c), Decimal(0)) - before.get((path, c), Decimal(0)))
    ]
    preview_token = digest(
        [request_hash, snapshots, removal, impact.relationships, sorted(accounts), deltas]
    )
    if approved is not None and approved != preview_token:
        raise StaleEdit("this preview changed; review the edit again")
    if approved is None:
        return {
            "preview_token": preview_token,
            "affected": display,
            "remove_matches": removal,
            "deltas": deltas,
        }
    assert retry is not None
    # Watch live heads and released expectations. Undo must never replace
    # someone else's later edit or silently remove a later settlement.
    watched = {
        r.id
        for r in rows + created
        if r.status in ("expected", "pending", "posted") and r.superseded_by is None
    }
    heads = lineage.current_rows(session, watched)
    watched = {
        i
        for i in watched
        if heads[i] == i
        and not session.scalar(select(Transaction.id).where(Transaction.reverses_id == i).limit(1))
    }
    card_ids = [step["card_id"] for step in inverse if "card_id" in step]
    result = {"transaction_id": str(head.id), "edit_id": str(retry)}
    session.add(
        HistoricalEdit(
            id=retry,
            anchor_id=anchor,
            preview_token=approved,
            result={
                "response": result,
                "request_hash": request_hash,
                "inverse": inverse,
                "watch": sorted(map(str, watched)),
                "state": _watch(session, watched),
                "accounts": sorted(map(str, accounts)),
                "card_ids": card_ids,
                "card_state": _card_state(session, card_ids),
            },
        )
    )
    audit.record(
        session,
        actor_token_id=token.id,
        action="transaction.historical_edit",
        entity_type="transaction",
        entity_id=anchor,
        after={
            "edit_id": str(retry),
            "sources": list(map(str, [anchor, *edit.source_ids])),
            "transaction_id": str(head.id),
            "removed": removal,
            "deltas": deltas,
        },
    )
    return result


@contextmanager
def _savepoint(session: Session, *, trial: bool = False) -> Iterator[None]:
    # The database savepoint has no knowledge of the watermark and event
    # caches held in session.info. Restore them as well when a trial ends or
    # a service caller catches an error and keeps working in the same unit.
    state = {k: copy(v) if isinstance(v, (dict, set, list)) else v for k, v in session.info.items()}
    point = session.begin_nested()
    try:
        yield
        if not trial:
            point.commit()
            return
    finally:
        if point.is_active or not session.is_active:
            point.rollback()
            session.info.clear()
            session.info.update(state)


def _public_request(
    session: Session, anchor: UID, edit: HistoricalEditIn
) -> tuple[UID, HistoricalEditIn]:
    """Resolve only the inputs entering the reviewed operation."""
    ids = {anchor, *edit.source_ids}
    backings = {row for line in edit.lines or () for row in line.backing_ids}
    exact = transaction_identity.resolve_many(session, ids)
    bank = transaction_identity.resolve_many(session, backings, role="backing")
    if ids - exact.keys() or backings - bank.keys():
        raise ledger.NotFoundError("a transaction named in the edit no longer exists")
    updates: dict[str, Any] = {}
    if "source_ids" in edit.model_fields_set:
        updates["source_ids"] = [exact[row] for row in edit.source_ids]
    if edit.lines is not None:
        updates["lines"] = [
            line.model_copy(update={"backing_ids": [bank[row] for row in line.backing_ids]})
            if line.backing_ids
            else line
            for line in edit.lines
        ]
    return exact[anchor], edit.model_copy(update=updates)


def preview(
    session: Session, anchor: UID, edit: HistoricalEditIn, token: ApiToken
) -> dict[str, Any]:
    request_hash = digest([anchor, edit.model_dump(mode="json", exclude_unset=True)])
    anchor, edit = _public_request(session, anchor, edit)
    with _savepoint(session, trial=True), balances.suspend_marks(session):
        return _run(
            session,
            anchor,
            edit,
            token,
            approved=None,
            remove_matches=False,
            retry=None,
            public_hash=request_hash,
        )


def apply(
    session: Session,
    anchor: UID,
    edit: HistoricalEditIn,
    token: ApiToken,
    *,
    approved: str,
    retry: UID,
    remove_matches: bool,
) -> dict[str, Any]:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"historical_edit:{retry}"},
    )
    record = session.get(HistoricalEdit, retry)
    if record is not None:
        if record.preview_token != approved or record.result["request_hash"] != digest(
            [anchor, edit.model_dump(mode="json", exclude_unset=True)]
        ):
            raise StaleEdit("this retry key was used for another correction")
        return dict(record.result["response"])
    request_hash = digest([anchor, edit.model_dump(mode="json", exclude_unset=True)])
    original_sources = {anchor, *edit.source_ids}
    anchor, edit = _public_request(session, anchor, edit)
    if len(original_sources) > len({anchor, *edit.source_ids}):
        raise StaleEdit("this preview changed; review the edit again")
    with _savepoint(session):
        return _run(
            session,
            anchor,
            edit,
            token,
            approved=approved,
            remove_matches=remove_matches,
            retry=retry,
            public_hash=request_hash,
        )


def _recreate_merge(session: Session, action: dict[str, Any], token: ApiToken) -> None:
    refs = []
    legacy = []
    for entry in action["entries"]:
        row = _head(session, UID(entry["id"]))
        candidates = [
            e
            for e in merges.split_entries(session, row)
            if str(e.account.id) == entry["account"]
            and str(e.amount) == entry["amount"]
            and (e.memo or "") == (entry["memo"] or "")
            and merges.EntryRef(row.id, e.line) not in refs
        ]
        if not candidates:
            raise StaleEdit("an original split line has changed; the edit cannot be undone")
        if action["kind"] == merges.KIND_KEPT and candidates[0].legacy:
            legacy.append(candidates[0])
        refs.append(merges.EntryRef(row.id, candidates[0].line))
    if legacy:
        # Each line settled the old way has a Keep of its own.
        for kept in legacy:
            merges.record_legacy_keep(
                session, kept, actor_token_id=token.id, reason="undo_historical_edit"
            )
    elif action["kind"] == merges.KIND_KEPT:
        merges.keep(session, entries=refs, token=token)
    else:
        made = merges.merge(
            session,
            entries=refs,
            row_ids=[_head(session, UID(i)).id for i in action["rows"]],
            account_ref=action["account"],
            token=token,
            automatic=action["automatic"],
            converted=action["converted"],
            suggestion_id=UID(action["suggestion"]) if action["suggestion"] else None,
        )

        if "card_id" in action:
            card = session.get(Suggestion, UID(action["card_id"]))
            if card:
                prior = action.get("card")
                if prior:
                    card.status = prior["status"]
                    card.draft = (
                        {**prior["draft"], "merge_id": made["merge_id"]}
                        if prior["status"] == "accepted"
                        else prior["draft"]
                    )
                    card.decided_at = (
                        datetime.fromisoformat(prior["decided_at"]) if prior["decided_at"] else None
                    )
                    card.decided_by = UID(prior["decided_by"]) if prior["decided_by"] else None
                    card.decision_note = prior["note"]
                    card.reject_scope = prior["scope"]
                    card.result_entity_type = prior["result_type"]
                    card.result_entity_id = (
                        _head(session, UID(prior["result_id"])).id if prior["result_id"] else None
                    )
                else:
                    # The original manual merge had no card. Its removal created
                    # the rejection; undo withdraws that decision as well.
                    card.status = "withdrawn"
                    card.reject_scope = None
                    card.decision_note = "undo_historical_edit"


def undo(session: Session, edit_id: UID, token: ApiToken) -> dict[str, Any]:
    with _savepoint(session):
        return _undo(session, edit_id, token)


def _undo(session: Session, edit_id: UID, token: ApiToken) -> dict[str, Any]:
    record = session.scalar(
        select(HistoricalEdit).where(HistoricalEdit.id == edit_id).with_for_update()
    )
    if record is None:
        raise ledger.NotFoundError("historical edit not found")
    journal = record.result
    if record.anchor_id is None:
        raise StaleEdit("the transaction for this receipt was purged")
    if "undo_response" in journal:
        return dict(journal["undo_response"])
    ids = set(map(UID, journal["watch"]))
    accounts = set(map(UID, journal["accounts"]))
    locks.lock_accounts(session, accounts)
    try:
        watched_rows = [ledger.get_transaction(session, i) for i in ids]
    except ledger.NotFoundError as exc:
        raise StaleEdit("an entry for this edit was purged") from exc
    _lock_related(session, watched_rows, accounts)
    if journal.get("card_ids"):
        cards = journal["card_ids"]
        session.execute(
            select(Suggestion.id)
            .where(Suggestion.id.in_(list(map(UID, cards))))
            .order_by(Suggestion.id)
            .with_for_update()
        )
        if _card_state(session, cards) != journal["card_state"]:
            raise StaleEdit("a match decision changed after this edit; review its current status")
    if _watch(session, ids) != journal["state"]:
        raise StaleEdit("entries affected by this edit changed; review their current history")
    restored: dict[str, UID] = {}
    with ledger.historical_accounts(session, accounts):
        for step in reversed(journal["inverse"]):
            op = step["op"]
            if op == "unmerge":
                from purser import split_backing

                newly_attached = merges.get_merge(session, UID(step["id"]))
                merges.unmerge(session, merge_id=newly_attached.id, token=token, remember=False)
                split_backing.forget_unmerge(
                    session, newly_attached, token=token, reason="undo_historical_edit"
                )
            elif op == "line_memo":
                entry = session.get(MergeEntry, UID(step["entry"]))
                assert entry is not None
                entry.memo = step["memo"]
            elif op == "correct":
                old = ledger.get_transaction(session, UID(step["original"]))
                row = _head(session, UID(step["edited"]))
                children = _children(session, row)
                tags_before = tags.snapshots(session, [row.id])[row.id]
                head = ledger.reverse_and_replace_with_specs(
                    session,
                    tx=row,
                    token=token,
                    replacement_specs=ledger._specs_of(old),
                    split_account_id=old.split_account_id,
                    date=old.date,
                    restore_labels=old,
                    restoring="void_id" in step,
                    origin=core.Origin(old.origin),
                    action="transaction.undo_historical_correction",
                    # The row whose state this gives back: how its category
                    # was chosen is read there, not on the edit undone.
                    audit_extra={"original_id": str(old.id)},
                )
                tags.record_line_changes(session, head.id, tags_before, token.id)
                head.entered_on = old.entered_on
                splits.carry_folded(session, children, head)
                if step["lines"]:
                    _record_lines(session, head, step["lines"])
                if "void_id" in step:
                    marker = session.get(TransactionVoid, UID(step["void_id"]))
                    assert marker is not None
                    marker.restored_at = session.scalar(select(func.now()))
                    marker.restored_by = token.id
                restored[step["original"]] = head.id
            elif op == "merge":
                _recreate_merge(session, step, token)
            elif op == "match":
                posted = restored.get(step["posted"]) or _head(session, UID(step["posted"])).id
                expected = ledger.get_transaction(session, UID(step["expected"]))
                if step["state"] == "confirmed":
                    matching.manual_match(
                        session, expected_id=expected.id, posted_id=posted, token=token
                    )
                else:
                    matching.propose_pair(
                        session,
                        expected=expected,
                        posted=ledger.get_transaction(session, posted),
                        reason=step["reason"],
                        actor_token_id=token.id,
                        via="undo_historical_edit",
                    )
            elif op == "transfer":
                linked = [_head(session, UID(i)) for i in step["rows"]]
                if step["voided"]:
                    old = ledger.get_transaction(session, UID(step["id"]))
                    outgoing, incoming = sorted(linked, key=splits._real_leg_amount)
                    remainder = next(
                        (str(p.account.path) for p in old.postings if p.account.is_virtual), None
                    )
                    head = matching.confirm_transfer(
                        session,
                        outgoing_id=outgoing.id,
                        incoming_id=incoming.id,
                        token=token,
                        remainder_category_ref=remainder,
                    )
                    if (
                        head.description != old.description
                        or head.payee_id != old.payee_id
                        or head.date != old.date
                    ):
                        children = _children(session, head)
                        head = ledger.reverse_and_replace_with_specs(
                            session,
                            tx=head,
                            token=token,
                            replacement_specs=ledger._specs_of(old),
                            restore_labels=old,
                            date=old.date,
                            origin=core.Origin(old.origin),
                            action="transaction.restore_transfer",
                        )
                        splits.carry_folded(session, children, head)
                    restored[step["id"]] = head.id
                else:
                    head = _head(session, UID(step["id"]))
                    for row in linked:
                        leg = splits.own_leg(row)
                        assert leg is not None
                        transfers._absorb_row(
                            session,
                            row=row,
                            transfer=head,
                            account_id=leg.account_id,
                            amount=leg.amount,
                            signal="explicit",
                            actor_token_id=token.id,
                        )
            elif op == "legacy":
                head = _head(session, UID(step["id"]))
                old_lines = []
                for line in step["lines"]:
                    backers = list(line.get("kept", []))
                    for i in line["rows"]:
                        row = _head(session, UID(i))
                        backers.append({"id": str(row.id), "status": row.status})
                        row.status = "void"
                        row.superseded_by = head.id
                    old_lines.append(
                        {"target": line["target"], "amount": line["amount"], "backing": backers}
                    )
                _record_lines(session, head, old_lines)
        head = _head(session, restored.get(str(record.anchor_id), record.anchor_id))
        merges.follow_starting_figures(
            session, [ledger.get_transaction(session, i) for i in ids | set(restored.values())]
        )
        response = {"transaction_id": str(head.id), "edit_id": str(edit_id)}
        record.result = {**journal, "undo_response": response}
        audit.record(
            session,
            actor_token_id=token.id,
            action="transaction.undo_historical_edit",
            entity_type="transaction",
            entity_id=record.anchor_id,
            after=response,
        )
        return response


def edit_settled_split(
    session: Session, tx: Transaction, lines: list[splits.LineInput], token: ApiToken, dry_run: bool
) -> dict[str, Any]:
    """The regular split writer shares the compatibility check; it has no
    match-removal consent. Omitted backing IDs retain existing matches."""
    splits.check_limits(lines)
    current = splits.describe_lines(session, tx)
    legacy = {i for line in current for i in line.get("legacy_backing_ids", [])}
    requested = []
    for line in lines:
        data: dict[str, Any] = {
            "category": line.target,
            "amount": core.quantize(line.amount),
            "memo": line.memo,
            "takes_difference": line.takes_difference,
        }
        if line.backing_supplied or line.backing_ids:
            heads = lineage.current_rows(session, line.backing_ids)
            data["backing_ids"] = [i if i in legacy else heads[i] for i in line.backing_ids]
        if line.tags is not None:
            data["tags"] = [str(tag_id) for tag_id in line.tags]
        try:
            requested.append(EditLine.model_validate(data))
        except ValueError as exc:
            raise splits.SplitError(str(exc)) from exc
    edit = HistoricalEditIn(lines=requested)
    impact = _inspect(session, tx.id, edit)
    if impact.remove:
        raise splits.SplitError(
            f"this change affects a match: undo it first, or review and "
            f"save it atomically with POST /transactions/{tx.id}/edit-preview"
        )
    own = splits.own_leg(tx)
    assert own is not None
    # Re-submitting existing lines and their matches is an idempotent PUT.
    unchanged = len(current) == len(requested) and all(
        left["target"] == right.category
        and left["amount"] == right.amount
        and (left["memo"] or None) == (right.memo or None)
        and left["takes_difference"] == bool(right.takes_difference)
        and (
            "backing_ids" not in right.model_fields_set
            or set(left.get("backing_ids", [])) == set(right.backing_ids)
        )
        for left, right in zip(current, requested, strict=False)
    )
    result = tx.id
    if unchanged and not dry_run:
        retagged = {
            left["posting_id"]: line.tags
            for left, line in zip(current, lines, strict=True)
            if line.tags is not None and set(line.tags) != set(left["tag_ids"])
        }
        if retagged:
            tags.set_line_tags(session, tx_id=tx.id, lines=retagged, token_id=token.id)
    if not unchanged:
        view = preview(session, tx.id, edit, token)
        if not dry_run:
            result = UID(
                apply(
                    session,
                    tx.id,
                    edit,
                    token,
                    approved=view["preview_token"],
                    remove_matches=False,
                    retry=uuid.uuid4(),
                )["transaction_id"]
            )
    return {
        "transaction_id": str(result),
        "replaces_id": str(tx.id) if result != tx.id else None,
        "restored_ids": [],
        "amount": own.amount,
        "account": str(own.account.path),
        "dry_run": dry_run,
        "status": tx.status,
        "backing_added": [
            str(i)
            for n, line in enumerate(requested)
            if n not in impact.keep_lines
            for i in line.backing_ids
        ],
        "lines": splits.describe_lines(session, ledger.get_transaction(session, result))
        if not dry_run or unchanged
        else [
            {
                "target": line.category,
                "amount": line.amount,
                "memo": line.memo,
                "kind": "account" if core.parse_transfer_target(line.category) else "category",
                "backing_ids": [str(i) for i in line.backing_ids]
                if n not in impact.keep_lines
                else [
                    str(r.id)
                    for r in merges.record_rows(
                        session, merges.get_merge(session, impact.keep_lines[n])
                    )
                ],
            }
            for n, line in enumerate(requested)
        ],
    }
