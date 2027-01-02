"""Move bookable entries from the forecast into the ordinary pending ledger."""

from collections.abc import Collection
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from purser import audit, balances, clock, hand_entries, locks
from purser.core.ledger import Status
from purser.ledger.errors import LedgerError
from purser.models import (
    Account,
    ApiToken,
    Match,
    NetWorthDaily,
    Posting,
    Schedule,
    ScheduleLine,
    Transaction,
)


def dated_status(status: Status, on: date, *, origin: str, scheduled: bool) -> Status:
    if status not in (Status.EXPECTED, Status.PENDING):
        return status
    if scheduled or origin not in hand_entries.HAND_ENTRY_ORIGINS:
        return status
    return Status.PENDING if on <= clock.ledger_today() else Status.EXPECTED


def dated_status_of(_session: Session, tx: Transaction, status: Status, on: date) -> Status:
    if tx.entry_terms is not None:
        return Status.PENDING if status == Status.EXPECTED else status
    if not hand_entries.has_one_real_account(tx):
        return status
    return dated_status(status, on, origin=tx.origin, scheduled=tx.schedule_id is not None)


def bookable_clause() -> ColumnElement[bool]:
    return and_(
        or_(
            Transaction.schedule_id.is_not(None),
            Transaction.entry_terms.is_not(None),
            Transaction.origin.in_(hand_entries.HAND_ENTRY_ORIGINS),
        ),
        hand_entries.one_real_account_clause(),
    )


def open_clause() -> ColumnElement[bool]:
    """Expected rows and their pending successors for settlement and reminders."""
    return and_(
        Transaction.superseded_by.is_(None),
        or_(
            Transaction.status == Status.EXPECTED,
            and_(
                Transaction.status == Status.PENDING,
                bookable_clause(),
            ),
        ),
    )


def is_open(tx: Transaction) -> bool:
    return tx.superseded_by is None and (
        tx.status == Status.EXPECTED
        or (
            tx.status == Status.PENDING
            and (
                tx.schedule_id is not None
                or tx.entry_terms is not None
                or hand_entries.entered_by_hand(tx)
            )
            and hand_entries.has_one_real_account(tx)
        )
    )


def is_plan(tx: Transaction) -> bool:
    """A schedule still owns this row's occurrence actions."""
    return (
        tx.schedule_id is not None
        and tx.entry_terms is None
        and tx.status == Status.EXPECTED
        and tx.superseded_by is None
    )


def capture_terms(session: Session, schedule: Schedule, tx: Transaction) -> dict[str, Any]:
    from purser import schedule_lines, schedule_timing

    amounts = schedule_lines.capture_amounts(session, schedule, tx)
    window = schedule_timing.window_for(session, tx, schedule)
    return {
        "amount_match": schedule.amount_match,
        "within_amount": None if schedule.within_amount is None else str(schedule.within_amount),
        "within_percent": None if schedule.within_percent is None else str(schedule.within_percent),
        "match_days": schedule.match_days,
        **(
            {"timing_early_days": window.early_days, "timing_late_days": window.late_days}
            if window is not None
            else {}
        ),
        "payee_match": schedule.payee_match,
        "payee_match_texts": schedule.payee_match_texts,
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
                "amount": str(amounts.get(index, line.amount)),
                "memo": line.memo,
                "takes_difference": line.takes_difference,
                "from_loan_terms": line.from_loan_terms,
            }
            for index, line in enumerate(schedule.lines)
        ],
    }


def lock_schedule(
    session: Session, schedule_id: UUID, *, skip_locked: bool = False
) -> Schedule | None:
    return session.scalar(
        select(Schedule)
        .where(Schedule.id == schedule_id)
        .with_for_update(key_share=True, skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )


class LinesBusy(LedgerError):
    """A schedule's line account was not held when its occurrence was entered:
    its lines changed after they were read and another writer holds the new
    account. Automatic entry skips the occurrence this pass."""


def line_account_ids(session: Session, schedule_ids: Collection[UUID]) -> dict[UUID, set[UUID]]:
    """schedule id -> the open real accounts its lines name (decision 308):
    entry writes split entries there, so it takes them with the row's own.
    A closed one is left out, as entry leaves out its line."""
    if not schedule_ids:
        return {}
    out: dict[UUID, set[UUID]] = {}
    for schedule_id, account_id in session.execute(
        select(ScheduleLine.schedule_id, ScheduleLine.account_id)
        .join(Account, Account.id == ScheduleLine.account_id)
        .where(
            ScheduleLine.schedule_id.in_(set(schedule_ids)),
            Account.is_virtual.is_(False),
            Account.closed_at.is_(None),
        )
    ).all():
        if account_id is not None:
            out.setdefault(schedule_id, set()).add(account_id)
    return out


def has_lines(session: Session, schedule_id: UUID) -> bool:
    return (
        session.scalar(select(ScheduleLine.id).where(ScheduleLine.schedule_id == schedule_id))
        is not None
    )


def lock_entry_accounts(session: Session, tx: Transaction) -> None:
    """The accounts entering ``tx`` writes to, before the schedule and the
    row (the LOCK ORDER): its own real legs and its schedule's open line
    accounts."""
    ids = {p.account_id for p in tx.postings if not p.account.is_virtual}
    if tx.schedule_id is not None:
        ids |= line_account_ids(session, [tx.schedule_id]).get(tx.schedule_id, set())
    locks.lock_accounts(session, ids)


def _hold_line_accounts(session: Session, schedule: Schedule) -> None:
    """Read the schedule's lines afresh under its lock and take their open
    accounts without waiting: the caller took them before the schedule, so
    only an account a concurrent schedule edit added can be missing, and
    then another writer holds it (``LinesBusy``)."""
    session.expire(schedule, ["lines"])
    wanted = line_account_ids(session, [schedule.id]).get(schedule.id, set())
    if len(locks.lock_accounts(session, wanted, skip_locked=True)) != len(wanted):
        raise LinesBusy(
            "the schedule's lines changed while it was entered and an account is busy; try again"
        )


class MatchProposed(LedgerError):
    """A planned occurrence holds a proposed match. The sentence is for a
    person, so it names the bank row by its date; ``detail`` has the ids an
    agent acts on: ``match_id`` to confirm or reject, ``posted_id`` to match."""

    code = "match_proposed"

    def __init__(self, match_id: UUID, posted_id: UUID, on: date) -> None:
        super().__init__(
            f"the bank transaction of {on.isoformat()} is proposed for this occurrence: confirm "
            "that match, or reject it and then mark the occurrence paid"
        )
        self.ids = {"match_id": str(match_id), "posted_id": str(posted_id)}

    @property
    def detail(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self), **self.ids}


def live_match(session: Session, tx: Transaction) -> tuple[UUID, UUID, date] | None:
    """The match that holds ``tx``: its id, its bank row and that row's date."""
    from purser import matching

    return (
        session.execute(
            select(Match.id, Match.posted_id, Transaction.date)
            .join(Transaction, Transaction.id == Match.posted_id)
            .where(Match.expected_id == tx.id, Match.state.in_(matching.LIVE_MATCH_STATES))
        )
        .tuples()
        .first()
    )


def _unsized(tx: Transaction) -> bool:
    """Planned at nothing, because its schedule has no figure for it (#1927)."""
    return not any(p.amount for p in tx.postings)


def refuse_unsized(tx: Transaction) -> None:
    """A payment with no amount cannot count: entering it, Post, Mark paid and
    a match refuse it."""
    if is_plan(tx) and _unsized(tx):
        raise LedgerError("this payment has no amount yet: set its amount first")


def refuse_proposed(session: Session, tx: Transaction) -> None:
    """Post and Mark paid refuse a planned occurrence that holds a proposed
    match, as entry leaves it planned: the bank row proposed for it already
    counts. The caller holds the row."""
    if is_plan(tx) and (held := live_match(session, tx)) is not None:
        raise MatchProposed(*held)


def _enter_locked(
    session: Session, tx: Transaction, schedule: Schedule, token: ApiToken | None
) -> bool:
    from purser import occurrences, schedule_lines, schedules
    from purser.ledger.accounts import _assert_accounts_open

    if live_match(session, tx) is not None:
        return False
    _hold_line_accounts(session, schedule)
    _assert_accounts_open(session, {p.account_id for p in tx.postings})
    schedules.refresh_entry_amount(session, schedule, tx)
    if _unsized(tx):
        return False  # it stays planned, and late once its day has passed
    answer = occurrences.describe(session, tx)
    tx.entry_terms = {
        **capture_terms(session, schedule, tx),
        # The payment keeps what the schedule said of its amount that day.
        "amount_answer": {
            "estimated": answer["amount_estimated"],
            "source": answer["amount_source"],
        },
    }
    tx.status = Status.PENDING.value
    session.flush()
    # A scheduled split is real from entry onward (decision 308).
    schedule_lines.entry_split(session, tx=tx, token=token)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="transaction.enter",
        entity_type="transaction",
        entity_id=tx.id,
        before={"status": "expected"},
        after={"status": "pending", "schedule_id": str(schedule.id)},
    )
    return True


def enter(session: Session, *, tx_id: UUID, token: ApiToken) -> Transaction:
    from purser import ledger, schedules
    from purser.admin import security

    if not security.can_write(token.scopes):
        raise LedgerError("entering a scheduled transaction requires write scope")
    candidate = ledger.get_transaction(session, tx_id)
    if not is_plan(candidate) or candidate.schedule_id is None:
        raise LedgerError("only a scheduled transaction that is still planned can be entered")
    lock_entry_accounts(session, candidate)
    schedule = lock_schedule(session, candidate.schedule_id)
    assert schedule is not None
    tx = ledger.lock_transaction(session, tx_id)
    if not is_plan(tx):
        raise LedgerError("only a scheduled transaction that is still planned can be entered")
    if _enter_locked(session, tx, schedule, token):
        schedules.refresh_next_due(session, schedule)
        _dirty(session, tx.date)
    refuse_unsized(tx)
    return tx


def enter_edited_occurrence(
    session: Session, tx: Transaction, schedule: Schedule, token: ApiToken
) -> None:
    """Finish a due date edit with its accounts, schedule, and row locked."""
    from purser import schedules

    if not (
        is_plan(tx)
        and tx.date <= clock.ledger_today()
        and schedule.status == "active"
        and not schedule.timing_varies
        and schedule.autopost_policy == "auto_post"
    ):
        return
    try:
        entered = _enter_locked(session, tx, schedule, token)
    except LinesBusy:  # raised before entry writes anything
        return  # it stays planned; the next automatic entry enters it
    if entered:
        schedules.refresh_next_due(session, schedule)
        _dirty(session, tx.date)


def enter_marked_paid(
    session: Session, tx: Transaction, schedule: Schedule, token: ApiToken
) -> bool:
    """Mark paid on a planned occurrence whose schedule has lines enters it
    first (decision 308), so its split is written as entry writes it; the
    caller then posts it. The caller holds the entry accounts, the schedule
    and the row."""
    from purser import schedules

    if not is_plan(tx) or not has_lines(session, schedule.id):
        return False
    if not _enter_locked(session, tx, schedule, token):
        return False
    schedules.refresh_next_due(session, schedule)
    _dirty(session, tx.date)
    return True


def _dirty(session: Session, first: date) -> None:
    balances.mark_dirty(session, first)
    session.execute(delete(NetWorthDaily).where(NetWorthDaily.as_of >= first))


def waiting_for_bank(session: Session, rows: Collection[Transaction]) -> set[UUID]:
    """Bookable pending entries still using the expected-entry actions.

    The register uses the same decision as writes, including before the
    feed's coverage date where it shows no clearing mark. Nothing waits on an
    account that sends no rows of its own (``hand_entries.sends_own_rows``).
    """
    from purser import matching, transfers

    waiting = [
        tx
        for tx in rows
        if tx.status == Status.PENDING
        and not tx.source_fetch_id
        and is_open(tx)
        and any(
            not p.account.is_virtual
            and hand_entries.sends_own_rows(p.account)
            # A split waits only on its own leg: its [Account] lines are
            # split entries their own accounts' rows settle (decision 308).
            and (tx.split_account_id is None or p.account_id == tx.split_account_id)
            for p in tx.postings
        )
    ]
    scheduled_transfers = transfers.waiting_fed_sides(
        session, rows=[tx for tx in rows if tx.entry_terms is not None]
    )
    return (
        {tx.id for tx in waiting} - matching.bank_line_ids(session, waiting)
    ) | scheduled_transfers.keys()


# Why Post is refused where ``stays_pending`` holds.
STAYS_PENDING = (
    "an entry on this account is not posted by hand: it counts while it is pending, and stays "
    "open so that the lender's or bank's own transaction, if one comes, can match it"
)


def stays_pending(session: Session, tx: Transaction) -> bool:
    """Whether an open entry is on a loan or property with a feed, where it
    is entered and never posted by hand (decision 469). Pending, it counts,
    in the comparison with the reported balance too, and the lender's own row
    can still settle it. Posted, it could not: both would count as spending
    for good, because the comparison corrects only the balance."""
    from purser import matching

    return (
        (is_plan(tx) or tx.entry_terms is not None or hand_entries.entered_by_hand(tx))
        and is_open(tx)
        and hand_entries.has_one_real_account(tx)
        and any(
            p.account.connection_id is not None and not hand_entries.sends_own_rows(p.account)
            for p in tx.postings
            if tx.split_account_id is None or p.account_id == tx.split_account_id
        )
        and not matching.bank_line_ids(session, [tx])
    )


def feed_adjustment_balance(
    session: Session, account_id: UUID, through: date
) -> tuple[Decimal, Decimal, int]:
    """One snapshot of the balance the feed can adjust, omitting local dues.

    Pending bank receipts and their unlink clones keep their import origin
    and fetch. Local pending edits happen in place, so exclusion and summing
    must use the same snapshot. A loan's or property's reported balance is
    compared with the whole register instead (decision 469,
    ``importer._record_reported_balance``).
    """
    from purser import lineage, merges, transfers
    from purser.models import Account

    waiting = and_(
        Transaction.status == Status.PENDING,
        Transaction.source_fetch_id.is_(None),
        Transaction.superseded_by.is_(None),
        bookable_clause(),
        lineage.own_bank_leg_clause(),
    )
    postings = Decimal(
        session.scalar(
            select(func.sum(Posting.amount))
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.account_id == account_id,
                Transaction.date <= through,
                Transaction.status.in_((Status.PENDING, Status.POSTED)),
                lineage.chain_head_clause(),
                ~waiting,
            )
        )
        or 0
    )
    account = session.get_one(Account, account_id)
    held, count = merges.held_for_waiting(session, account, through)
    _, offset = transfers.entered_bank_offsets(session, account_id, through=through)
    return postings + offset - held, held, count


def _promote_schedules(
    session: Session,
    today: date,
    schedule_ids: Collection[UUID] | None = None,
    *,
    deferred: Collection[UUID] = (),
) -> list[date]:
    from purser import ledger, schedules

    rows = session.scalars(
        select(Transaction)
        .join(Schedule, Schedule.id == Transaction.schedule_id)
        .options(selectinload(Transaction.postings).selectinload(Posting.account))
        .where(
            Transaction.status == Status.EXPECTED,
            Transaction.superseded_by.is_(None),
            Transaction.date <= today,
            Schedule.status == "active",
            Schedule.autopost_policy == "auto_post",
            Schedule.timing_varies.is_(False),
            *((Schedule.id.in_(schedule_ids),) if schedule_ids is not None else ()),
            *((Transaction.id.not_in(deferred),) if deferred else ()),
        )
        .order_by(Transaction.schedule_id, Transaction.id)
    ).all()
    lines = line_account_ids(session, {row.schedule_id for row in rows if row.schedule_id})
    accounts = locks.lock_accounts(
        session,
        {p.account_id for row in rows for p in row.postings if not p.account.is_virtual}
        | {a for row in rows if row.schedule_id for a in lines.get(row.schedule_id, set())},
        skip_locked=True,
    )
    open_ids = {a.id for a in accounts if a.closed_at is None}
    owners: dict[UUID, Schedule | None] = {}
    changed: list[date] = []
    touched: set[UUID] = set()
    for row in rows:
        owner_id = row.schedule_id
        assert owner_id is not None
        if not {p.account_id for p in row.postings if not p.account.is_virtual} <= open_ids:
            continue
        if owner_id not in owners:
            owners[owner_id] = lock_schedule(session, owner_id, skip_locked=True)
        owner = owners[owner_id]
        if (
            owner is None
            or owner.timing_varies
            or owner.autopost_policy != "auto_post"
            or owner.status != "active"
        ):
            continue
        try:
            tx = ledger.lock_transaction(session, row.id, skip_locked=True)
        except ledger.RowBusy:
            continue
        if not (is_plan(tx) and tx.date <= today):
            continue
        if schedules.leave_unentered(session, owner, tx):
            touched.add(owner.id)
            continue
        try:
            entered = _enter_locked(session, tx, owner, None)
        except LinesBusy:  # raised before entry writes anything
            continue  # a line account another writer holds: the next pass enters it
        if entered:
            touched.add(owner.id)
            changed.append(tx.date)
    for owner_id in sorted(touched):
        owner = owners[owner_id]
        assert owner is not None
        schedules.refresh_next_due(session, owner)
    return changed


def enter_hand_entries(
    session: Session, ids: Collection[UUID], *, token_id: UUID | None
) -> list[Transaction]:
    """Enter manual transactions still ``expected`` that a person says the
    bank's balance has (DESIGN §5.21): a transfer recorded ahead of the bank,
    or an entry whose date has come before ``promote`` ran. They count from
    now on and stay open for their bank rows."""
    from purser import ledger

    entered = []
    for tx_id in sorted(set(ids)):
        tx = ledger.lock_transaction(session, tx_id)
        if tx.status == Status.PENDING:  # entered meanwhile
            continue
        if not hand_entries.is_hand_entry(tx) or tx.date > clock.ledger_today():
            raise LedgerError(f"transaction {tx.stable_id} changed meanwhile; read it again")
        tx.status = Status.PENDING.value
        entered.append(tx)
        audit.record(
            session,
            actor_token_id=token_id,
            action="transaction.enter",
            entity_type="transaction",
            entity_id=tx.id,
            before={"status": "expected"},
            after={"status": "pending"},
        )
    if entered:
        session.flush()
        _dirty(session, min(tx.date for tx in entered))
    return entered


def promote_schedules(
    session: Session, *, today: date, schedule_ids: Collection[UUID] | None = None
) -> None:
    dates = _promote_schedules(session, today, schedule_ids)
    if dates:
        _dirty(session, min(dates))


def promote(session: Session, *, today: date, deferred: Collection[UUID] = ()) -> int:
    """Book an eligible row in place and retain the occurrence's slot."""
    scheduled = _promote_schedules(session, today, deferred=deferred)
    due = (
        select(Transaction.id)
        .where(
            Transaction.status == Status.EXPECTED,
            Transaction.superseded_by.is_(None),
            Transaction.date <= today,
            Transaction.schedule_id.is_(None),
            bookable_clause(),
        )
        .order_by(Transaction.id)
        .with_for_update()
    )
    rows = session.execute(
        update(Transaction)
        .where(Transaction.id.in_(due))
        .values(status=Status.PENDING)
        .returning(Transaction.date, Transaction.schedule_id)
    ).all()
    dates = [*scheduled, *(row.date for row in rows)]
    if not dates:
        return 0
    first = min(dates)
    _dirty(session, first)
    audit.record(
        session,
        actor_token_id=None,
        action="transactions.due",
        entity_type="system",
        after={
            "first_date": first.isoformat(),
            "hand_entries": len(rows),
            "occurrences": len(scheduled),
        },
    )
    return len(dates)


def run_job(*, deferred: Collection[UUID] = ()) -> None:
    """Book dues in a transaction with its own account and occurrence locks."""
    from purser.db import get_sessionmaker

    with get_sessionmaker().begin() as session:
        promote(session, today=clock.ledger_today(), deferred=deferred)
