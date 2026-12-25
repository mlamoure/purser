"""An account's starting balance from the bank (issue #585, DESIGN §7.5,
decision 123).

A bank feed delivers about three months of transactions and no balance from
before them, so a newly mapped account reads far from what the bank reports.
The starting balance is ONE system entry that stands for everything before
the first transaction Purser holds: the account against
``equity.opening_balances`` (neither income nor spending), dated the day
before the account's earliest row, so every balance from that row onward
agrees with the bank.

Purser derives it; nobody passes a date, a sign or a basis:

    amount = reported - ledger(basis) - older

- ``reported``: the bank's balance in the latest sync's fetch, in the feed's
  own sign (a card is negative when owed, as in the ledger).
- ``ledger(basis)``: the account's sum over ALL recorded dates on the drift
  check's basis (§7.3) at the moment it was set, so rows the bank dates ahead
  of the ledger day are counted and there is no day to wait for. What still
  waits for its bank row is left out (open manual and entered scheduled
  transactions, waiting split entries); an entered scheduled transfer's side
  counts from its bank row (``_bank_anchor_sums``).
- ``older``: every row that has since arrived dated before the ``horizon``,
  the earliest row the account held when it was set. The starting balance
  stood for exactly those rows, so it gives way by their sum and moves to
  before the new earliest one: importing older history never changes a
  balance on or after the horizon.

A feed-holdings brokerage account takes the same entry when its investment
history first lands from Plaid (decision 194, :func:`land`): set on the
broker's trusted cash on its balance day, or on Purser's own cash, so the
balance from that day on does not move; afterwards it is a starting balance
like any other.

What it is not: a reconciliation (§3.7). It records no reconciliation; a
person's "the statement said X on D" stays an explicit write. Setting,
setting again or removing it is never refused because the account was
reconciled (decision 215). The one thing a reconciliation changes: the entry
follows the bank's learned basis only while the account has no reconciliation
that stands (:func:`reseat`), since the person's reconcile already absorbed
the difference the switch would post.

:func:`reseat` recomputes the entry from the stored facts and replaces it
through the ledger's correction pair when it differs. It runs after every
sync, backfill, refetch, archive replay, manual import and mapping, each
account in its own savepoint: like the drift check and the brokerage true-up,
a failure never fails the import.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from itertools import pairwise
from typing import Any

import structlog
from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from purser import audit, clock, events, ledger
from purser.core import ledger as core
from purser.feed import drift
from purser.models import (
    Account,
    AccountStartingBalance,
    Posting,
    Transaction,
)

log = structlog.get_logger()

PAYEE = "Starting balance"
DESCRIPTION = "Balance before the first transaction, from the bank's reported balance"
# A brokerage account's, set when its history arrived (decision 194): on the
# broker's trusted cash or on Purser's own.
BROKERAGE_DESCRIPTION = (
    "Cash before the first transaction, as the account stood when its history arrived"
)
REMOVED_DESCRIPTION = "Starting balance removed"

# Why a starting balance was written, on the audit row and the event.
SET = "set"
OLDER_HISTORY = "older_history"
BASIS = "basis"
REMOVED = "removed"
RESET = "reset"


class StartingBalanceError(ledger.LedgerError):
    """The account cannot take a starting balance from the bank (422).
    ``code`` names the reason for a caller that branches on it."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Outcome:
    """What a call did, or on a dry run would do. Amounts are in ledger sign
    (a card is negative when owed)."""

    account: Account
    status: str  # set | unchanged | removed | none
    amount: Decimal
    entry_date: date | None  # None when nothing is posted
    basis: str | None
    reported: Decimal | None  # the bank's balance it was derived from
    balance_date: date | None
    transaction_id: uuid.UUID | None
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "account_id": str(self.account.id),
            "status": self.status,
            "amount": str(self.amount),
            "entry_date": self.entry_date.isoformat() if self.entry_date else None,
            "basis": self.basis,
            "bank_balance": str(self.reported) if self.reported is not None else None,
            "bank_balance_date": self.balance_date.isoformat() if self.balance_date else None,
            "transaction_id": str(self.transaction_id) if self.transaction_id else None,
            "dry_run": self.dry_run,
        }


def _q(value: Decimal) -> Decimal:
    quantized = core.quantize(value)
    return quantized if quantized != 0 else core.quantize(Decimal(0))


def _lock(session: Session, account_id: uuid.UUID, *, skip_locked: bool = False) -> Account | None:
    """The account row, locked and read fresh (account before watermark,
    decision 88). An automatic pass never waits for another writer's lock: it
    may already hold the balance watermark that writer needs next, so a busy
    account is skipped and picked up by the next pass."""
    return session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(key_share=True, skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _own_rows() -> Any:
    """Transactions that carry a leg on equity.opening_balances and are
    Purser's own: the starting balance and every link of its correction
    chain. An opening balance a file import booked there (issue #860) is
    history like any imported row: it counts among the rows before the
    horizon, so the starting balance gives way to it."""
    opening = aliased(Account)
    leg = aliased(Posting)
    row = aliased(Transaction)
    return (
        select(leg.transaction_id)
        .join(opening, opening.id == leg.account_id)
        .join(row, row.id == leg.transaction_id)
        .where(opening.path == ledger.OPENING_PATH, row.origin != core.Origin.IMPORT.value)
    )


def _history(
    session: Session, account_id: uuid.UUID, *, before: date | None = None
) -> tuple[Decimal, date | None]:
    """(sum, earliest date) of the account's live rows other than its starting
    balance: chain heads, pending or posted. ``before`` restricts them to
    rows dated before that day."""
    reversal = aliased(Transaction)
    query = (
        select(func.coalesce(func.sum(Posting.amount), 0), func.min(Transaction.date))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id == account_id,
            Transaction.status.in_(["pending", "posted"]),
            ~exists().where(reversal.reverses_id == Transaction.id),
            Transaction.id.not_in(_own_rows()),
        )
    )
    if before is not None:
        query = query.where(Transaction.date < before)
    total, earliest = session.execute(query).one()
    return _q(Decimal(total)), earliest


def get(session: Session, account_id: uuid.UUID) -> AccountStartingBalance | None:
    return session.get(AccountStartingBalance, account_id)


def entry_ids(session: Session, tx_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Which of ``tx_ids`` are a starting balance as it stands now (one
    query, for the register's label)."""
    if not tx_ids:
        return set()
    found = session.execute(
        select(AccountStartingBalance.transaction_id).where(
            AccountStartingBalance.transaction_id.in_(tx_ids)
        )
    ).scalars()
    return {tx_id for tx_id in found if tx_id is not None}


def _entry_date(row: AccountStartingBalance, earliest: date | None) -> date:
    first = min(row.horizon, earliest) if earliest is not None else row.horizon
    return core.days_before(first)


def _amount(row: AccountStartingBalance, basis: str, older: Decimal) -> Decimal:
    before = row.posted_before if basis == drift.POSTED_ONLY else row.pending_before
    return _q(Decimal(row.reported) - Decimal(before) - older)


def _describe(session: Session, account: Account, row: AccountStartingBalance) -> Outcome:
    tx = session.get(Transaction, row.transaction_id) if row.transaction_id else None
    return Outcome(
        account=account,
        status="unchanged",
        amount=_q(Decimal(row.amount)),
        entry_date=tx.date if tx is not None else None,
        basis=row.basis,
        reported=_q(Decimal(row.reported)),
        balance_date=row.balance_date,
        transaction_id=row.transaction_id,
    )


def _write(
    session: Session,
    account: Account,
    row: AccountStartingBalance,
    *,
    amount: Decimal,
    on: date,
    actor_token_id: uuid.UUID | None,
    reason: str,
) -> Transaction | None:
    """Make the ledger entry say ``amount`` on ``on``: post it when there is
    none yet, replace it through the correction pair otherwise (a posted row
    is corrected, never edited; zero keeps the chain with a zero head)."""
    previous = _q(Decimal(row.amount))
    opening = ledger.opening_balances_account(session)
    currency = account.currency.strip()
    described = BROKERAGE_DESCRIPTION if account.type == "brokerage" else DESCRIPTION
    tx: Transaction | None
    if row.transaction_id is None:
        if amount == 0:
            tx = None
        else:
            tx = ledger.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(opening.id),
                amount=amount,
                date=on,
                payee_name=PAYEE,
                description=described,
                requested_status=core.Status.POSTED,
                origin=core.Origin.SYSTEM,
                token=None,
                system_leg=True,
            )
    else:
        head = ledger.lock_transaction(session, row.transaction_id)
        tx = ledger.reverse_and_replace_with_specs(
            session,
            tx=head,
            token=None,
            replacement_specs=[
                core.PostingSpec(account_id=account.id, amount=amount, currency=currency),
                core.PostingSpec(account_id=opening.id, amount=_q(-amount), currency=currency),
            ],
            date=on,
            payee_name=PAYEE,
            description=REMOVED_DESCRIPTION if reason == REMOVED else described,
            origin=core.Origin.SYSTEM,
            action="account.starting_balance_replace",
            audit_extra={"account_id": str(account.id), "reason": reason},
        )
    row.transaction_id = tx.id if tx is not None else None
    row.amount = amount
    row.updated_at = clock._utc_now()
    session.flush()
    facts = {
        "account_id": str(account.id),
        "reason": reason,
        "amount": str(amount),
        "previous_amount": str(previous),
        "date": on.isoformat(),
        "basis": row.basis,
        "bank_balance": str(_q(Decimal(row.reported))),
        "bank_balance_date": row.balance_date.isoformat() if row.balance_date else None,
        "raw_fetch_id": str(row.raw_fetch_id),
        "transaction_id": str(tx.id) if tx is not None else None,
    }
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="account.starting_balance",
        entity_type="account",
        entity_id=account.id,
        before={"amount": str(previous)},
        after=facts,
    )
    events.emit(
        session,
        type_="account.starting_balance_set",
        entity_type="account",
        entity_id=account.id,
        payload={"path": account.path, "currency": currency, **facts},
    )
    return tx


def _refuse(code: str, message: str) -> StartingBalanceError:
    return StartingBalanceError(message, code=code)


def _bank_snapshot(session: Session, account: Account) -> tuple[Any, Any, drift.DriftComparison]:
    """The bank's latest balance for ``account`` and the sync fetch it came
    from, refusing (``StartingBalanceError``) where it cannot be used."""
    from purser.feed import snapshot as snapshot_service
    from purser.feed.service import latest_sync_fetch

    if account.type not in drift.ELIGIBLE_TYPES:
        raise _refuse(
            "account_type",
            f"{account.path} is a {account.type} account; a starting balance from the bank "
            f"is for {', '.join(sorted(drift.ELIGIBLE_TYPES))} accounts",
        )
    snap = snapshot_service.bank_report(session, account, clock.ledger_today())
    if snap.status != "ok" or snap.comparison_unavailable is not None or snap.balance is None:
        why = snap.comparison_unavailable or snap.status
        raise _refuse(
            str(why),
            f"{account.path} has no bank balance Purser can use ({why}); it needs a mapped, "
            "open account whose bank reported a balance in its currency in the latest sync",
        )
    if snap.freshness == "stale":
        raise _refuse(
            "stale_balance",
            f"the bank's balance for {account.path} is {snap.age_days} days old; sync the "
            "connection first",
        )
    assert account.connection_id is not None  # snapshot status ok
    raw = latest_sync_fetch(session, account.connection_id)
    assert raw is not None  # snapshot status ok
    # Local entries belong in the register, alongside the bank's starting figure.
    comp = drift.live_compare(session, account=account, sf_account={"balance": snap.balance})
    assert comp is not None
    return snap, raw, comp


def _bank_anchor_sums(session: Session, account: Account) -> tuple[Decimal, Decimal]:
    from purser import clearing, due_entries, merges, transfers

    sides = clearing.balance_sides(session, [account], clock.ledger_today())
    local = {
        tx_id: side.amount
        for (tx_id, _), side in sides.items()
        if side.mark.status == "not_cleared"
    }
    local_pending = set(
        session.scalars(
            select(Transaction.id).where(
                Transaction.id.in_(local),
                Transaction.status == "pending",
                due_entries.open_clause(),
                or_(
                    Transaction.split_account_id.is_(None),
                    Transaction.split_account_id == account.id,
                ),
            )
        )
    )
    held_posted = Decimal(0)
    held_pending = sum((local[tx_id] for tx_id in local_pending), Decimal(0))
    for entry in merges.waiting_entries(session, account_ids=[account.id]):
        held_pending += entry.leg
        if entry.head.status == "posted":
            held_posted += entry.leg
    posted, included, _ = drift._ledger_sums(session, [account.id]).get(
        account.id, (Decimal(0), Decimal(0), None)
    )
    posted_offset, included_offset = transfers.entered_bank_offsets(session, account.id)
    return posted + posted_offset - held_posted, included + included_offset - held_pending


def set_from_bank(
    session: Session,
    *,
    account_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
    dry_run: bool = False,
) -> Outcome:
    """Give ``account_id`` a starting balance from the bank's latest reported
    balance. Idempotent: an account that has one is answered with it
    (``status = unchanged``). Raises :class:`StartingBalanceError` when the
    bank's figure cannot be used, naming why."""

    account = _lock(session, account_id)
    if account is None:
        raise ledger.NotFoundError(f"account {account_id} not found")
    if account.is_virtual:
        raise _refuse("not_an_account", f"{account.path} is a category, not an account")
    existing = get(session, account.id)
    if existing is not None:
        return _describe(session, account, existing)
    snap, raw, comp = _bank_snapshot(session, account)
    posted, pending = _bank_anchor_sums(session, account)
    basis = comp.basis if comp.pinned else _fresh_basis(session, account)
    _, earliest = _history(session, account.id)
    horizon = earliest or snap.balance_date or clock.ledger_today()
    row = AccountStartingBalance(
        account_id=account.id,
        transaction_id=None,
        raw_fetch_id=raw.id,
        balance_date=snap.balance_date,
        reported=_q(snap.balance),
        posted_before=_q(posted),
        pending_before=_q(pending),
        basis=basis,
        horizon=horizon,
        amount=_q(Decimal(0)),
        created_by=actor_token_id,
    )
    amount = _amount(row, basis, Decimal(0))
    on = _entry_date(row, earliest)
    outcome = Outcome(
        account=account,
        status="set",
        amount=amount,
        entry_date=on if amount != 0 else None,
        basis=basis,
        reported=row.reported,
        balance_date=row.balance_date,
        transaction_id=None,
        dry_run=dry_run,
    )
    if dry_run:
        return outcome
    session.add(row)
    session.flush()
    tx = _write(
        session, account, row, amount=amount, on=on, actor_token_id=actor_token_id, reason=SET
    )
    return Outcome(
        account=account,
        status="set",
        amount=amount,
        entry_date=tx.date if tx is not None else None,
        basis=basis,
        reported=row.reported,
        balance_date=row.balance_date,
        transaction_id=tx.id if tx is not None else None,
    )


def reset_from_bank(
    session: Session,
    *,
    account_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
    dry_run: bool = False,
) -> Outcome:
    """Set an account's starting balance again IN PLACE, from the bank's
    latest balance and the ledger as it is now (decision 174): the one call
    that re-counts what the starting balance stands for, so a void it could
    not judge (``counted_for_line`` failing closed) can proceed. Where
    the ledger is unchanged (a purge and a replay re-landed the same rows),
    the figure is the same and the reset only records the new moment. An
    account with none is given one (``set_from_bank``)."""
    account = _lock(session, account_id)
    if account is None:
        raise ledger.NotFoundError(f"account {account_id} not found")
    row = get(session, account.id)
    if row is None:
        return set_from_bank(
            session, account_id=account_id, actor_token_id=actor_token_id, dry_run=dry_run
        )
    if account.closed_at is not None:
        raise ledger.LedgerError(f"{account.path} is closed (read-only); reopen it first")
    snap, raw, comp = _bank_snapshot(session, account)
    current = _q(Decimal(row.amount))
    # The ledger's sums less the entry itself: what the account holds besides it.
    posted, pending = _bank_anchor_sums(session, account)
    posted_before = _q(posted - current)
    pending_before = _q(pending - current)
    basis = comp.basis if comp.pinned else _fresh_basis(session, account)
    _, earliest = _history(session, account.id)
    reported = _q(snap.balance)
    amount = _q(reported - (posted_before if basis == drift.POSTED_ONLY else pending_before))
    horizon = earliest or snap.balance_date or clock.ledger_today()
    outcome = Outcome(
        account=account,
        status="set",
        amount=amount,
        entry_date=None,
        basis=basis,
        reported=reported,
        balance_date=snap.balance_date,
        transaction_id=row.transaction_id,
        dry_run=dry_run,
    )
    if dry_run:
        return outcome
    from sqlalchemy import func as sql_func

    row.raw_fetch_id = raw.id
    row.balance_date = snap.balance_date
    row.reported = reported
    row.posted_before = posted_before
    row.pending_before = pending_before
    row.basis = basis
    row.horizon = horizon
    row.created_by = actor_token_id
    # "When it was set" (what counted_for_line reads) is now.
    row.created_at = session.execute(select(sql_func.now())).scalar_one()
    session.flush()
    on = _entry_date(row, earliest)
    tx = session.get(Transaction, row.transaction_id) if row.transaction_id else None
    if amount != current or (tx is not None and tx.date != on):
        tx = _write(
            session, account, row, amount=amount, on=on, actor_token_id=actor_token_id, reason=RESET
        )
    else:
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="account.starting_balance",
            entity_type="account",
            entity_id=account.id,
            before={"amount": str(current)},
            after={"account_id": str(account.id), "reason": RESET, "amount": str(amount)},
        )
    return Outcome(
        account=account,
        status="set",
        amount=amount,
        entry_date=tx.date if tx is not None else None,
        basis=basis,
        reported=reported,
        balance_date=snap.balance_date,
        transaction_id=tx.id if tx is not None else None,
    )


def _fresh_basis(session: Session, account: Account) -> str:
    """The basis to derive a new starting balance on: the one the account's
    sync history shows, else pending-inclusive. Without evidence the per-sync
    rule picks whichever delta is smaller, which between two figures that
    both lack the whole history says nothing; pending-inclusive is a bank's
    "current balance" and the comparison's own tie-break."""
    return _evident_basis(session, account) or drift.PENDING_INCLUSIVE


def remove(
    session: Session,
    *,
    account_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
    dry_run: bool = False,
) -> Outcome:
    """Take the starting balance out again: the entry is reversed to zero
    (its chain stays, as for every correction) and Purser stops keeping it.
    ``status = none`` when the account has none."""
    account = _lock(session, account_id)
    if account is None:
        raise ledger.NotFoundError(f"account {account_id} not found")
    row = get(session, account.id)
    if row is None:
        return Outcome(account, "none", _q(Decimal(0)), None, None, None, None, None, dry_run)
    if account.closed_at is not None:
        raise ledger.LedgerError(f"{account.path} is closed (read-only); reopen it first")
    was = _describe(session, account, row)
    outcome = Outcome(
        account=account,
        status="removed",
        amount=_q(Decimal(0)),
        entry_date=None,
        basis=row.basis,
        reported=was.reported,
        balance_date=row.balance_date,
        transaction_id=None,
        dry_run=dry_run,
    )
    if dry_run:
        return outcome
    if row.transaction_id is not None and Decimal(row.amount) != 0:
        _write(
            session,
            account,
            row,
            amount=_q(Decimal(0)),
            on=was.entry_date or _entry_date(row, None),
            actor_token_id=actor_token_id,
            reason=REMOVED,
        )
    else:
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="account.starting_balance",
            entity_type="account",
            entity_id=account.id,
            before={"amount": str(_q(Decimal(row.amount)))},
            after={"account_id": str(account.id), "reason": REMOVED, "amount": "0.0000"},
        )
    session.delete(row)
    session.flush()
    return outcome


# ---------------------------------------------------------------------------
# A feed-holdings brokerage account's history arriving (decision 194)
# ---------------------------------------------------------------------------

HISTORY_ARRIVED = "history_arrived"
TRUE_UP_REVERSED = "Balance adjustment taken back: the account's transactions arrived"


@dataclass(frozen=True)
class Landing:
    """The figure a brokerage account's first rows are set on: its cash on
    ``balance_date`` (day B) before they land, the broker's trusted figure
    (``trusted``) or Purser's own."""

    balance_date: date
    reported: Decimal
    raw_fetch_id: uuid.UUID
    trusted: bool


def _has_imported_row(session: Session, account_id: uuid.UUID) -> bool:
    return (
        session.execute(
            select(Posting.id)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.account_id == account_id,
                Transaction.origin == core.Origin.IMPORT.value,
            )
            .limit(1)
        ).first()
        is not None
    )


def landing(
    session: Session,
    *,
    account: Account,
    sf_account: dict[str, Any],
    raw_fetch: Any,
    stale_days: int,
) -> Landing | None:
    """Asked before a provider's investment rows are imported: the figure
    to set the account's starting balance on if this import brings a
    feed-holdings brokerage account its first cash rows (it holds no
    imported row and no starting balance; the importer lands it only when
    at least one row was imported), else None. The figure is the true-up's
    trusted target cash on its balance day when the account keeps in step
    with the broker and the fetch gives one; otherwise Purser's own cash,
    pending included, on the fetch's ledger day."""
    from purser import reconciliation
    from purser.feed import trueup

    if (
        account.holdings_source != "feed"
        or account.type != "brokerage"
        or get(session, account.id) is not None
        or _has_imported_row(session, account.id)
    ):
        return None
    if account.balance_true_up:
        found = trueup.target_cash(
            session,
            account=account,
            sf_account=sf_account,
            raw_fetch=raw_fetch,
            stale_days=stale_days,
        )
        if not isinstance(found, trueup.Outcome):
            return Landing(found.balance_date, _q(found.cash), raw_fetch.id, trusted=True)
    on = clock.ledger_date(raw_fetch.fetched_at)
    cash = reconciliation.ledger_balance(
        session, account.id, on, reconciliation.BASIS_PENDING_INCLUSIVE
    )
    return Landing(on, _q(Decimal(cash)), raw_fetch.id, trusted=False)


def _reverse_true_ups(session: Session, account: Account) -> list[str]:
    """Every standing true-up of the account reversed to zero (the
    correction pair), oldest first: the rows that arrived say what that cash
    was. Taken without waiting: the import may hold the balance watermark
    already, so one another writer holds stays standing and counts as a row.
    One a person recategorized is theirs and stays."""
    from purser.models import BrokerageTrueUp

    reversal = aliased(Transaction)
    standing = session.execute(
        select(Transaction)
        .join(BrokerageTrueUp, BrokerageTrueUp.transaction_id == Transaction.id)
        .where(
            BrokerageTrueUp.account_id == account.id,
            Transaction.status == core.Status.POSTED.value,
            ~exists().where(reversal.reverses_id == Transaction.id),
        )
        .order_by(Transaction.date, Transaction.created_at, Transaction.id)
    ).scalars()
    securities = ledger.securities_account(session)
    currency = account.currency.strip()
    reversed_ids: list[str] = []
    for tx in list(standing):
        try:
            ledger.lock_rows(session, [tx], skip_locked=True)
        except ledger.RowBusy:
            continue
        ledger.reverse_and_replace_with_specs(
            session,
            tx=tx,
            token=None,
            replacement_specs=[
                core.PostingSpec(account_id=account.id, amount=_q(Decimal(0)), currency=currency),
                core.PostingSpec(
                    account_id=securities.id, amount=_q(Decimal(0)), currency=currency
                ),
            ],
            description=TRUE_UP_REVERSED,
            origin=core.Origin.SYSTEM,
            action="account.balance_true_up_reverse",
            audit_extra={"account_id": str(account.id), "reason": HISTORY_ARRIVED},
        )
        reversed_ids.append(str(tx.id))
    return reversed_ids


def land(session: Session, *, account: Account, landing: Landing) -> dict[str, Any]:
    """The account's first rows are imported (in the same transaction, after
    the import's own passes over them): reverse its standing true-ups and
    set its starting balance so that its balance on day B is
    ``landing.reported``. The stored sums are the
    account's ledger balance through B after the rows and the reversals, the
    horizon its earliest row (never after B), so from then on it is a
    starting balance like any other: older rows that arrive later take its
    place (:func:`reseat`). The caller holds the account's lock."""
    from purser import reconciliation

    reversed_ids = _reverse_true_ups(session, account)
    session.flush()
    through = _q(
        Decimal(
            reconciliation.ledger_balance(
                session, account.id, landing.balance_date, reconciliation.BASIS_PENDING_INCLUSIVE
            )
        )
    )
    _, earliest = _history(session, account.id)
    horizon = min(earliest, landing.balance_date) if earliest else landing.balance_date
    row = AccountStartingBalance(
        account_id=account.id,
        transaction_id=None,
        raw_fetch_id=landing.raw_fetch_id,
        balance_date=landing.balance_date,
        reported=landing.reported,
        posted_before=through,
        pending_before=through,
        basis=drift.PENDING_INCLUSIVE,
        horizon=horizon,
        amount=_q(Decimal(0)),
        created_by=None,
    )
    session.add(row)
    session.flush()
    amount = _amount(row, row.basis, Decimal(0))
    on = _entry_date(row, earliest)
    tx = _write(
        session, account, row, amount=amount, on=on, actor_token_id=None, reason=HISTORY_ARRIVED
    )
    return {
        "account_id": str(account.id),
        "trusted": landing.trusted,
        "amount": str(amount),
        "date": (tx.date if tx is not None else on).isoformat(),
        "balance_date": landing.balance_date.isoformat(),
        "true_ups_reversed": len(reversed_ids),
    }


def _on_account(tx: Transaction, account_id: uuid.UUID) -> Decimal:
    return sum((Decimal(p.amount) for p in tx.postings if p.account_id == account_id), Decimal(0))


@dataclass(frozen=True)
class Counted:
    """What an account's starting balance's stored sums hold for one bank
    line now: its share of ``posted_before`` and of ``pending_before``."""

    posted: Decimal
    pending: Decimal


CANNOT_TELL = (
    "Purser cannot tell what this account's starting balance counted for this transaction "
    "({why}), so voiding it could leave the account off the bank's balance. Set the starting "
    "balance again in place, one call that counts the ledger as it is now (POST "
    "/accounts/{account}/starting-balance with reset true, or set_starting_balance with "
    "reset=true), then void the transaction"
)
# A brokerage account's starting balance is set when its history lands and
# cannot be set again in place (decision 194): the way out is removing it.
CANNOT_TELL_BROKERAGE = (
    "Purser cannot tell what this account's starting balance counted for this transaction "
    "({why}), so voiding it could leave the account's past days off. Remove the starting "
    "balance (DELETE /accounts/{account}/starting-balance, or set_starting_balance with "
    "remove=true): the account then reads from its rows, and where its balance adjustment "
    "runs, the next sync puts today back on the broker's figure. Then void the transaction"
)


def _line_rows(session: Session, voided: Transaction) -> list[Transaction]:
    """The bank line ``voided`` carries, newest row first: ``voided``, then
    back through each correction to the row it replaced and from a posted
    row to the pending it superseded (``lineage.ancestry``) — never into a
    reversal, a merge or a match."""
    from purser import lineage

    earlier = lineage.ancestry(session, [voided.id])[voided.id]
    rows = [voided]
    for row_id in earlier:
        row = session.get(Transaction, row_id)
        if row is not None:
            rows.append(row)
    return rows


def _delivered_at(session: Session, row: Transaction) -> datetime:
    """When the bank line ``row`` first sighted reached Purser: the fetch
    that delivered a feed row (a purge and a replay keep it: the replay
    re-lands the row from that same archived fetch), else when the row was
    written."""
    from purser.models import RawFetch

    if row.source_fetch_id is not None:
        fetch = session.get(RawFetch, row.source_fetch_id)
        if fetch is not None:
            return fetch.fetched_at
    return row.created_at


def _edited_since(session: Session, row: Transaction, since: datetime) -> bool:
    """Whether a pending ``row`` had its postings edited in place after
    ``since`` (an amount edit of a pending is not a correction pair, so only
    its audit row tells)."""
    from purser.models import AuditLog

    for entry in session.execute(
        select(AuditLog).where(
            AuditLog.action == "transaction.update",
            AuditLog.entity_id == row.id,
            AuditLog.at > since,
        )
    ).scalars():
        change = entry.before_after or {}
        before = (change.get("before") or {}).get("postings")
        after = (change.get("after") or {}).get("postings")
        if before != after:
            return True
    return False


def counted_for_line(
    session: Session, account_id: uuid.UUID, voided: Transaction
) -> Counted | None:
    """What the account's starting balance's stored sums hold now for the
    bank line ``voided`` carries (decision 174, DESIGN §7.5), or None when
    the account has no starting balance or they hold nothing for it.

    THE rule: the stored sums are the account's live sums at the moment the
    starting balance was set (``created_at``), plus every amount a void took
    out of them or a restore put back since.

    1. The line was in the ledger then when its first sighting reached
       Purser at or before that moment (:func:`_delivered_at`: the fetch
       that delivered a feed row, which survives a purge and a replay; a
       row typed or imported from a file by when it was written). Else the
       sums hold nothing for it.
    2. Its share then is the row of the line that was current at that moment:
       the newest row of the line (:func:`_line_rows`) written at or before
       it. Its amount on the account counts in both sums when it is posted,
       in ``pending_before`` only when it was a pending (pending now, or the
       void pending a posted row superseded); a zero row (a void then)
       counts nothing.
    3. Plus the moves since: each void record of this line on this account
       (by its hash, or its first row for a line with none) created after
       that moment takes out what it gave up, and each restored after it
       puts back what it took back.

    Fails closed (``StartingBalanceError``, with the remedy: set the starting
    balance again in place with one reset call, which counts the ledger as it
    is; remove it on a brokerage account, whose one cannot be reset) when
    rule 2 cannot be answered: the line was in the ledger then but no row of
    it written at or before that moment survives (a purge and a replay
    re-landed it), or the current row then was a pending whose amount was
    edited in place since."""
    from purser.models import TransactionVoid

    row = get(session, account_id)
    if row is None:
        return None
    rows = _line_rows(session, voided)
    first = rows[-1]
    if _delivered_at(session, first) > row.created_at:
        return None
    then = next((r for r in rows if r.created_at <= row.created_at), None)
    path = session.get(Account, account_id)
    where = path.id if path is not None else account_id
    cannot_tell = (
        CANNOT_TELL_BROKERAGE if path is not None and path.type == "brokerage" else CANNOT_TELL
    )
    if then is None:
        raise _refuse(
            "cannot_tell",
            cannot_tell.format(
                why="its rows were imported again after the starting balance was set",
                account=where,
            ),
        )
    amount = _q(_on_account(then, account_id))
    was_pending = then.status == core.Status.PENDING.value or (
        then.status == core.Status.VOID.value and then.superseded_by is not None
    )
    from purser import hand_entries, merges

    if (
        path is not None
        and then.split_account_id is not None
        and then.split_account_id != account_id
    ):
        if merges._written_split(then):
            cover = merges.coverage(session, path)
            if cover.start is None or (then.split_line_date or then.date) >= cover.start:
                amount = _q(Decimal(0))
    elif (
        was_pending
        and then.source_fetch_id is None
        and (then.schedule_id is not None or hand_entries.entered_by_hand(then))
    ):
        amount = _q(Decimal(0))
    if was_pending and _edited_since(session, then, row.created_at):
        raise _refuse(
            "cannot_tell",
            cannot_tell.format(
                why="its pending amount was edited after the starting balance was set",
                account=where,
            ),
        )
    if then.status == core.Status.VOID.value and then.superseded_by is None:
        amount = _q(Decimal(0))  # a pending voided by then counted nothing
    posted = _q(Decimal(0)) if was_pending else amount
    pending = amount
    content_hash = next((r.content_hash for r in rows if r.content_hash is not None), None)
    same_line = (
        TransactionVoid.content_hash == content_hash
        if content_hash is not None
        else TransactionVoid.bank_row_id == first.id
    )
    for record in session.execute(
        select(TransactionVoid).where(TransactionVoid.account_id == account_id, same_line)
    ).scalars():
        if record.created_at > row.created_at:
            posted -= Decimal(record.starting_given_posted or 0)
            pending -= Decimal(record.starting_given_pending or 0)
        if record.restored_at is not None and record.restored_at > row.created_at:
            posted += Decimal(record.starting_taken_posted or 0)
            pending += Decimal(record.starting_taken_pending or 0)
    if posted == 0 and pending == 0:
        return None
    return Counted(posted=_q(posted), pending=_q(pending))


def move_stored_sums(
    session: Session, account_id: uuid.UUID, *, posted: Decimal, pending: Decimal
) -> None:
    """Add to the account's starting balance's stored sums (negative to take
    out); :func:`reseat` then moves the entry. The caller holds the account
    lock and reseats."""
    row = get(session, account_id)
    if row is None:
        return
    row.posted_before = _q(Decimal(row.posted_before) + posted)
    row.pending_before = _q(Decimal(row.pending_before) + pending)
    session.flush()


def set_before(session: Session, account_id: uuid.UUID, at: datetime) -> bool:
    """Whether the account's starting balance was set at or before ``at``."""
    row = get(session, account_id)
    return row is not None and row.created_at <= at


def reseat(session: Session, account_id: uuid.UUID, *, skip_locked: bool = True) -> Outcome | None:
    """Recompute one account's starting balance and replace the entry when it
    differs: older history arrived (rows dated before the horizon), or the
    bank's basis is now known to be the other one. None when the account has
    none, is closed, or is held by another writer (the next pass has it)."""
    if get(session, account_id) is None:
        return None
    account = _lock(session, account_id, skip_locked=skip_locked)
    if account is None or account.closed_at is not None:
        return None
    row = session.execute(
        select(AccountStartingBalance)
        .where(AccountStartingBalance.account_id == account.id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        return None
    from purser import reconciliation

    basis = row.basis
    reason = OLDER_HISTORY
    if row.posted_before != row.pending_before and not reconciliation.last_reconciled(
        session, [account.id]
    ):
        # Only while the account has no reconciliation that stands (decision
        # 215, its one exception): the person's reconcile already absorbed
        # the pending difference, so switching the basis would post it again
        # and put a balanced account off the bank.
        known = _known_basis(session, account)
        if known is not None and known != basis:
            basis, reason = known, BASIS
    older, _ = _history(session, account.id, before=row.horizon)
    _, earliest = _history(session, account.id)
    amount = _amount(row, basis, older)
    on = _entry_date(row, earliest)
    tx = session.get(Transaction, row.transaction_id) if row.transaction_id else None
    current_date = tx.date if tx is not None else None
    if (
        amount == _q(Decimal(row.amount))
        and basis == row.basis
        and (tx is None or current_date == on)
    ):
        return _describe(session, account, row)
    row.basis = basis
    written = _write(
        session, account, row, amount=amount, on=on, actor_token_id=None, reason=reason
    )
    return Outcome(
        account=account,
        status="set",
        amount=amount,
        entry_date=written.date if written is not None else None,
        basis=basis,
        reported=_q(Decimal(row.reported)),
        balance_date=row.balance_date,
        transaction_id=written.id if written is not None else None,
    )


def _known_basis(session: Session, account: Account) -> str | None:
    """The account's basis where something settles it: its pin, else what its
    sync history shows. None when neither does."""
    return drift.pinned_basis(account) or _evident_basis(session, account)


def _evident_basis(session: Session, account: Account) -> str | None:
    """The basis the account's stored sync observations give evidence for
    (decision 64's rule without its tie-breaks): the one whose delta changed
    on fewer consecutive-sync steps. None while the two never moved apart, so
    a tie-break is never mistaken for knowledge of the bank."""
    if account.connection_id is None:
        return None
    key = str(account.id)
    history = [
        deltas
        for block in reversed(drift.recent_blocks(session, account.connection_id))
        if (deltas := drift._stored_deltas(block.get(key))) is not None
    ]
    posted = sum(1 for before, after in pairwise(history) if before[0] != after[0])
    pending = sum(1 for before, after in pairwise(history) if before[1] != after[1])
    if posted == pending:
        return None
    return drift.POSTED_ONLY if posted < pending else drift.PENDING_INCLUSIVE


def reseat_all(session: Session, *, connection_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    """Reseat every account that has a starting balance (or one connection's),
    each in its own savepoint. Returns the accounts whose entry changed, for
    the caller's audit row. Never raises."""
    changed: list[dict[str, Any]] = []
    try:
        query = select(AccountStartingBalance.account_id)
        if connection_id is not None:
            query = query.join(Account, Account.id == AccountStartingBalance.account_id).where(
                Account.connection_id == connection_id
            )
        for account_id in session.execute(
            query.order_by(AccountStartingBalance.account_id)
        ).scalars():
            try:
                with session.begin_nested():
                    outcome = reseat(session, account_id)
            except Exception:
                log.exception("starting balance reseat failed", account_id=str(account_id))
                continue
            if outcome is not None and outcome.status == "set":
                changed.append(outcome.as_dict())
    except Exception:
        log.exception("starting balance reseat pass failed")
    return changed
