"""Account-side confirmation for recorded transfers (DESIGN §5.20)."""

from collections.abc import Collection
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from purser import clearing, clock, hand_entries, merges, splits, transfer_alerts, transfers, voids
from purser.db import id_in
from purser.decimals import PlainDecimal
from purser.models import Account, Merge, Posting, Transaction

Reason = Literal[
    "no_bank_connection", "loan", "property", "before_feed", "imported_history", "closed_account"
]


class TransferSide(BaseModel):
    account_id: UUID
    account_name: str
    line: int | None
    direction: Literal["in", "out"]
    amount: PlainDecimal
    currency: str
    state: Literal["cleared", "waiting", "not_tracked"]
    cleared_on: date | None
    cleared_by: Literal["bank", "marked", "kept"] | None
    reason: Reason | None
    overdue: bool
    action: Literal["mark_cleared", "undo_mark_cleared"] | None


class TransferClearing(BaseModel):
    overdue_count: int = Field(ge=0)
    label: str | None
    summary: str
    sides: list[TransferSide]


def _reason(
    account: Account, day: date, coverage: merges.Coverage, imported: bool
) -> Reason | None:
    if account.closed_at is not None:
        return "closed_account"
    if account.type == "loan":
        return "loan"
    if account.type == "property":
        return "property"
    if not merges.feed_connected(account) or not hand_entries.sends_own_rows(account):
        return "no_bank_connection"
    if coverage.start is not None and day < coverage.start:
        return "before_feed"
    return "imported_history" if imported else None


def _side(
    account: Account,
    *,
    amount: Decimal,
    day: date,
    today: date,
    coverage: merges.Coverage,
    bank: clearing.ClearingMark | None,
    marked_on: date | None,
    kept_on: date | None = None,
    line: int | None = None,
    imported: bool = False,
    tracks_manual_transfer: bool = True,
) -> TransferSide:
    side = TransferSide(
        account_id=account.id,
        account_name=account.name,
        line=line,
        direction="in" if amount >= 0 else "out",
        amount=amount,
        currency=account.currency.strip(),
        state="waiting",
        cleared_on=None,
        cleared_by=None,
        reason=None,
        overdue=False,
        action=None,
    )
    if bank is not None:
        if bank.status == "cleared":
            side.state, side.cleared_by, side.cleared_on = "cleared", "bank", bank.date
        return side
    if kept_on is not None:
        side.state, side.cleared_by, side.cleared_on = "cleared", "kept", kept_on
        return side
    if marked_on is not None:
        side.state, side.cleared_by, side.cleared_on = "cleared", "marked", marked_on
        if account.closed_at is None:
            side.action = "undo_mark_cleared"
        return side
    side.reason = _reason(account, day, coverage, imported)
    if (
        tracks_manual_transfer
        and transfer_alerts.days_for(account)
        and side.reason in ("loan", "property", "no_bank_connection")
    ):
        side.reason = "imported_history" if imported else None
    if side.reason is not None:
        side.state = "not_tracked"
    elif day <= today:
        side.action = "mark_cleared"
    return side


def _receipt(
    entry: merges.Entry,
    rows: dict[UUID, Transaction],
    marks: dict[clearing.SideKey, clearing.ClearingMark],
) -> clearing.ClearingMark | None:
    receipts = [
        marks.get((row.id, entry.account.id))
        or clearing.ClearingMark("pending" if row.status == "pending" else "cleared", row.date)
        for row_id in entry.backing_ids
        if (row := rows.get(row_id)) is not None
        and (row.status in clearing.COUNTED or entry.legacy)
    ]
    if pending := [mark for mark in receipts if mark.status == "pending"]:
        return max(pending, key=lambda mark: mark.date)
    if receipts:
        return max(receipts, key=lambda mark: mark.date)
    # During a pending-record carry the original can stop showing before its
    # replacement arrives or the match is undone. The match still owns the line.
    return clearing.ClearingMark("pending", entry.date) if entry.settled else None


def _records(session: Session, entries: Collection[merges.Entry]) -> dict[UUID, Transaction]:
    ids = {row_id for entry in entries for row_id in entry.backing_ids}
    if not ids:
        return {}
    return {
        row.id: row
        for row in session.scalars(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(id_in(Transaction.id, ids))
        )
    }


def read(
    session: Session,
    rows: list[Transaction],
    today: date,
    *,
    page: merges.PageReads | None = None,
    include_overdue: bool = True,
) -> dict[UUID, TransferClearing]:
    """Read the page's account sides, regardless of the register's perspective."""
    candidates = [
        row
        for row in rows
        if row.status in clearing.COUNTED
        and row.superseded_by is None
        and not row.is_reversal
        and (row.split_account_id is not None or transfers.is_transfer(row))
    ]
    if not candidates:
        return {}
    page = page if page is not None else merges.PageReads(session)
    heads = [row for row in candidates if row.split_account_id is not None]
    page.prefetch(heads)
    by_head = {row.id: page.entries(row) for row in heads}
    candidates = [row for row in candidates if by_head.get(row.id) or row.split_account_id is None]
    if not candidates:
        return {}
    cancelled = voids.voided_ids(session, [row.id for row in candidates])
    candidates = [row for row in candidates if row.id not in cancelled]
    entries = [entry for row in candidates for entry in by_head.get(row.id, [])]
    accounts = {
        leg.account_id: leg.account
        for row in candidates
        for leg in row.postings
        if not leg.account.is_virtual
    }
    accounts.update((entry.account.id, entry.account) for entry in entries)
    page.prefetch_coverages(accounts.values())
    records = _records(session, entries)
    bank = clearing.bank_marks(session, [*candidates, *records.values()]) if candidates else {}
    keep_ids = {entry.merge_id for entry in entries if entry.kept and entry.merge_id is not None}
    kept = (
        {
            key: clock.ledger_date(at)
            for key, at in session.execute(
                select(Merge.id, Merge.created_at).where(id_in(Merge.id, keep_ids))
            )
        }
        if keep_ids
        else {}
    )
    stable_ids = {row.stable_id for row in candidates}
    marks = clearing.stored_marks(session, stable_ids)
    out = {}
    due: list[transfer_alerts.DueSide] = []
    for row in candidates:
        if row.split_account_id is not None:
            own = splits.own_leg(row)
            legs = [own] if own is not None else []
        else:
            legs = sorted(
                (p for p in row.postings if not p.account.is_virtual), key=lambda p: p.amount
            )
        sides = [
            _side(
                leg.account,
                amount=leg.amount,
                day=row.date,
                today=today,
                coverage=page.coverage(leg.account),
                bank=bank.get((row.id, leg.account_id)),
                marked_on=marks.get((row.stable_id, leg.account_id)),
                imported=row.origin == "import"
                and row.source_fetch_id is None
                and row.entry_terms is None,
                tracks_manual_transfer=row.split_account_id is None,
            )
            for leg in legs
        ]
        for entry in by_head.get(row.id, []):
            sides.append(
                _side(
                    entry.account,
                    amount=entry.leg,
                    day=entry.date,
                    today=today,
                    coverage=page.coverage(entry.account),
                    bank=_receipt(entry, records, bank),
                    marked_on=None
                    if entry.settled
                    else marks.get((row.stable_id, entry.account.id)),
                    kept_on=kept.get(entry.merge_id) if entry.merge_id is not None else None,
                    line=entry.line,
                    imported=merges.entry_state(entry, page.coverage(entry.account)) == "imported",
                )
            )
        if include_overdue:
            entry_days = {entry.line: entry.date for entry in by_head.get(row.id, [])}
            for side in sides:
                if side.state != "waiting" or side.action is None:
                    continue
                if row.split_account_id is not None and side.line is None:
                    continue
                account = accounts[side.account_id]
                days = transfer_alerts.days_for(account)
                recorded = (
                    entry_days.get(side.line, row.date) if side.line is not None else row.date
                )
                if days and (threshold := recorded + timedelta(days=days)) <= today:
                    due.append(
                        transfer_alerts.DueSide(
                            row, account, side.line, side.amount, recorded, threshold
                        )
                    )
        summary = "All transfers confirmed"
        if any(side.state == "waiting" for side in sides):
            summary = "Not all transfers confirmed"
        elif any(side.state == "not_tracked" for side in sides):
            summary = "All tracked transfers confirmed"
        out[row.id] = TransferClearing(
            overdue_count=0,
            label=None,
            summary=summary,
            sides=sides,
        )
    if due:
        overdue = transfer_alerts.overdue(session, due)
        for row in candidates:
            projection = out[row.id]
            for side in projection.sides:
                side.overdue = (row.id, side.account_id, side.line) in overdue
            count = sum(side.overdue for side in projection.sides)
            if row.split_account_id is None:
                count = min(count, 1)
            if count:
                projection.overdue_count = count
                projection.label = (
                    f"Waiting on {count} transfer{'s' if count != 1 else ''} to clear"
                )
    return out


def can_mark(session: Session, row: Transaction, account_id: UUID, today: date) -> bool:
    if row.date > today:
        return False
    found = read(session, [row], today, include_overdue=False).get(row.id)
    return found is not None and any(
        side.account_id == account_id and side.action in ("mark_cleared", "undo_mark_cleared")
        for side in found.sides
    )
