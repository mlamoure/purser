"""Account transfer reminder settings and the shared overdue rule (DESIGN §5.22)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Literal, cast
from uuid import UUID

from pydantic import BaseModel, BeforeValidator
from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.selectable import Exists

from purser import clock, hand_entries, merges
from purser.db import id_in
from purser.decimals import PlainDecimal
from purser.ledger.errors import LedgerError
from purser.models import (
    Account,
    AppSetting,
    AuditLog,
    ClearedMark,
    Connection,
    Posting,
    RawFetch,
    Suggestion,
    Transaction,
)

if TYPE_CHECKING:
    from purser.transfer_clearing import TransferSide

AlertDays = Literal[0, 3, 7, 14, 30]
AlertInput = AlertDays | Literal["default"]
CHOICES: tuple[AlertDays, ...] = (3, 7, 14, 30, 0)
SPLIT_START_KEY = "transfer_alert_split_start_on"


class AlertChoice(BaseModel):
    days: AlertDays
    label: str
    is_default: bool


class TransferAlert(BaseModel):
    days: AlertDays
    is_default: bool
    choices: list[AlertChoice]


def sends_transactions(account: Account) -> bool:
    return merges.feed_connected(account) and hand_entries.sends_own_rows(account)


def default_days(account: Account) -> AlertDays:
    return 7 if sends_transactions(account) else 0


def days_for(account: Account) -> AlertDays:
    days = account.transfer_alert_days
    return default_days(account) if days is None else cast(AlertDays, days)


def settings(account: Account) -> TransferAlert | None:
    if account.is_virtual:
        return None
    default = default_days(account)
    return TransferAlert(
        days=days_for(account),
        is_default=account.transfer_alert_days is None,
        choices=[
            AlertChoice(
                days=days, label=f"{days} days" if days else "Never", is_default=days == default
            )
            for days in CHOICES
        ],
    )


def validate_setting(value: object) -> AlertInput:
    if value == "default" or (type(value) is int and value in CHOICES):
        return value
    raise ValueError('use 0, 3, 7, 14, 30 or "default"')


StrictAlertInput = Annotated[AlertInput, BeforeValidator(validate_setting)]


def set_days(account: Account, value: object) -> None:
    if account.closed_at is not None:
        raise LedgerError("reopen the account to change its transfer setting")
    try:
        selected = validate_setting(value)
    except ValueError as exc:
        raise LedgerError(str(exc)) from exc
    account.transfer_alert_days = (
        None if selected == "default" or selected == default_days(account) else selected
    )


def attention_start_on(session: Session) -> date:
    marker = session.get(AppSetting, SPLIT_START_KEY)
    return (
        date.fromisoformat(marker.value)
        if marker is not None and isinstance(marker.value, str)
        else date.min
    )


@dataclass(frozen=True)
class DueSide:
    row: Transaction
    account: Account
    line: int | None
    amount: Decimal
    recorded_on: date
    due_on: date

    @property
    def key(self) -> tuple[UUID, UUID, int | None]:
        return self.row.id, self.account.id, self.line


def _bank_history(since: ColumnElement[datetime] | None = None) -> Exists:
    """A bank transaction was actually delivered, even if it was later matched or voided."""
    posting = aliased(Posting)
    transaction = aliased(Transaction)
    return (
        select(posting.id)
        .join(transaction, transaction.id == posting.transaction_id)
        .join(RawFetch, RawFetch.id == transaction.source_fetch_id)
        .where(
            posting.account_id == Account.id,
            RawFetch.connection_id == Account.connection_id,
            transaction.origin == "import",
            *(() if since is None else (or_(since.is_(None), transaction.created_at >= since),)),
        )
        .correlate(Account)
        .exists()
    )


def _known_to_send(session: Session, accounts: dict[UUID, Account]) -> set[UUID]:
    from purser import audit

    # A ledger account can switch to a different bank account on the same
    # connection. Its former mapping's deliveries are no evidence for the
    # new one. Mapping can replay a fetch, so use the import's creation time.
    changes = session.execute(
        select(AuditLog.entity_id, AuditLog.at, AuditLog.before_after)
        .where(
            AuditLog.entity_type == "account",
            AuditLog.action == "account.map",
            id_in(AuditLog.entity_id, accounts.keys()),
        )
        .order_by(*audit.latest_first())
    )
    mapped_at: dict[UUID, datetime] = {}
    for account_id, at, data in changes:
        account = accounts[account_id]
        mapping = {"external_id": account.external_id, "connection_id": str(account.connection_id)}
        if data and data.get("after") == mapping and data.get("before") != mapping:
            mapped_at.setdefault(account_id, at)
    start = case(mapped_at, value=Account.id) if mapped_at else None
    return set(
        session.scalars(
            select(Account.id).where(id_in(Account.id, accounts.keys()), _bank_history(start))
        )
    )


def _successful_syncs(session: Session, accounts: dict[UUID, Account]) -> dict[UUID, date]:
    if not accounts:
        return {}
    from purser.feed import envelope, health, links

    known = _known_to_send(session, accounts)
    connections = {
        account.connection_id
        for account_id in known
        if (account := accounts[account_id]).connection_id is not None
    }
    if not connections:
        return {}
    last_sync = dict(
        session.execute(
            select(Connection.id, Connection.last_fetch_at).where(id_in(Connection.id, connections))
        ).all()
    )
    latest = {}
    for connection_id, _provider, _status, audit_data, failure in health._latest(
        session, connections
    ):
        after = (audit_data or {}).get("after") or {}
        archived = after.get("raw_fetch_id")
        if archived and failure is None and last_sync.get(connection_id) is not None:
            latest[connection_id] = UUID(archived)
    if not latest:
        return {}
    payloads = {
        raw.id: envelope.load(raw)
        for raw in session.scalars(select(RawFetch).where(id_in(RawFetch.id, set(latest.values()))))
    }
    result = {}
    for account_id in known:
        account = accounts[account_id]
        connection_id = account.connection_id
        if connection_id is None or connection_id not in latest:
            continue
        payload = payloads.get(latest[connection_id])
        if payload is None:
            continue
        entry = account.bank_link_evidence or {}
        if (
            entry.get("cause") in {"account_missing", "provider_failure"}
            or account.external_id is None
            or links.listing(payload, complete=False).verify(account.external_id) is None
        ):
            continue
        fetched_at = last_sync[connection_id]
        assert fetched_at is not None
        result[account_id] = clock.ledger_date(fetched_at)
    return result


def _bank_fits(session: Session, sides: list[DueSide]) -> set[tuple[UUID, UUID, int | None]]:
    """Inspect only due sides, with shared receipt pools and match evidence."""
    from purser import appsettings, clearing, matching, split_backing, suggestions, transfers
    from purser.core.matching import TRANSFER_WINDOW_MAX_DAYS

    if not sides:
        return set()
    split_windows: dict[UUID, tuple[Account, date, date]] = {}
    plain_windows: dict[UUID, tuple[Account, date, date]] = {}
    plain = {side.row.id: side.row for side in sides if side.line is None}
    proposed = matching._proposed_pairs(session, list(plain.values()))
    transfer_window = appsettings.transfer_window_days()
    entry_window = appsettings.entry_match_days()
    search_window = max(TRANSFER_WINDOW_MAX_DAYS, entry_window)
    for side in sides:
        if side.line is None:
            windows = plain_windows
            before = after = search_window
        else:
            windows = split_windows
            before, after = merges.ROW_WINDOW_BEFORE_DAYS, merges.ROW_WINDOW_AFTER_DAYS
        first = side.recorded_on - timedelta(days=before)
        last = side.recorded_on + timedelta(days=after)
        previous = windows.get(side.account.id)
        windows[side.account.id] = (
            side.account,
            min(first, previous[1]) if previous else first,
            max(last, previous[2]) if previous else last,
        )

    receipt_windows = [*split_windows.values(), *plain_windows.values()]
    bank_rows = merges.unconfirmed_rows_many(session, receipt_windows)
    all_rows = {row.id: row for rows in bank_rows.values() for row in rows}
    imported = clearing.file_history_ids(session, all_rows.keys()) if all_rows else set()
    rows_by_account = {
        account_id: [row for row in rows if row.id not in imported]
        for account_id, rows in bank_rows.items()
    }
    proposal_accounts: dict[UUID, set[UUID]] = defaultdict(set)
    if proposed:
        for receipt_id, account_id in session.execute(
            select(Posting.transaction_id, Posting.account_id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                id_in(Posting.transaction_id, {receipt for receipt, _ in proposed.values()}),
                Account.is_virtual.is_(False),
            )
        ):
            proposal_accounts[receipt_id].add(account_id)
    possible = {
        side.key
        for side in sides
        if side.line is None
        and side.row.id in proposed
        and side.account.id in proposal_accounts[proposed[side.row.id][0]]
    }
    if any(rows_by_account.get(account_id) for account_id in plain_windows):
        cards = session.scalars(
            select(Suggestion.draft).where(
                Suggestion.kind == "transfer_pair",
                Suggestion.status == suggestions.STATUS_OPEN,
                or_(
                    id_in(Suggestion.subject_account_id, plain_windows.keys()),
                    id_in(Suggestion.counterparty_account_id, plain_windows.keys()),
                ),
            )
        )
        drafts = (suggestions.TransferPairDraft.model_validate(value) for value in cards)
        pairs = {(draft.outgoing_id, draft.incoming_id) for draft in drafts}
        for side in sides:
            if side.line is not None:
                continue
            for row in rows_by_account.get(side.account.id, []):
                pair = (side.row.id, row.id) if side.amount > 0 else (row.id, side.row.id)
                if pair in pairs:
                    possible.add(side.key)
                    break
    joins: list[tuple[DueSide, Transaction]] = []
    for side in sides:
        if side.line is not None or side.key in possible:
            continue
        window = transfer_window
        if (
            side.row.status == "pending"
            and side.row.schedule_id is None
            and side.row.origin in hand_entries.HAND_ENTRY_ORIGINS
            and any(
                not posting.account.is_virtual
                and posting.account_id != side.account.id
                and not hand_entries.sends_own_rows(posting.account)
                for posting in side.row.postings
            )
        ):
            window = entry_window
        joins.extend(
            (side, row)
            for row in rows_by_account.get(side.account.id, [])
            if abs((row.date - side.recorded_on).days) <= window
            and clearing.amount_on(row, side.account.id) == side.amount
            and not transfers._income_credit(row)
        )
    if joins:
        rejected = transfers._suppressed_pairs(session)
        unlinked = transfers._unlinked_absorbs(session)
        sources = (
            transfers._conversion_sources(session, {side.row.id for side, _ in joins})
            if rejected
            else {}
        )
        possible.update(
            side.key
            for side, row in joins
            if not transfers._absorb_unlinked(unlinked, side.row, row)
            and not transfers._pair_suppressed(row.id, side.row.id, sources, rejected)
        )

    if not split_windows or not any(
        rows_by_account.get(account_id) for account_id in split_windows
    ):
        return possible
    # A bank transaction can cover an overdue line and a newer line off the page.
    first = min(window[1] for window in split_windows.values())
    last = max(window[2] for window in split_windows.values())
    entries = merges.open_entries(
        session,
        account_ids=list(split_windows),
        since=first - timedelta(days=merges.ROW_WINDOW_AFTER_DAYS),
        through=last + timedelta(days=merges.ROW_WINDOW_BEFORE_DAYS),
        user_only=True,
    )
    covers = merges.coverages(session, [window[0] for window in split_windows.values()])
    entries_by_account: dict[UUID, list[merges.Entry]] = defaultdict(list)
    for entry in entries:
        if merges.is_waiting(entry, covers[entry.account.id]):
            entries_by_account[entry.account.id].append(entry)
    fetches = split_backing._fetches(
        session, [row for rows in rows_by_account.values() for row in rows]
    )
    exact: list[tuple[DueSide, merges.Entry, list[Transaction]]] = []
    for account_id, entries_on_account in entries_by_account.items():
        rows = rows_by_account.get(account_id, [])
        if not rows:
            continue
        _, fitting = merges.supported_combinations(account_id, entries_on_account, rows)
        due = {(side.row.id, side.line): side for side in sides if side.account.id == account_id}
        for entry in entries_on_account:
            target = due.get((entry.head.id, entry.line))
            if target is None:
                continue
            near = [row for row in rows if merges.in_row_window(entry.date, row.date)]
            if entry.key in fitting:
                possible.add(target.key)
                continue
            exact.extend(
                (target, entry, [row])
                for row in near
                if clearing.amount_on(row, account_id) == entry.leg
            )
            exact.extend(
                (target, entry, group) for group in split_backing._groups(entry, near, fetches)
            )
    if exact:
        memory = split_backing.memory_keys(
            session, list({row.id for _, _, rows in exact for row in rows})
        )
        fingerprints = [
            (
                side.key,
                [split_backing._fingerprint(entry, [key]) for key in memory[rows[0].id]]
                if len(rows) == 1
                else [split_backing._fingerprint(entry, [memory[row.id][0] for row in rows])],
            )
            for side, entry, rows in exact
        ]
        rejected_fingerprints = set(
            session.scalars(
                select(Suggestion.fingerprint).where(
                    Suggestion.kind == "split_backing",
                    Suggestion.status == suggestions.STATUS_REJECTED,
                    Suggestion.fingerprint.in_({key for _, keys in fingerprints for key in keys}),
                )
            )
        )
        possible.update(
            side for side, keys in fingerprints if rejected_fingerprints.isdisjoint(keys)
        )
    return possible


def overdue(session: Session, candidates: list[DueSide]) -> set[tuple[UUID, UUID, int | None]]:
    if not candidates:
        return set()
    fed = [side for side in candidates if sends_transactions(side.account)]
    syncs = _successful_syncs(session, {side.account.id: side.account for side in fed})
    ready = [side for side in fed if (day := syncs.get(side.account.id)) and day >= side.due_on]
    fitting = _bank_fits(session, ready)
    return {side.key for side in candidates if not sends_transactions(side.account)} | {
        side.key for side in ready if side.key not in fitting
    }


class LateTransfer(BaseModel):
    id: str
    transaction_id: UUID
    line: int | None
    account_id: UUID
    account_name: str
    other_account_name: str | None
    direction: Literal["in", "out"]
    amount: PlainDecimal
    currency: str
    due_on: date
    date: date
    payee: str | None
    headline: str
    context_prefix: Literal["From", "To"] | None
    find_transaction: Literal["split_entry", "expected", "transfer_side"] | None


def _late_rows(
    session: Session, today: date, start: date, account_id: UUID | None
) -> list[Transaction]:
    """Read recorded transfers past a possible deadline, excluding category-only rows."""
    from purser import clearing, lineage, matching, voids

    days = func.coalesce(
        Account.transfer_alert_days,
        case((hand_entries.sends_own_rows_clause(), 7), else_=0),
    )
    entry_day = func.coalesce(Transaction.split_line_date, Transaction.date)
    due_accounts = (
        select(Account.id, days.label("days"))
        .where(
            Account.is_virtual.is_(False),
            Account.closed_at.is_(None),
            days > 0,
            *(() if account_id is None else (Account.id == account_id,)),
            or_(~hand_entries.sends_own_rows_clause(), _bank_history()),
        )
        .cte("transfer_alert_accounts")
        .prefix_with("MATERIALIZED")
    )
    due_sides = (
        select(
            Transaction.id.label("transaction_id"), Posting.account_id, Transaction.split_account_id
        )
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(due_accounts, due_accounts.c.id == Posting.account_id)
        .where(
            Transaction.status.in_(("pending", "posted")),
            Transaction.superseded_by.is_(None),
            lineage.chain_head_clause(),
            ~voids.voided_clause(),
            ~select(ClearedMark.stable_id)
            .where(
                ClearedMark.account_id == Posting.account_id,
                ClearedMark.stable_id == Transaction.stable_id,
            )
            .correlate(Posting, Transaction)
            .exists(),
            or_(
                and_(
                    Transaction.split_account_id.is_(None),
                    ~hand_entries.one_real_account_clause(),
                    Transaction.date + due_accounts.c.days <= today,
                    or_(Transaction.date >= start, matching.pending_transfer_clause()),
                ),
                and_(
                    Transaction.split_account_id != Posting.account_id,
                    entry_day >= start,
                    entry_day + due_accounts.c.days <= today,
                ),
            ),
        )
        .cte("due_transfer_sides")
    )
    receipts = clearing.transfer_receipt_sides(
        select(due_sides.c.transaction_id).where(due_sides.c.split_account_id.is_(None))
    )
    candidates = (
        select(due_sides.c.transaction_id)
        .outerjoin(
            receipts,
            and_(
                receipts.c.head_id == due_sides.c.transaction_id,
                receipts.c.account_id == due_sides.c.account_id,
            ),
        )
        .where(receipts.c.head_id.is_(None))
        .distinct()
    )
    return merges._load(session, session.scalars(candidates))


def _own_attention(session: Session, rows: list[Transaction], today: date) -> set[UUID]:
    """A split's original missing transaction still has its ordinary item and actions."""
    from purser import due_entries, expected, matching, schedule_timing

    if not rows:
        return set()
    open_rows = matching._open_rows(session, rows)
    proposed = matching._proposed_pairs(session, open_rows)
    waiting = due_entries.waiting_for_bank(session, open_rows)
    return {
        row.id
        for row in open_rows
        if expected.attention_of(
            row,
            today,
            proposed=row.id in proposed,
            waiting=row.id in waiting,
            late=hand_entries.is_late(row, today, window=schedule_timing.window_for(session, row)),
        )
        is not None
    }


def _item(
    row: Transaction,
    side: TransferSide,
    other: TransferSide | None,
    account: Account,
    recorded_on: date,
    known_bank_side: bool,
) -> LateTransfer:
    from purser.mcp.asking import money

    amount = abs(side.amount)
    words = f"${amount:,.2f}" if side.currency == "USD" else money(amount, side.currency)
    connected = sends_transactions(account)
    incoming = side.direction == "in"
    if connected:
        verb = "hasn't arrived in" if incoming else "hasn't left"
        headline = f"{words} {verb} {side.account_name}"
    else:
        verb = "arrive in" if incoming else "leave"
        headline = f"Did {words} {verb} {side.account_name}?"
    find: Literal["split_entry", "expected", "transfer_side"] | None = None
    if connected:
        if side.line is not None:
            find = "split_entry"
        elif known_bank_side or row.status == "posted":
            find = "transfer_side"
        else:
            find = "expected"
    line_suffix = f":{side.line}" if side.line is not None else ""
    return LateTransfer(
        id=f"{row.stable_id}{line_suffix}",
        transaction_id=row.stable_id,
        line=side.line,
        account_id=side.account_id,
        account_name=side.account_name,
        other_account_name=other.account_name if other is not None else None,
        direction=side.direction,
        amount=amount,
        currency=side.currency,
        date=recorded_on,
        due_on=recorded_on + timedelta(days=days_for(account)),
        payee=row.payee.name if row.payee is not None else None,
        headline=headline,
        context_prefix=("From" if incoming else "To") if other is not None else None,
        find_transaction=find,
    )


def late_items(session: Session, account_id: UUID | None = None) -> list[LateTransfer]:
    from purser import matching, transfer_clearing

    today = clock.ledger_today()
    start = attention_start_on(session)
    rows = _late_rows(session, today, start, account_id)
    older_pending = [row for row in rows if row.split_account_id is None and row.date < start]
    if older_pending:
        # The SQL predicate narrows to the old pending shape. The old list
        # also required the transfer to be open, with no bank backing yet.
        open_ids = {row.id for row in matching._open_rows(session, older_pending)}
        excluded = {row.id for row in older_pending} - open_ids
        rows = [row for row in rows if row.id not in excluded]
    page = merges.PageReads(session)
    states = transfer_clearing.read(session, rows, today, page=page)
    suppressed = _own_attention(
        session,
        [
            row
            for row in rows
            if row.split_account_id is not None
            and row.id in states
            and states[row.id].overdue_count
            and row.status == "pending"
        ],
        today,
    )
    out = []
    for row in rows:
        found = states.get(row.id)
        if found is None or not found.overdue_count or row.id in suppressed:
            continue
        eligible = [side for side in found.sides if side.overdue]
        if account_id is not None and not any(side.account_id == account_id for side in eligible):
            continue
        known_bank_side = any(side.cleared_by == "bank" for side in found.sides)
        if row.split_account_id is None:
            picked = next((side for side in eligible if side.direction == "in"), eligible[0])
            other = next((side for side in found.sides if side is not picked), None)
            account = next(p.account for p in row.postings if p.account_id == picked.account_id)
            out.append(_item(row, picked, other, account, row.date, known_bank_side))
        else:
            entries = {entry.line: entry for entry in page.entries(row)}
            own = next((side for side in found.sides if side.line is None), None)
            for side in eligible:
                if side.line is None or (account_id is not None and side.account_id != account_id):
                    continue
                entry = entries[side.line]
                if entry.date >= start:
                    out.append(_item(row, side, own, entry.account, entry.date, known_bank_side))
    return sorted(out, key=lambda item: (item.date, item.transaction_id, item.line or 0))
