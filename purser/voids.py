"""Void a pending or posted row, and restore it (issue #637, DESIGN §4,
decision 174).

A posted row is never deleted or bare-voided (decision 5): voiding one is a
**correction to zero** — the standard reversal plus a replacement whose two
legs are ``0.0000`` (the shape decision 103's trade undo writes). The original
stays posted and keeps its ``content_hash``, so every sync, backfill and
refetch skips that bank line as already held; the pair nets to zero in every
balance; the zero replacement is the chain head, the register's VOID row.
Restoring it is one more correction, back to the original's legs. A pending
row is voided by the status funnel as before (``transition_status``); its
restore resurrects a clone with the hash MOVED onto it (decision 29's unlink
precedent), so the next fetch sees an open pending again.

``transaction_voids`` records each void: the reason (``duplicate`` naming the
live row it duplicates, ``information_only``, ``other`` with a note), who and
when, and the account plus the original's keyed hash, so a guarded purge with
``--include-corrections`` keeps the record and ``replay-archive`` voids the
re-landed row again (:func:`reapply_on_import`).

**THE predicate.** :func:`voided_clause` is the one SQL test of "a row a live
void took out of the books" — its zero head, or the original behind it (a
voided pending is that original). Every pool reads it rather than restating
it, so a zero row never settles a bill, pairs as a transfer, backs a split,
teaches an estimate, gets categorized by a pass or a rule, or reads as an
uncategorized transaction that needs review. A new pool calls it too;
:func:`voided_ids` is its Python form for a pool that filters loaded rows.
Write paths meet the zero head at ``ledger.refuse_corrected``, which refuses
it with the restore remedy (:func:`voided_refusal`).

Top-level imports stay to the models: the ledger imports this module.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, and_, or_, select, union_all
from sqlalchemy.orm import Session

from purser.db import id_in
from purser.models import Account, Posting, Transaction, TransactionVoid

if TYPE_CHECKING:
    from purser.models import ApiToken

REASON_DUPLICATE = "duplicate"
REASON_INFORMATION_ONLY = "information_only"
REASON_OTHER = "other"
REASONS = (REASON_DUPLICATE, REASON_INFORMATION_ONLY, REASON_OTHER)
NOTE_MAX = 500
# A duplicate is the same account and amount within the window the pending
# lifecycle uses to pair a pending with its posted row (decision 174, option 7).
DUPLICATE_WINDOW_DAYS = 7
VOIDED_SUFFIX = " (voided)"
RESTORE_REMEDY = (
    "restore it first (void_transaction with restore=true, or POST /transactions/{id}/restore)"
)


# ---------------------------------------------------------------------------
# The predicate
# ---------------------------------------------------------------------------


_ROW_COLUMNS = (TransactionVoid.head_id, TransactionVoid.original_id, TransactionVoid.bank_row_id)


def voided_clause(tx_id: Any = None) -> ColumnElement[bool]:
    """SQL: the row ``tx_id`` names (default: the enclosing query's
    ``transactions`` row) belongs to a bank line a live void took out of the
    books — the zero head of a posted void, the row it voided, or the bank
    line's first row behind it (the import row a correction chain starts
    from, which pools of import rows read), or a voided pending. THE
    predicate every pool excludes; its complement keeps the row.

    An IN over the live records' three id columns (NULLs filtered out, so
    the complement is a plain NOT IN): Postgres hashes the handful of voided
    ids once, so a pool that scans every row of a long history pays a hash
    probe per row, not a lookup."""
    column = Transaction.id if tx_id is None else tx_id
    live = TransactionVoid.restored_at.is_(None)
    voided = union_all(*(select(c).where(live, c.is_not(None)) for c in _ROW_COLUMNS))
    return column.in_(voided)


def voided_ids(session: Session, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """The ``ids`` that :func:`voided_clause` holds for, in one query: the
    Python form for a caller holding rows (``voids.voided_ids(session,
    [row.id])`` answers "is this bank line voided" for any row of it a
    pool reads)."""
    wanted = list(set(ids))
    if not wanted:
        return set()
    found: set[uuid.UUID] = set()
    for row in session.execute(
        select(*_ROW_COLUMNS).where(
            TransactionVoid.restored_at.is_(None),
            or_(*(id_in(c, wanted) for c in _ROW_COLUMNS)),
        )
    ).all():
        found.update(i for i in row if i is not None and i in wanted)
    return found


def pending_void_of(
    session: Session, tx_id: uuid.UUID, account_id: uuid.UUID
) -> TransactionVoid | None:
    """The live void of the pending ``tx_id`` on ``account_id``, when a
    person or an agent voided that pending: what the importer asks when the
    bank posts a row under the voided pending's identity."""
    return session.execute(
        select(TransactionVoid).where(
            TransactionVoid.original_id == tx_id,
            TransactionVoid.account_id == account_id,
            TransactionVoid.prior_status == "pending",
            TransactionVoid.restored_at.is_(None),
        )
    ).scalar_one_or_none()


def close_posted(
    session: Session, record: TransactionVoid, *, pending: Transaction, posted: Transaction
) -> None:
    """The bank posted a voided pending's charge under its own identity: the
    posted row took the identity over (the importer moved it) and counts. A
    voided pending never holds back its posted form (decision 174): the void
    said that pending line should not count, nothing binding about the
    charge the bank later posts. The pending points at its successor, as a
    posted pending does (``lineage`` walks it), and the void is closed as
    posted, not restored. The person is told once: ``transaction.void_posted``
    and its ``whats_new`` line name the posted row; if it is a duplicate after
    all, they void the posted row as a duplicate of the other posted one."""
    from sqlalchemy import func

    from purser import audit, events

    pending.superseded_by = posted.id
    record.posted_id = posted.id
    record.restored_at = session.execute(select(func.now())).scalar_one()
    record.restored_by = None
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="transaction.void_posted",
        entity_type="transaction",
        entity_id=pending.id,
        after={"void_id": str(record.id), "posted_id": str(posted.id), "reason": record.reason},
    )
    events.emit(
        session,
        type_="transaction.void_posted",
        entity_type="transaction",
        entity_id=posted.id,
        payload={
            "original_id": str(pending.id),
            "void_id": str(record.id),
            "reason": record.reason,
            "date": posted.date.isoformat(),
        },
    )


def live_record(session: Session, tx_id: uuid.UUID) -> TransactionVoid | None:
    """The live void that names ``tx_id`` as its zero head, the row it
    voided, or its bank line's first row."""
    return session.execute(
        select(TransactionVoid)
        .where(
            TransactionVoid.restored_at.is_(None),
            or_(*(c == tx_id for c in _ROW_COLUMNS)),
        )
        .limit(1)
    ).scalar_one_or_none()


def voided_refusal(session: Session, tx: Transaction) -> str | None:
    """Why a write may not touch ``tx``, the zero head of a live void, or
    None: correcting, splitting, merging, matching or linking it would leave
    the void record naming a row that is no longer the live one. The caller
    (``ledger.refuse_corrected``) raises it."""
    record = session.execute(
        select(TransactionVoid.id).where(
            TransactionVoid.head_id == tx.id, TransactionVoid.restored_at.is_(None)
        )
    ).first()
    if record is None:
        return None
    return f"transaction {tx.id} is voided; {RESTORE_REMEDY.format(id=tx.id)}"


# ---------------------------------------------------------------------------
# Reading a void for the register and the tools
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VoidInfo:
    """A live void as the register and ``get_transaction`` show it."""

    void_id: uuid.UUID
    original_id: uuid.UUID | None
    reason: str | None
    duplicate_of: uuid.UUID | None
    note: str | None
    amount: Decimal | None  # the original's real-leg amount: what the void took out
    prior_status: str
    at: Any
    by: uuid.UUID | None


def describe(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, VoidInfo]:
    """``{row: its live void}`` for the ``ids`` that are a zero head or a
    voided original (one query for the records, one for the amounts)."""
    wanted = list(set(ids))
    if not wanted:
        return {}
    records = list(
        session.execute(
            select(TransactionVoid).where(
                TransactionVoid.restored_at.is_(None),
                or_(*(id_in(c, wanted) for c in _ROW_COLUMNS)),
            )
        ).scalars()
    )
    originals = {r.original_id for r in records if r.original_id is not None}
    amounts: dict[uuid.UUID, Decimal] = {}
    if originals:
        for tx_id, account_id, amount in session.execute(
            select(Posting.transaction_id, Posting.account_id, Posting.amount)
            .join(Account, Account.id == Posting.account_id)
            .where(id_in(Posting.transaction_id, originals), Account.is_virtual.is_(False))
        ).all():
            record = next(r for r in records if r.original_id == tx_id)
            if account_id == record.account_id:
                amounts[tx_id] = Decimal(amount)
    out: dict[uuid.UUID, VoidInfo] = {}
    for r in records:
        info = VoidInfo(
            void_id=r.id,
            original_id=r.original_id,
            reason=r.reason,
            duplicate_of=r.duplicate_of,
            note=r.note,
            amount=amounts.get(r.original_id) if r.original_id else None,
            prior_status=r.prior_status,
            at=r.created_at,
            by=r.created_by,
        )
        for key in (r.head_id, r.original_id, r.bank_row_id):
            if key is not None and key in wanted:
                out[key] = info
    return out


# ---------------------------------------------------------------------------
# Void
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VoidOutcome:
    """What a void did, or (``dry_run``) would do."""

    original_id: uuid.UUID
    # The row that now stands for it: the zero head of a posted void, the
    # voided row itself for a pending or an expected; None on a dry run.
    voided_id: uuid.UUID | None
    void_id: uuid.UUID | None  # the record; None for an expected (skipped) row or a dry run
    prior_status: str
    reason: str | None
    duplicate_of: uuid.UUID | None
    reconciliation_affected: bool
    dry_run: bool


def _real_legs(tx: Transaction) -> list[Posting]:
    return [p for p in tx.postings if not p.account.is_virtual]


def _own_leg(tx: Transaction) -> Posting:
    """The real leg a void is recorded against: the row's one real leg, or a
    pending transfer's outgoing one."""
    legs = _real_legs(tx)
    if not legs:
        from purser.ledger import LedgerError

        raise LedgerError(f"transaction {tx.id} posts to no real account")
    return min(legs, key=lambda p: (Decimal(p.amount), str(p.account_id)))


def _check_reason(
    session: Session,
    tx: Transaction,
    *,
    reason: str | None,
    duplicate_of: uuid.UUID | None,
    note: str | None,
    required: bool,
) -> tuple[str | None, str | None]:
    """Validate the reason fields; returns (reason, note) normalized."""
    from purser.ledger import LedgerError

    note = note.strip() if note is not None else None
    if note == "":
        note = None
    if note is not None and len(note) > NOTE_MAX:
        raise LedgerError(f"note is at most {NOTE_MAX} characters")
    if reason is None:
        if required:
            raise LedgerError(
                "voiding a posted row needs a reason: duplicate (with duplicate_of, the row it "
                "duplicates), information_only (a row the bank lists only for information, "
                "already counted in another row), or other (with a note)"
            )
        if duplicate_of is not None:
            raise LedgerError("duplicate_of goes with reason=duplicate")
        return None, note
    if reason not in REASONS:
        raise LedgerError(f"reason must be one of: {', '.join(REASONS)}")
    if reason != REASON_DUPLICATE and duplicate_of is not None:
        raise LedgerError("duplicate_of goes with reason=duplicate")
    if reason == REASON_OTHER and note is None:
        raise LedgerError("reason=other needs a note saying why the row should not count")
    if reason == REASON_DUPLICATE:
        if duplicate_of is None:
            raise LedgerError(
                "reason=duplicate needs duplicate_of: the live row on the same account, for the "
                "same amount, that this one repeats"
            )
        _check_duplicate_of(session, tx, duplicate_of)
    return reason, note


def _check_duplicate_of(session: Session, tx: Transaction, duplicate_of: uuid.UUID) -> None:
    """``duplicate_of`` is a live, unvoided chain head on the same account,
    for the same amount, dated within ``DUPLICATE_WINDOW_DAYS``, not ``tx``
    nor a row of its chain (decision 174)."""
    from purser import lineage
    from purser.ledger import LedgerError

    other = session.get(Transaction, duplicate_of)
    if other is None:
        raise LedgerError(f"duplicate_of: transaction {duplicate_of} not found")
    if other.id == tx.id or other.id in lineage.correction_ancestry(session, [tx.id])[tx.id]:
        raise LedgerError("duplicate_of names the row itself; name the row it repeats")
    # A reversal always has its replacement pointing at it, so "nothing
    # points at it" leaves out reversals and corrected rows alike.
    later = session.execute(
        select(Transaction.id).where(Transaction.reverses_id == other.id)
    ).first()
    if other.status not in ("pending", "posted") or other.superseded_by is not None or later:
        raise LedgerError(
            f"duplicate_of: transaction {other.id} is not a live row (it was voided, "
            "corrected or merged); name the row that stands now"
        )
    if voided_ids(session, [other.id]):
        raise LedgerError(f"duplicate_of: transaction {other.id} is itself voided")
    if tx.status == "posted" and other.status == "pending":
        # The posted row may be that pending charge posting: voiding it would
        # leave the charge counted only by a pending the next sync voids as
        # vanished (its posted successor is the voided row), so the charge
        # would count zero times.
        raise LedgerError(
            f"duplicate_of: transaction {other.id} is pending, and a posted row of the same "
            "amount is usually that charge posting. Leave both: the next sync pairs a pending "
            "with its posted row and voids the pending. If the pending is the one that should "
            "not count, void the pending instead"
        )
    leg = _own_leg(tx)
    same = [
        p for p in other.postings if not p.account.is_virtual and p.account_id == leg.account_id
    ]
    if not same or Decimal(same[0].amount) != Decimal(leg.amount):
        raise LedgerError(
            f"duplicate_of: transaction {other.id} is not on the same account for the same "
            "amount as this row; for any other row use reason=other with a note"
        )
    if abs((other.date - tx.date).days) > DUPLICATE_WINDOW_DAYS:
        raise LedgerError(
            f"duplicate_of: transaction {other.id} is dated {other.date.isoformat()}, more "
            f"than {DUPLICATE_WINDOW_DAYS} days from {tx.date.isoformat()}; for a row that far "
            "apart use reason=other with a note"
        )


def _is_reversal_leg(session: Session, tx: Transaction) -> bool:
    """A correction chain alternates original <- reversal <- replacement <-
    reversal ...: a row an odd number of ``reverses_id`` hops from the
    chain's first row is a reversal."""
    hops, current = 0, tx.reverses_id
    while current is not None and hops < 64:
        hops += 1
        current = session.execute(
            select(Transaction.reverses_id).where(Transaction.id == current)
        ).scalar_one_or_none()
    return hops % 2 == 1


def _posted_refusal(session: Session, tx: Transaction) -> str | None:
    """Why a posted chain head cannot be voided, with what to do instead —
    or None. Each of Purser's own entries already has its own undo."""
    from purser import ledger, transfers
    from purser.feed import trueup
    from purser.holdings import cash as trade_cash
    from purser.models import AccountReconciliation

    if transfers.is_transfer(tx):
        return (
            "a transfer is not voided: "
            + transfers.posted_edit_refusal(session, tx)
            + " (unlink_transfer, or POST /transactions/{id}/unlink-transfer); then void the "
            "bank row that should not count"
        )
    if tx.split_account_id is not None:
        return (
            "this row is a split: remove the split first (unsplit_transaction, or DELETE "
            "/transactions/{id}/split), then void the row"
        )
    if ledger.held_by_trade(session, tx):
        return (
            "this row is the cash of a recorded securities trade: reverse the trade "
            "(reverse_position_event, or POST /position-events/<its event id>/reverse), "
            "which gives the row its category back, then void it"
        )
    if trueup.true_up_ids(session, [tx.id]):
        return (
            "this row is Purser's balance true-up of a brokerage account, not a bank row; "
            "Purser keeps it in step with the broker's balance at every sync, so a void would "
            "only be put back. Turn the account's balance true-up off to stop them"
        )
    if ledger.is_securities_trade(tx.postings):
        return (
            "this row is marked as a securities trade: change it back to a category first "
            "(update_transaction with category, or PATCH /transactions/{id}), then void it"
        )
    if ledger.is_opening_cash(tx.postings):
        return ledger.OPENING_CASH_REFUSAL
    if ledger.is_starting_balance(tx.postings):
        return (
            "this row is the account's starting balance, which Purser derives from the bank's "
            "balance; remove it (set_starting_balance with remove, or DELETE "
            "/accounts/<account id>/starting-balance) or reconcile the account to a statement"
        )
    if ledger.is_value_change(tx.postings):
        return (
            "this row is a change in an asset's value; reverse it (reverse_value_change, or "
            "POST /value-changes/{id}/reverse)"
        )
    if ledger.has_system_leg(tx.postings):
        return "this row is one of Purser's own entries, not a bank row; it is not voided"
    from purser import lineage

    chain = [tx.id, *lineage.correction_ancestry(session, [tx.id])[tx.id]]
    adjustment = session.execute(
        select(AccountReconciliation.id).where(AccountReconciliation.adjustment_tx_id.in_(chain))
    ).first()
    if adjustment is not None:
        return (
            "this row is the difference a reconcile posted, not a bank row: fix the rows it "
            "stood for (void the duplicate itself), then reconcile again to the same "
            "statement, and the new adjustment takes it back; or accept it, or recategorize it"
        )
    real = _real_legs(tx)
    if len(tx.postings) != 2 or len(real) != 1:
        return "only a row with one real leg and one category leg can be voided"
    match = trade_cash.live_match_on_chain(session, tx)
    if match is not None:
        return (
            f"this row settles expected {match.expected_id} (the matcher paired its bank line "
            f"with a bill or a deposit): {trade_cash.match_remedy(match)} first, then void it"
        )
    return None


def _bank_row(session: Session, tx: Transaction) -> Transaction:
    """The bank line's first row behind ``tx``: where its correction chain
    starts (the import row pools of bank rows read, which keeps the line's
    hash); ``tx`` itself when it was never corrected."""
    from purser import lineage

    root = lineage.correction_roots(session, [tx.id])[tx.id]
    if root == tx.id:
        return tx
    row = session.get(Transaction, root)
    assert row is not None
    return row


def _bank_hash(session: Session, tx: Transaction) -> str | None:
    """The keyed hash of the bank line ``tx`` carries: its own, else the one
    an earlier row of its lineage holds (a correction's replacement has none;
    the bank's original keeps it). What a replay re-lands the line under."""
    if tx.content_hash is not None:
        return tx.content_hash
    from purser import lineage

    earlier = lineage.ancestry(session, [tx.id])[tx.id]
    if not earlier:
        return None
    return session.execute(
        select(Transaction.content_hash)
        .where(Transaction.id.in_(earlier), Transaction.content_hash.is_not(None))
        .limit(1)
    ).scalar_one_or_none()


def _reconciliation_affected(session: Session, tx: Transaction) -> bool:
    """Whether the row is dated on or before an account's reconciled-through
    day: the void makes that claim read stale, as any backdated correction
    does (decision 61), and the answer says so."""
    from purser.feed import opening_cash

    for leg in _real_legs(tx):
        through = leg.account.reconciled_through
        if through is None:
            continue
        absorbed = opening_cash.absorbs(session, leg.account_id, tx.date)
        if absorbed is not None:
            # A brokerage account's opening cash (#688 slice 2) takes the
            # row's amount back, dated at its own entry: the balance moves
            # only on the days from that entry up to the day before the row.
            if absorbed <= through < tx.date:
                return True
            continue
        if tx.date <= through:
            return True
    return False


def _reseat(session: Session, account_ids: Collection[uuid.UUID]) -> None:
    """Keep each account's starting balance (decision 123) in step now, not
    at the next sync: a void dated before its horizon changes the older-history
    sum it gives way by. A no-op for an account with none."""
    from purser import starting_balance

    for account_id in sorted(set(account_ids)):
        starting_balance.reseat(session, account_id, skip_locked=False)


def _emit_voided(session: Session, record: TransactionVoid, tx: Transaction) -> None:
    from purser import events

    events.emit(
        session,
        type_="transaction.voided",
        entity_type="transaction",
        entity_id=record.original_id,
        payload={
            "voided_id": str(record.head_id) if record.head_id else None,
            "void_id": str(record.id),
            "reason": record.reason,
            "duplicate_of": str(record.duplicate_of) if record.duplicate_of else None,
            "prior_status": record.prior_status,
            "date": tx.date.isoformat(),
        },
    )


def _refuse_voided(session: Session, tx: Transaction) -> None:
    """Refuse a void of a row that is void already, naming why."""
    from purser.core import ledger as core
    from purser.ledger import LedgerError

    if tx.status == core.Status.VOID.value:
        if live_record(session, tx.id) is not None:
            raise LedgerError(f"transaction {tx.id} is already voided; restore it to undo that")
        raise LedgerError(f"transaction {tx.id} is void lineage (merged, superseded or reversed)")
    record = live_record(session, tx.id)
    if record is not None:
        raise LedgerError(
            f"transaction {tx.id} is already voided (void {record.id}); restore it to undo that"
        )


def void(
    session: Session,
    *,
    tx_id: uuid.UUID,
    token: ApiToken,
    reason: str | None = None,
    duplicate_of: uuid.UUID | None = None,
    note: str | None = None,
    dry_run: bool = False,
) -> VoidOutcome:
    """Void a row (write scope, checked by the caller's route or tool).

    - ``expected``: today's skip (the slot stays filled); takes no reason.
    - ``pending``: the status funnel voids it; the reason is optional.
    - ``posted``: a correction to zero (the reason is required), refused on a
      row that is not a bank row of its own, with the remedy in the message.
    """
    from purser import ledger, lineage, locks
    from purser.core import ledger as core
    from purser.ledger import LedgerError

    tx = ledger.get_transaction(session, tx_id)
    if tx.status == core.Status.EXPECTED.value:
        if reason is not None or duplicate_of is not None or note is not None:
            raise LedgerError(
                "an expected row is skipped, not voided with a reason: leave reason, "
                "duplicate_of and note out"
            )
        if not dry_run:
            tx = ledger.transition_status(
                session, tx_id=tx.id, new_status=core.Status.VOID, token=token
            )
        return VoidOutcome(
            original_id=tx.id,
            voided_id=None if dry_run else tx.id,
            void_id=None,
            prior_status=core.Status.EXPECTED.value,
            reason=None,
            duplicate_of=None,
            reconciliation_affected=False,
            dry_run=dry_run,
        )
    _refuse_voided(session, tx)
    # Account before watermark (decision 88): the accounts first, then every
    # row of the bank line, its first row first (``matching.lock_bank_line``,
    # the lock every match decision takes): a match naming any row of the
    # line waits for this void and then sees it, or this void waits for the
    # match and sees it.
    from purser import matching

    accounts = {p.account_id for p in _real_legs(tx)}
    locks.lock_accounts(session, accounts)
    matching.lock_bank_line(session, tx.id)
    ledger.lock_rows(session, [tx])  # held already: read afresh
    tx = ledger.get_transaction(session, tx.id)
    # Checked again on the locked row: a void that committed while this one
    # waited is refused in words, not as a stale status.
    _refuse_voided(session, tx)
    from purser.ledger.accounts import _assert_accounts_open

    _assert_accounts_open(session, accounts)
    posted = tx.status == core.Status.POSTED.value
    if posted:
        corrected = session.execute(
            select(Transaction.id).where(Transaction.reverses_id == tx.id)
        ).first()
        if corrected is not None:
            # A reversal always has its replacement pointing at it, so this
            # catches a reversal leg as well as a corrected original.
            if _is_reversal_leg(session, tx):
                raise LedgerError(f"transaction {tx.id} is a reversal leg, not a row to void")
            current = lineage.current_rows(session, [tx.id])[tx.id]
            raise LedgerError(
                f"transaction {tx.id} was corrected; void the row that stands for it now, {current}"
            )
        refusal = _posted_refusal(session, tx)
        if refusal is not None:
            raise LedgerError(refusal.replace("{id}", str(tx.id)))
    reason, note = _check_reason(
        session, tx, reason=reason, duplicate_of=duplicate_of, note=note, required=posted
    )
    # The row a live void names as its duplicate_of (by id, or by its bank
    # hash, which a purge and replay keep) is not voided too: neither would
    # count.
    line_hash = _bank_hash(session, tx)
    named_by: ColumnElement[bool] = TransactionVoid.duplicate_of.in_(
        [tx.id, *lineage.correction_ancestry(session, [tx.id])[tx.id]]
    )
    if line_hash is not None:
        named_by = or_(
            named_by,
            and_(
                TransactionVoid.duplicate_of_hash == line_hash,
                TransactionVoid.account_id == _own_leg(tx).account_id,
            ),
        )
    named = session.execute(
        select(TransactionVoid.id, TransactionVoid.original_id).where(
            TransactionVoid.restored_at.is_(None), named_by
        )
    ).first()
    if named is not None:
        voided_copy = named.original_id or "a row a purge removed"
        raise LedgerError(
            f"transaction {voided_copy} was voided as a duplicate of this row (void "
            f"{named.id}); voiding this one too would leave neither counted. Restore "
            "that void first if this is the row that should not count"
        )
    affected = _reconciliation_affected(session, tx)
    prior = tx.status
    leg = _own_leg(tx)
    counted = None
    if posted:
        # What the starting balance counted for this line (decision 123),
        # decided before anything is written: where Purser cannot tell, the
        # void is refused with the remedy rather than adjusted by a guess.
        from purser import starting_balance

        counted = starting_balance.counted_for_line(session, leg.account_id, tx)
    if dry_run:
        if not posted:
            from purser import splits

            splits.refuse_void_with_backing(session, tx)
        return VoidOutcome(
            original_id=tx.id,
            voided_id=None,
            void_id=None,
            prior_status=prior,
            reason=reason,
            duplicate_of=duplicate_of,
            reconciliation_affected=affected,
            dry_run=True,
        )
    bank_row = _bank_row(session, tx)
    duplicate_row = session.get(Transaction, duplicate_of) if duplicate_of else None
    record = TransactionVoid(
        original_id=tx.id,
        bank_row_id=bank_row.id,
        account_id=leg.account_id,
        content_hash=line_hash,
        prior_status=prior,
        reason=reason,
        duplicate_of=duplicate_of,
        duplicate_of_hash=_bank_hash(session, duplicate_row) if duplicate_row else None,
        note=note,
        created_by=token.id,
    )
    voided: Transaction
    if posted:
        voided = _correct_to_zero(session, tx, token=token, record_reason=reason)
        record.head_id = voided.id
    else:
        voided = ledger.transition_status(
            session, tx_id=tx.id, new_status=core.Status.VOID, token=token
        )
    session.add(record)
    session.flush()
    from purser import audit

    audit.record(
        session,
        actor_token_id=token.id,
        action="transaction.void_recorded",
        entity_type="transaction",
        entity_id=tx.id,
        after={
            "void_id": str(record.id),
            "voided_id": str(voided.id),
            "prior_status": prior,
            "reason": reason,
            "duplicate_of": str(duplicate_of) if duplicate_of else None,
            "note": note,
            "reconciliation_affected": affected,
        },
    )
    if counted is not None:
        from purser import starting_balance

        starting_balance.move_stored_sums(
            session, leg.account_id, posted=-counted.posted, pending=-counted.pending
        )
        record.starting_given_posted = counted.posted
        record.starting_given_pending = counted.pending
        session.flush()
    _emit_voided(session, record, tx)
    _reseat(session, accounts)
    return VoidOutcome(
        original_id=tx.id,
        voided_id=voided.id,
        void_id=record.id,
        prior_status=prior,
        reason=reason,
        duplicate_of=duplicate_of,
        reconciliation_affected=affected,
        dry_run=False,
    )


def _correct_to_zero(
    session: Session, tx: Transaction, *, token: ApiToken | None, record_reason: str | None
) -> Transaction:
    """The correction to zero: the reversal of ``tx`` and a replacement with
    the row's own account and its category at ``0.0000`` in its currency —
    ``holdings.cash.undo``'s shape (decision 103). ``token=None`` is the
    replay's system actor."""
    from purser import ledger
    from purser.core import ledger as core

    real = next(p for p in tx.postings if not p.account.is_virtual)
    category = next(p for p in tx.postings if p.account.is_virtual)
    nothing = Decimal(0).quantize(core.QUANT)
    currency = real.currency.strip()
    return ledger.reverse_and_replace_with_specs(
        session,
        tx=tx,
        token=token,
        replacement_specs=[
            core.PostingSpec(account_id=real.account_id, amount=nothing, currency=currency),
            core.PostingSpec(account_id=category.account_id, amount=nothing, currency=currency),
        ],
        description=f"{tx.description or 'Transaction'}{VOIDED_SUFFIX}",
        origin=None if token is not None else core.Origin.SYSTEM,
        action="transaction.void",
        audit_extra={"reason": record_reason or "replay"},
    )


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RestoreOutcome:
    """What a restore did, or (``dry_run``) would do."""

    original_id: uuid.UUID | None
    restored_id: uuid.UUID | None  # the row that counts again; None on a dry run
    void_id: uuid.UUID
    prior_status: str
    dry_run: bool


def _take_back(session: Session, record: TransactionVoid, restored: Transaction) -> None:
    """A posted void is restored: the starting balance's stored sums take
    back exactly what the void gave up when the starting balance was set
    before the void; set while the line was voided, they never counted it, so
    they take the restored row (decision 123, DESIGN §7.5). Recorded on the
    void, which ``starting_balance.counted_for_line`` reads."""
    from purser import starting_balance

    sb = starting_balance.get(session, record.account_id)
    if sb is None:
        return
    if sb.created_at < record.created_at:
        posted, pending = record.starting_given_posted, record.starting_given_pending
    else:
        amount = sum(
            (Decimal(p.amount) for p in restored.postings if p.account_id == record.account_id),
            Decimal(0),
        )
        posted = pending = amount if restored.date >= sb.horizon else None
    if posted is None and pending is None:
        return
    record.starting_taken_posted = posted
    record.starting_taken_pending = pending
    starting_balance.move_stored_sums(
        session,
        record.account_id,
        posted=Decimal(posted or 0),
        pending=Decimal(pending or 0),
    )


def _posted_twin(
    session: Session, original: Transaction, record: TransactionVoid
) -> Transaction | None:
    """A posted row the bank delivered for this voided pending's charge since
    it was voided, under another identity, that no other pending claims —
    the pending lifecycle's own pick (``find_posted_replacement``), limited
    to rows written after the void: a row of the same amount that posted
    before is another charge. Never while the bank still lists the pending
    (the latest fetch has it): then the pending is still open at the bank.
    A manual pending has no twin (the lifecycle never pairs it)."""
    from purser.core import ledger as core
    from purser.feed import importer
    from purser.feed.reconcile import find_posted_replacement
    from purser.feed.service import latest_sync_fetch

    if original.origin != core.Origin.IMPORT.value:
        return None
    account = session.get(Account, record.account_id)
    if account is not None and account.connection_id is not None and record.content_hash:
        from purser.feed import envelope

        fetch = latest_sync_fetch(session, account.connection_id)
        if fetch is not None and account.external_id is not None:
            # Only the seam decrypts a fetch (#688).
            payload = envelope.load(fetch)
            if record.content_hash in importer._current_pending_hashes(
                payload, account.external_id
            ):
                return None
    return find_posted_replacement(
        session, original, record.account_id, created_after=record.created_at
    )


def _restored_origin(original: Transaction) -> Any:
    """The restored row takes the original's origin, so every pool treats it
    as it treated the original; an import's becomes ``system`` (Purser
    re-deriving the bank's row: ``import`` means a fetch wrote it)."""
    from purser.core import ledger as core

    if original.origin == core.Origin.IMPORT.value:
        return core.Origin.SYSTEM
    return core.Origin(original.origin)


def restore(
    session: Session, *, tx_id: uuid.UUID, token: ApiToken, dry_run: bool = False
) -> RestoreOutcome:
    """Undo a void (write scope, checked by the caller). ``tx_id`` is the
    zero head, the voided original or the voided pending, or any earlier row
    of the same bank line. A posted void is
    corrected back to the original's legs (a second correction); a voided
    pending comes back as a clone holding the hash (decision 29)."""
    from purser import audit, events, ledger, locks
    from purser.core import ledger as core
    from purser.ledger import LedgerError

    record = live_record(session, tx_id)
    if record is None:
        # Any earlier row of the bank line names its live void too: the
        # void corrected the row that stood then, which may be a later
        # correction of the row passed (a recategorization, an earlier
        # restore).
        from purser import lineage

        current = lineage.current_rows(session, [tx_id])[tx_id]
        if current != tx_id:
            record = live_record(session, current)
    if record is None:
        posted = session.execute(
            select(TransactionVoid.posted_id).where(
                or_(*(c == tx_id for c in _ROW_COLUMNS)), TransactionVoid.posted_id.is_not(None)
            )
        ).first()
        if posted is not None:
            raise LedgerError(
                f"the bank posted this charge as transaction {posted.posted_id}, which counts "
                "now; if it should not, void that row (as a duplicate of the other posted row, "
                "if it is one)"
            )
        restored = session.execute(
            select(TransactionVoid.id).where(
                or_(*(c == tx_id for c in _ROW_COLUMNS)),
                TransactionVoid.restored_at.is_not(None),
            )
        ).first()
        if restored is not None:
            raise LedgerError(f"transaction {tx_id} was already restored")
        raise LedgerError(f"transaction {tx_id} is not voided; there is nothing to restore")
    if record.original_id is None:  # pragma: no cover - a purge NULLs head and original together
        raise LedgerError("this void's rows were purged; replay the archive to bring them back")
    original = ledger.get_transaction(session, record.original_id)
    accounts = {p.account_id for p in _real_legs(original)}
    locks.lock_accounts(session, accounts)
    # The record and the original are read again under the locks (accounts,
    # then the record, then the bank line, ``matching.lock_bank_line``): a
    # restore that committed while this one waited is refused in words
    # instead of bringing the row back a second time.
    record = session.execute(
        select(TransactionVoid)
        .where(TransactionVoid.id == record.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if record.posted_id is not None:
        raise LedgerError(
            f"the bank posted this charge as transaction {record.posted_id}, which counts "
            "now; if it should not, void that row (as a duplicate of the other posted row, "
            "if it is one)"
        )
    if record.restored_at is not None:
        raise LedgerError(f"transaction {tx_id} was already restored")
    if record.original_id != original.id:  # pragma: no cover - a purge NULLed it meanwhile
        raise LedgerError("this void's rows were purged; replay the archive to bring them back")
    from purser import matching

    matching.lock_bank_line(session, original.id)
    ledger.lock_rows(session, [original])  # held already: read afresh
    original = ledger.get_transaction(session, original.id)
    from purser.ledger.accounts import _assert_accounts_open

    _assert_accounts_open(session, accounts)
    if record.prior_status == core.Status.POSTED.value:
        assert record.head_id is not None
        head = ledger.get_transaction(session, record.head_id)
        if dry_run:
            return RestoreOutcome(record.original_id, None, record.id, record.prior_status, True)
        restored_row = ledger.reverse_and_replace_with_specs(
            session,
            tx=head,
            token=token,
            replacement_specs=ledger._specs_of(original),
            payee_name=original.payee.name if original.payee else None,
            description=original.description if original.description is not None else "",
            origin=_restored_origin(original),
            action="transaction.restore",
            audit_extra={"void_id": str(record.id), "original_id": str(original.id)},
            restoring=True,
        )
    else:
        from purser import transfers

        if original.status != core.Status.VOID.value or original.superseded_by is not None:
            raise LedgerError(
                f"transaction {original.id} is {original.status} and carried on elsewhere; "
                "there is nothing to restore"
            )
        twin = _posted_twin(session, original, record)
        if twin is not None:
            raise LedgerError(
                f"the bank already posted this charge: transaction {twin.id} on "
                f"{twin.date.isoformat()} holds it, so the pending is not restored (it would "
                "count the charge twice, and the next sync would pair them and void it "
                "again). If that posted row is a different charge, enter this one by hand"
            )
        if dry_run:
            return RestoreOutcome(record.original_id, None, record.id, record.prior_status, True)
        restored_row, _hash = transfers.resurrect_original(
            session, original, status=core.Status.PENDING, token=token
        )
        audit.record(
            session,
            actor_token_id=token.id,
            action="transaction.restore",
            entity_type="transaction",
            entity_id=original.id,
            after={
                "void_id": str(record.id),
                "replacement_id": str(restored_row.id),
                "content_hash_moved": _hash is not None,
            },
        )
    from sqlalchemy import func

    # The database's clock, like every created_at the starting balance's
    # rule compares it with.
    record.restored_at = session.execute(select(func.now())).scalar_one()
    record.restored_by = token.id
    session.flush()
    events.emit(
        session,
        type_="transaction.restored",
        entity_type="transaction",
        entity_id=restored_row.id,
        payload={
            "original_id": str(original.id),
            "void_id": str(record.id),
            "prior_status": record.prior_status,
            "date": restored_row.date.isoformat(),
        },
    )
    if record.prior_status == core.Status.POSTED.value:
        _take_back(session, record, restored_row)
    _reseat(session, accounts)
    return RestoreOutcome(
        record.original_id, restored_row.id, record.id, record.prior_status, False
    )


# ---------------------------------------------------------------------------
# Archive repair (decision 45 + 159)
# ---------------------------------------------------------------------------


def orphan_records(session: Session, doomed: Collection[uuid.UUID]) -> int:
    """Before the guarded delete removes ``doomed`` rows: NULL every record's
    pointer at them. A live record that keeps its hash survives orphaned — a
    replay of the archive re-applies it; one that cannot come back (restored
    already, or a manual row's with no hash) goes. Returns the live records
    kept for a replay."""
    from sqlalchemy import delete, update

    ids = list(doomed)
    if not ids:
        return 0
    # One array parameter per list, never an IN list: a long history is more
    # rows than a statement may bind (issue #924).
    touched = or_(*(id_in(c, ids) for c in _ROW_COLUMNS), id_in(TransactionVoid.posted_id, ids))
    session.execute(
        delete(TransactionVoid).where(
            touched,
            or_(TransactionVoid.restored_at.is_not(None), TransactionVoid.content_hash.is_(None)),
        )
    )
    kept = session.execute(
        select(TransactionVoid.id).where(touched, TransactionVoid.restored_at.is_(None))
    ).all()
    session.execute(
        update(TransactionVoid)
        .where(touched)
        .values(original_id=None, head_id=None, bank_row_id=None, duplicate_of=None, posted_id=None)
    )
    session.execute(
        update(TransactionVoid)
        .where(id_in(TransactionVoid.duplicate_of, ids))
        .values(duplicate_of=None)
    )
    return len(kept)


def kept_count(session: Session, doomed: Collection[uuid.UUID]) -> int:
    """How many live voids name ``doomed`` rows and keep their hash: what a
    purge keeps for the replay (the dry run's ``voids_kept``)."""
    ids = list(doomed)
    if not ids:
        return 0
    return len(
        session.execute(
            select(TransactionVoid.id).where(
                or_(*(id_in(c, ids) for c in _ROW_COLUMNS)),
                TransactionVoid.restored_at.is_(None),
                TransactionVoid.content_hash.is_not(None),
            )
        ).all()
    )


def reapply_on_import(session: Session, tx: Transaction, account: Account) -> bool:
    """The replay re-landed ``tx``: when an orphaned live void holds its hash
    on ``account``, void it again in the same transaction (system actor,
    audit reason ``replay``) and re-link the record. A posted record voids a
    posted row by the correction to zero, a pending record a pending row by
    the status funnel; any other pairing leaves the record orphaned (the
    row's status moved on since). Returns whether it re-applied one."""
    from purser import audit, ledger
    from purser.core import ledger as core

    if tx.content_hash is None:
        return False
    record = session.execute(
        select(TransactionVoid)
        .where(
            TransactionVoid.account_id == account.id,
            TransactionVoid.content_hash == tx.content_hash,
            TransactionVoid.original_id.is_(None),
            TransactionVoid.restored_at.is_(None),
        )
        .order_by(TransactionVoid.created_at, TransactionVoid.id)
        .limit(1)
    ).scalar_one_or_none()
    if record is None or record.prior_status != tx.status:
        return False
    if tx.status == core.Status.POSTED.value:
        head = _correct_to_zero(session, tx, token=None, record_reason=None)
        record.head_id = head.id
    else:
        ledger.transition_status(session, tx_id=tx.id, new_status=core.Status.VOID, token=None)
    record.original_id = tx.id
    record.bank_row_id = tx.id
    # The starting balance's stored sums are untouched by the purge and the
    # replay, so what the void took out stays taken out: the record keeps
    # ``starting_balance_adjustment`` for its restore, and nothing is applied.
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="transaction.void_reapplied",
        entity_type="transaction",
        entity_id=tx.id,
        after={"void_id": str(record.id), "reason": "replay", "voided_id": str(record.head_id)},
    )
    return True


def delete_for_account(session: Session, account_id: uuid.UUID) -> int:
    """``delete-account`` (decision 34) frees the account's hashes for a
    re-import elsewhere, so its void records go with it."""
    from sqlalchemy import delete

    result = session.execute(
        delete(TransactionVoid).where(TransactionVoid.account_id == account_id)
    )
    return int(getattr(result, "rowcount", 0) or 0)
