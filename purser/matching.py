"""Matching service: expected vs imported reality (DESIGN §5).

On match the expected is voided with a superseded_by link, the posted row is
truth (posted amount wins), and the matches row records score + variance.
Transfer merges NEVER happen without an explicit confirm.
"""

import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import Session, aliased, selectinload

from purser import (
    appsettings,
    audit,
    balances,
    clock,
    cycles,
    due_entries,
    events,
    hand_entries,
    locks,
    occurrences,
    schedule_timing,
    voids,
)
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser import suggestions as suggestions_service
from purser.admin import security
from purser.core import criteria as core_criteria
from purser.core import ledger as core
from purser.core import matching as core_matching
from purser.db import id_in, text_in
from purser.ledger import LedgerError, NotFoundError
from purser.logging import get_logger
from purser.models import (
    Account,
    ApiToken,
    AuditLog,
    Event,
    InstanceStatement,
    Match,
    Payee,
    Posting,
    PostingTag,
    Schedule,
    Suggestion,
    Transaction,
)

if TYPE_CHECKING:
    from purser.link_rules import LinkOutcome
    from purser.schedule_lines import Placement

MATCHABLE_STATUSES = ["pending", "posted"]
# The farthest back the candidate list's lookback_days reaches (#386 review):
# a century — far enough for any ledger, and well inside date arithmetic.
CANDIDATE_LOOKBACK_MAX_DAYS = 36500
# A match that holds its rows: at most one per expected and per posted row
# (matches_expected_live_uniq / matches_posted_live_uniq).
LIVE_MATCH_STATES = ["proposed", "confirmed"]


class BankLineHeld(LedgerError):
    """A match refused because its bank line already settles another
    expected (a confirmed match on a row of its correction chain, #824 round
    3). A person's match gets it as a 422; every automatic path skips the
    pair, as it skips a ``RowBusy`` row, so one refused pair never stops a
    matching pass."""


class MatchDecided(LedgerError):
    """A request about a match that another request decided since this one
    read it: a proposal confirmed or rejected meanwhile, a confirmed match
    undone meanwhile (#824 round 5). Read under the match row's lock, so the
    second of two decisions is refused (422) instead of overwriting the
    first."""


log = get_logger(__name__)

# What an automatic pass skips rather than fails on.
# A ``RowChanged`` there is a bank line a void took out after the pass read
# its candidates (decision 174, ``_refuse_voided_line``).
_SKIPPED = (ledger_service.RowBusy, BankLineHeld, ledger_service.RowChanged)

# LOCK ORDER (#824 rounds 4 and 5; DESIGN §5 says the same). Every function
# that confirms, proposes, rejects, withdraws, unmatches, carries or voids
# takes its locks in this order and reads what it decides on only after the
# lock that protects it:
#
#   0. account locks where confirmation or Undo changes which dated
#      entries count, shared with feed sync and sorted by account id;
#   1. the expected row (``ledger.lock_transaction``);
#   2. the bank line: every row of the bank row's correction chain, its root
#      first, then the others by id (``lock_bank_line``) — for a pending and
#      its posted successor, the pending's line first;
#   3. match rows, by id, ``FOR UPDATE`` and read afresh (``_lock_matches``);
#   4. the balance watermark, last: the first write that moves a balance
#      takes it (``balances.mark_dirty``), a hand entry's category on the
#      bank row among them.
#
# A path may leave a level out, never take an earlier level after a later one
# while waiting. A writer that may already hold a later level takes an earlier
# one only without waiting (``skip_locked``, ``RowBusy``: the row is skipped
# for the next pass): the matching pass, the import's settle path, the
# categorize pass and the auto-link pass, which hold the watermark after
# their first write. The one exception is the feed voiding a pending
# (``reconcile.void_pending``, from the reconcile step and from the import's
# identity move): it must void the row, so while it may hold the watermark it
# waits for the pending's line and row and then for the match rows on it
# (``settle_voided_pending``; a carry to the successor, and a ``returned``
# proposal made on it, decision 220, still never wait).
# A person's decision on that line whose category write needs the watermark,
# or any writer holding one of those match rows that needs the watermark
# next, can deadlock with it. Postgres then aborts one of the two: nothing is
# half-written; a person's request answers 409 "try again" (``api.app``), an
# import rolls back and runs again at the next sync. A person's void
# (``transition_status``) is no exception: it marks the watermark only after
# its settlement (#824 round 6).
#
# A Plaid account's history landing (decision 194,
# ``starting_balance.land``) runs inside an import that may already hold the
# balance watermark, and reverses the account's standing true-ups: it takes
# each row only without waiting (``lock_rows(skip_locked=True)``), and a busy
# one stays standing and counts as a row. A person recategorizing a true-up
# (row, then watermark) therefore never waits on it.
#
# A void or a restore (``voids.void``, ``voids.restore``, decision 174) locks
# the account rows of the row's real legs before all of this (decision 88:
# accounts before the watermark), and then
# keeps the order: level 2, the whole bank line (``lock_bank_line``, #918),
# then the correction it writes (the watermark last). It locks no expected
# and no match row, because a live match anywhere on the bank line's chain
# refuses the void. Whichever of a void and a match decision takes the
# chain's root first holds the line; the other waits for it and then reads
# what it committed (the match, or the void that refuses the match in
# ``_refuse_voided_line``), whichever row of the line each names. A restore
# also locks its void record (after the accounts, before the line), which no
# match decision touches. A pending's void goes through ``transition_status``
# as above.


def _estimate_probe(session: Session, expected: Transaction) -> tuple[Schedule, Decimal] | None:
    """Snapshot an estimated schedule's instance amount BEFORE a match-state
    change so the post-flush shift can emit recurring.price_changed (#74)."""
    if expected.schedule_id is None:
        return None
    schedule = session.get(Schedule, expected.schedule_id)
    if schedule is None or schedule.amount_type != "estimated":
        return None
    if schedule.payment_amount is not None:
        # A card payment sized from its statement cycle (#674) moves to the
        # next statement after every payment: that is not a price change.
        return None
    if cycles.sized_per_payment(schedule):
        return None  # each payment has its own figure, so the next one differs anyway
    from purser import schedules as schedules_service

    return schedule, schedules_service.instance_amount(session, schedule)


def _emit_price_change(
    session: Session, probe: tuple[Schedule, Decimal] | None, *, match: Match
) -> None:
    """Confirmed-match variance shifting a schedule's estimate IS a price
    change — the structural advantage issue #74 leans on. Feeds #77."""
    if probe is None:
        return
    schedule, old_estimate = probe
    from purser import schedules as schedules_service

    new_estimate = schedules_service.instance_amount(session, schedule)
    if new_estimate == old_estimate:
        return
    payee = None
    if schedule.payee_id is not None:
        payee_row = session.get(Payee, schedule.payee_id)
        payee = payee_row.name if payee_row else None
    events.emit(
        session,
        type_="recurring.price_changed",
        entity_type="schedule",
        entity_id=schedule.id,
        payload={
            "schedule_id": str(schedule.id),
            "payee": payee or schedule.name,
            "old_estimate": str(old_estimate),
            "new_estimate": str(new_estimate),
            "delta": str(abs(new_estimate) - abs(old_estimate)),
            "match_id": str(match.id),
        },
    )


def _real_leg(tx: Transaction) -> Posting | None:
    if tx.split_account_id is not None:
        return _perspective_leg(tx, tx.split_account_id)
    real = [p for p in tx.postings if not p.account.is_virtual]
    return real[0] if len(real) == 1 else None


def _real_legs(tx: Transaction) -> list[Posting]:
    return [p for p in tx.postings if not p.account.is_virtual]


def _perspective_leg(tx: Transaction, account_id: uuid.UUID | None) -> Posting | None:
    """The leg matching sees a row through (#232): the one on ``account_id``
    when given; otherwise a one-sided row's only real leg, and for a two-leg
    row with no perspective its outgoing (negative) leg — the payer's view."""
    real = _real_legs(tx)
    if tx.split_account_id is not None:
        # A split is seen only through its own leg, the bank line (decision
        # 118): its [Account] lines are legs of the split, never a second
        # perspective that could settle a bill on another account.
        own = next((p for p in real if p.account_id == tx.split_account_id), None)
        return own if account_id is None or account_id == tx.split_account_id else None
    if account_id is not None:
        return next((p for p in real if p.account_id == account_id), None)
    if len(real) == 1:
        return real[0]
    if len(real) == 2:
        return min(real, key=lambda p: Decimal(p.amount))
    return None


def _match_input(
    tx: Transaction, perspective_account_id: uuid.UUID | None = None
) -> core_matching.MatchInput | None:
    leg = _perspective_leg(tx, perspective_account_id)
    if leg is None:
        return None
    real = _real_legs(tx)
    counterparty = (
        next((p.account_id for p in real if p.id != leg.id), None)
        if len(real) == 2 and tx.split_account_id is None
        else None
    )
    # normalized_name is gone (#137: replaced by the blind index, an HMAC that
    # is NOT normalized text) — recompute the normalized form from the decrypted
    # name for the payee-similarity term of the match score.
    payee = (
        core.normalize_payee(tx.payee.name)
        if tx.payee
        else core.normalize_payee(tx.description or "")
    )
    return core_matching.MatchInput(
        id=tx.id,
        date=tx.date,
        amount=Decimal(leg.amount),
        normalized_payee=payee,
        account_id=leg.account_id,
        currency=leg.currency.strip(),
        counterparty_account_id=counterparty,
    )


def _load_tx(session: Session, tx_id: uuid.UUID) -> Transaction:
    tx = session.execute(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(Transaction.id == tx_id)
    ).scalar_one_or_none()
    if tx is None:
        raise NotFoundError(f"transaction {tx_id} not found")
    return tx


def _pending_transfer(tx: Transaction) -> bool:
    """The pending transfer shape that can also use ordinary matching."""
    if not (
        tx.status == "pending"
        and tx.superseded_by is None
        and (
            (tx.entry_terms is not None and tx.schedule_id is not None)
            or hand_entries.entered_by_hand(tx)
        )
    ):
        return False
    sides = _transfer_sides(tx)
    return sides is not None and sides[0] is core.TransferShape.PLAIN


def pending_transfer_clause() -> ColumnElement[bool]:
    """Narrow to new receivers before reading their postings and backing."""
    return and_(
        Transaction.status == "pending",
        Transaction.superseded_by.is_(None),
        Transaction.split_account_id.is_(None),
        or_(
            and_(Transaction.entry_terms.is_not(None), Transaction.schedule_id.is_not(None)),
            and_(
                Transaction.schedule_id.is_(None),
                Transaction.origin.in_(hand_entries.HAND_ENTRY_ORIGINS),
            ),
        ),
        ~hand_entries.one_real_account_clause(),
        bank_lineage.chain_head_clause(),
    )


def open_clause() -> ColumnElement[bool]:
    return or_(due_entries.open_clause(), pending_transfer_clause())


def _open_rows(session: Session, rows: Iterable[Transaction]) -> list[Transaction]:
    from purser import transfers

    loaded = list(rows)
    pending = [row for row in loaded if _pending_transfer(row)]
    if not pending:
        return [row for row in loaded if due_entries.is_open(row)]
    backed = bank_line_ids(session, pending)
    backed.update(row_id for row_id, _ in transfers.backed_sides(session, pending))
    pending_ids = {row.id for row in pending} - backed
    return [row for row in loaded if due_entries.is_open(row) or row.id in pending_ids]


def is_open(session: Session, tx: Transaction) -> bool:
    return bool(_open_rows(session, [tx]))


def available_receipt_ids(
    session: Session, rows: Iterable[Transaction], *, bank_transfers_only: bool = False
) -> set[uuid.UUID]:
    """Exclude a group if any of its receipts still settles another entry.

    Every receiver uses this check. Pending transfers also require provenance
    that Purser formed the bank transfer from a grouped pair or a conversion.
    """
    from purser import transfers

    loaded = list(rows)
    transfer_shape = transfers.is_transfer_shaped if bank_transfers_only else transfers.is_transfer
    groups = [row for row in loaded if transfer_shape(row)]
    if not groups:
        return set() if bank_transfers_only else {row.id for row in loaded}
    # A converted receipt is itself bank-backed. A link creates a transfer
    # from originals. Absorbing into an independently recorded transfer does
    # neither: those receipts already settle that transfer.
    ancestry = bank_lineage.correction_ancestry(session, [row.id for row in groups])
    provenance_ids = {
        member for row_id, ancestors in ancestry.items() for member in (row_id, *ancestors)
    }
    pairs = {
        owner: (uuid.UUID(payload["outgoing_id"]), uuid.UUID(payload["incoming_id"]))
        for owner, payload in session.execute(
            select(Event.entity_id, Event.payload).where(
                Event.entity_id.in_(provenance_ids),
                Event.type.in_(("transfer.confirmed", "transfer.auto_linked")),
            )
        )
        if "outgoing_id" in payload and "incoming_id" in payload
    }
    originals = {receipt for pair in pairs.values() for receipt in pair}
    receipts = list(
        session.scalars(
            select(Transaction).where(
                or_(
                    Transaction.id.in_(originals),
                    and_(
                        Transaction.superseded_by.in_(provenance_ids),
                        Transaction.status == "void",
                        transfers.linked_original_clause(),
                    ),
                )
            )
        )
    )
    bank_originals = bank_line_ids(session, receipts)
    held = _live_matches_on_lineage(session, [row for row in receipts if row.id in bank_originals])
    occupied = {
        row.superseded_by for row in receipts if _other_confirmed(held.get(row.id, ())) is not None
    }
    occupied.update(
        owner
        for owner, pair in pairs.items()
        if any(_other_confirmed(held.get(receipt, ())) is not None for receipt in pair)
    )
    claimed_groups = {
        row_id
        for row_id, ancestors in ancestry.items()
        if row_id in occupied or not occupied.isdisjoint(ancestors)
    }
    if not bank_transfers_only:
        return {row.id for row in loaded} - claimed_groups

    paired = {
        owner for owner, pair in pairs.items() if all(receipt in bank_originals for receipt in pair)
    }
    prior_ids = provenance_ids - ancestry.keys()
    prior = (
        session.scalars(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(Transaction.id.in_(prior_ids))
        ).all()
        if prior_ids
        else []
    )
    converted = {
        tx_id
        for tx_id, _ in transfers._converted_bank_lines(
            session, [tx for tx in (*groups, *prior) if transfers.is_transfer_shaped(tx)]
        )
    }
    available = paired | converted
    return {
        row.id
        for row in groups
        if row.id not in claimed_groups
        and row.status in MATCHABLE_STATUSES
        and row.superseded_by is None
        and row.schedule_id is None
        and row.entry_terms is None
        and any(member in available for member in (row.id, *ancestry[row.id]))
    }


def grouped_receipt_clause(transaction: Any = Transaction) -> ColumnElement[bool]:
    """Prefilter potential plain and split transfers before loading their receipts."""
    return or_(
        ~hand_entries.one_real_account_clause(transaction),
        transaction.split_account_id.is_not(None),
    )


def receipts_claimed_elsewhere(
    session: Session, posted_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Proposed bank groups whose receipts already settle another entry."""
    if not posted_ids:
        return set()
    groups = list(
        session.scalars(
            select(Transaction)
            .where(Transaction.id.in_(posted_ids), grouped_receipt_clause())
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
        )
    )
    return {row.id for row in groups} - available_receipt_ids(session, groups)


def _same_transfer_accounts(expected: Transaction, posted: Transaction) -> bool:
    return {
        (leg.account_id, leg.currency.strip(), leg.amount > 0) for leg in _real_legs(expected)
    } == {(leg.account_id, leg.currency.strip(), leg.amount > 0) for leg in _real_legs(posted)}


def _one_sided_leg(transfer: Transaction, row: Transaction) -> Posting | None:
    """``row``'s one real leg when it is a flat one-sided row on one of a
    scheduled transfer's accounts, in that leg's direction and currency
    (decision 396), else None: what both the candidacy
    (``variation_receipt``) and the rivalry (``_pending_claims``) of a
    scheduled pending transfer start from."""
    real = _real_legs(row)
    if transfer.schedule_id is None or row.split_account_id is not None or len(real) != 1:
        return None
    leg = real[0]
    own = next((p for p in _real_legs(transfer) if p.account_id == leg.account_id), None)
    if (
        own is None
        or (Decimal(own.amount) > 0) != (Decimal(leg.amount) > 0)
        or own.currency.strip() != leg.currency.strip()
    ):
        return None
    return leg


def _balance_model_leg(expected: Transaction, account_id: uuid.UUID) -> bool:
    """Whether ``account_id`` is a scheduled transfer's leg on a loan or
    property with a feed (decision 406): such an account follows its
    balance and never sends a row the transfer waits for, so a one-sided
    row there (a lender's) is no receipt of the occurrence, expected or
    entered. The paying account's row is the whole transfer (#1299); the
    lender's rows follow the true-up and Balance adjustments (decisions 390
    and 403), and one of exactly that side's amount joins the transfer's
    open side afterwards."""
    if expected.schedule_id is None or _transfer_sides(expected) is None:
        return False
    own = next((p for p in _real_legs(expected) if p.account_id == account_id), None)
    return (
        own is not None
        and own.account.connection_id is not None
        and not hand_entries.sends_own_rows(own.account)
    )


def variation_receipt(session: Session, expected: Transaction, row: Transaction) -> bool:
    """Whether a scheduled pending transfer may be scored against a one-sided
    bank row (decision 396): a flat row on one of its accounts, in that
    leg's direction and currency (``_one_sided_leg``), which the
    waiting-side join's first-receipt test refuses
    (``transfers._entry_receipt_fits``: the amount within the schedule's
    amount match, the payee agreeing, the dates within ``match_days``). Such
    a row is only ever proposed here (``_match_expected``). Two exceptions,
    both about the transfer's other receipt:

    - A row of exactly the leg's amount enters only when it is the
      transfer's only receipt (``replacement.receipt_target``: the other
      account has no feed). With a feed on both accounts the other bank row
      will come, and the two pair and settle the entry on their own; a
      proposal here would hold the row and stop that.
    - Under Recommend the join takes nothing on its own, and a row that is
      the only receipt gets no card from it: a row the test accepts enters
      then too, and is proposed as certain (``recommend``).

    Either account's row may be the one (decision 422): a card issuer's
    row the join refuses is scored like the paying bank's. A leg on a loan
    or property with a feed is never one (``_balance_model_leg``, decision
    406): the lender's rows follow the account's balance true-up (decision
    390), and still reach the transfer through a grouped bank pair
    (decision 303).

    One test for the pool and for whether a proposal can still be
    confirmed."""
    from purser import replacement, transfers

    if not _pending_transfer(expected):
        return False
    leg = _one_sided_leg(expected, row)
    if leg is None:
        return False
    own = next(p for p in _real_legs(expected) if p.account_id == leg.account_id)
    if _balance_model_leg(expected, leg.account_id):
        return False
    only_receipt = replacement.receipt_target(expected, row) is not None
    if Decimal(own.amount) == Decimal(leg.amount) and not only_receipt:
        return False
    if not transfers._entry_receipt_fits(session, expected, row, leg.account_id):
        return True
    return only_receipt and not appsettings.matches_on_its_own()


def _pending_claims(session: Session, other: Transaction, row: Transaction) -> bool:
    """Whether a pending transfer (``_pending_transfer``) competes for
    ``row``: a bank transfer between its two accounts (decision 303), or for
    a scheduled one any flat one-sided row on one of its accounts in that
    leg's direction and currency (``_one_sided_leg``, decision 396). The
    waiting-side join takes such a row when its first-receipt test accepts
    it, and the transfer is scored against it otherwise, so another bill
    weighs that claim whichever runs first. (A row the test accepts that
    the join cannot take, one with no feed provenance, is claimed and taken
    by neither, as before.)"""
    return _same_transfer_accounts(other, row) or _one_sided_leg(other, row) is not None


def is_match_pair(session: Session, expected: Transaction, posted: Transaction) -> bool:
    if not _pending_transfer(expected):
        return due_entries.is_open(expected) and posted.id in available_receipt_ids(
            session, [posted]
        )
    return expected.id in _pending_pairs(session, [(expected, posted)])


def _pending_pairs(
    session: Session,
    pairs: list[tuple[Transaction, Transaction]],
    *,
    exact_manual: Collection[uuid.UUID] = (),
) -> set[uuid.UUID]:
    receivers = {
        tx.id
        for tx in _open_rows(
            session, (expected for expected, _ in pairs if _pending_transfer(expected))
        )
    }
    if not receivers:
        return set()
    posted = {row.id: row for expected, row in pairs if expected.id in receivers}
    heads = bank_lineage.current_rows(session, list(posted))
    moved = set(heads.values()) - posted.keys()
    if moved:
        posted.update(
            {
                row.id: row
                for row in session.scalars(
                    select(Transaction)
                    .options(selectinload(Transaction.postings).selectinload(Posting.account))
                    .where(Transaction.id.in_(moved))
                )
            }
        )
    grouped = available_receipt_ids(
        session,
        (posted[row_id] for row_id in set(heads.values()) if row_id in posted),
        bank_transfers_only=True,
    )
    voided = voids.voided_ids(session, set(heads.values()))
    grouped -= voided
    days = appsettings.entry_match_days() if exact_manual else 0
    return {
        expected.id
        for expected, bank in pairs
        if expected.id in receivers
        and (
            (
                heads[bank.id] in grouped
                and _same_transfer_accounts(expected, posted[heads[bank.id]])
                and (
                    expected.id not in exact_manual
                    or _entry_fits_row(expected, posted[heads[bank.id]], days)
                )
            )
            or (
                heads[bank.id] not in voided
                and variation_receipt(session, expected, posted[heads[bank.id]])
            )
        )
    }


def proposal_is_actionable(
    session: Session, match: Match, expected: Transaction, posted: Transaction
) -> bool:
    if match.restore_expected_status != "pending":
        return is_match_pair(session, expected, posted)
    exact = (
        [expected.id] if expected.schedule_id is None and match.review_reason != "returned" else []
    )
    return expected.id in _pending_pairs(session, [(expected, posted)], exact_manual=exact)


def pending_transfer_proposals(
    session: Session, *, account_id: uuid.UUID | None = None
) -> list[tuple[Match, Transaction, bool]]:
    """Open proposals on pending transfer shapes and whether they can settle."""
    posted = aliased(Transaction)
    stmt = (
        select(Match, Transaction, posted)
        .join(Transaction, Transaction.id == Match.expected_id)
        .join(posted, posted.id == Match.posted_id)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(posted.postings).selectinload(Posting.account),
        )
        .where(Match.state == "proposed", Match.restore_expected_status == "pending")
    )
    if account_id is not None:
        on_account = select(Posting.transaction_id).where(Posting.account_id == account_id)
        stmt = stmt.where(Transaction.id.in_(on_account))
    rows = session.execute(stmt).all()
    if account_id is not None:
        # The payment must be in the account's balance too (as
        # ``proposed_settlements`` reads it): a one-sided row (decision 396)
        # settles the transfer's leg on its own account, and the other leg
        # still counts until that side's row has come.
        counted = _counted_on(
            session, account_id, {expected.id: bank.id for _, expected, bank in rows}
        )
        rows = [row for row in rows if row[1].id in counted]
    eligible = _pending_pairs(
        session,
        [(expected, bank) for _, expected, bank in rows],
        exact_manual={
            expected.id
            for match, expected, _ in rows
            if expected.schedule_id is None and match.review_reason != "returned"
        },
    )
    return [(match, expected, expected.id in eligible) for match, expected, _ in rows]


def _expected_transactions(session: Session) -> list[Transaction]:
    """The open expected rows in the pass's stated order (decision 214), so
    its writes never depend on the order the database returns rows in: a
    bill holding a machine proposal first (a clearly better row reaches it,
    decision 213, before a bill with no match can take that row), then by
    date and id."""
    holds_proposal = (
        select(Match.id)
        .where(
            Match.expected_id == Transaction.id,
            Match.state == "proposed",
            Match.review_reason.is_distinct_from("returned"),
        )
        .exists()
    )
    rows = list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(open_clause())
            .order_by(holds_proposal.desc(), Transaction.date, Transaction.id)
        ).scalars(),
    )
    return _open_rows(session, rows)


@dataclass
class _OnCards:
    """The candidates of ``expected_id`` that only other entries' open
    proposals hold. It cannot take one, but one still counts as a rival
    (DESIGN §5.6): an unanswered card never settles a question."""

    expected_id: uuid.UUID
    rows: set[uuid.UUID] = field(default_factory=set)


def _candidates_for(
    session: Session,
    account_id: uuid.UUID,
    around: date_type,
    claimed: set[uuid.UUID] | None = None,
    *,
    days: int = core_matching.DATE_WINDOW_DAYS,
    grouped_only: bool = False,
    on_cards: _OnCards | None = None,
) -> list[Transaction]:
    """The rows that may settle an expected on ``account_id`` at most
    ``days`` from ``around``: an occurrence's date window, or the
    household's entry match window for a row no schedule made (decision
    222). ``claimed`` is the pass's trade-cash lineage (read here when
    absent). Rows held by a live match are left out; with ``on_cards`` those
    another entry's proposal holds are returned too, and named there."""
    if claimed is None:
        claimed = ledger_service.trade_cash_lineage_set(session)
    window = timedelta(days=days)
    taken = LIVE_MATCH_STATES if on_cards is None else ["confirmed"]
    already_matched = select(Match.posted_id).where(Match.state.in_(taken))
    # Bank reality is origin=import, plus origin=system for the rows the
    # system re-derives from it (unlink clones carry the bank line's content
    # hash). Merged transfers are structural — two real legs — not an origin:
    # the auto-linker's merges are origin=system, a human confirm's carry the
    # confirming actor. A card payment expected on checking must pair with
    # the merge, or it is never matched and double-counts in the forecast
    # (#232).
    two_real_legs = (
        select(Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(Account.is_virtual.is_(False))
        .group_by(Posting.transaction_id)
        .having(func.count(Posting.id) == 2)
    )
    # Follow complete correction pairs, never their reversal half. Origin is
    # the actor of a correction, not evidence of whether its root was a bank
    # line (#419). UNION deduplicates structural transfer roots and descendants.
    bank_heads = (
        select(Transaction.id)
        .where(
            or_(
                Transaction.origin == "import",
                and_(Transaction.origin == "system", Transaction.content_hash.is_not(None)),
                # A split is not a transfer (decision 118): it settles a bill
                # only through a bank lineage, like any one-sided row.
                and_(Transaction.id.in_(two_real_legs), Transaction.split_account_id.is_(None)),
            )
        )
        .cte("bank_corrections", recursive=True)
    )
    reversal = aliased(Transaction)
    replacement = aliased(Transaction)
    bank_heads = bank_heads.union(
        select(replacement.id)
        .join(reversal, replacement.reverses_id == reversal.id)
        .join(bank_heads, reversal.reverses_id == bank_heads.c.id)
    )
    reversed_ids = select(Transaction.reverses_id).where(Transaction.reverses_id.is_not(None))
    if grouped_only:
        # The account/date search already selects one leg. Look for a real
        # counterparty on those rows before checking their bank provenance.
        other_leg = aliased(Posting)
        candidate = and_(
            Transaction.split_account_id.is_(None),
            bank_lineage.chain_head_clause(),
            select(other_leg.id)
            .join(Account, Account.id == other_leg.account_id)
            .where(
                other_leg.transaction_id == Transaction.id,
                other_leg.account_id != account_id,
                Account.is_virtual.is_(False),
            )
            .exists(),
        )
    else:
        candidate = and_(
            Transaction.id.in_(select(bank_heads.c.id)), Transaction.id.not_in(reversed_ids)
        )
    # A securities trade's cash (decision 103) moves with its trade and never
    # settles a bill. Purser's own trade row carries no content hash, so it
    # is not a bank head; the bank row a trade linked as its cash, and the
    # correction chain between them, are: ``claimed``, the lineage read once
    # per pass, filters them below.
    rows = [
        tx
        for tx in session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(
                Transaction.status.in_(MATCHABLE_STATUSES),
                candidate,
                Transaction.superseded_by.is_(None),
                Transaction.schedule_id.is_(None),
                Transaction.entry_terms.is_(None),
                Transaction.id.not_in(already_matched),
                # A void's zero head (and the original behind it) settles
                # nothing (decision 174): THE predicate, voids.voided_clause.
                ~voids.voided_clause(),
                Posting.account_id == account_id,
                Transaction.date >= around - window,
                Transaction.date <= around + window,
            )
            .distinct()
        ).scalars()
        if tx.id not in claimed
    ]
    # A correction leaves a match on the corrected original, the matcher's
    # bank row (§5): its replacement carries on a bank line that already
    # settles a bill (or is proposed for one), so it settles nothing else.
    held = _live_matches_on_lineage(session, rows)
    if on_cards is not None:
        carded = {
            row_id
            for row_id, matches in held.items()
            if all(m.state == "proposed" and m.expected_id != on_cards.expected_id for m in matches)
        }
        on_cards.rows |= carded
        held = {row_id: matches for row_id, matches in held.items() if row_id not in carded}
    return [tx for tx in rows if tx.id not in held]


def candidate_pools(
    session: Session,
    expected: Transaction,
    claimed: set[uuid.UUID],
    *,
    days: int = core_matching.DATE_WINDOW_DAYS,
    proposed: Transaction | None = None,
    on_cards: _OnCards | None = None,
) -> Iterable[tuple[Posting, list[Transaction]]]:
    """The rows each real leg of ``expected`` is judged against. A pending
    transfer takes a compatible grouped bank transfer, on both of its
    accounts (decision 303); a scheduled one also takes the one-sided rows
    on each leg's account that ``variation_receipt`` accepts (decision
    396), on either account (decision 422), except on a loan or property
    with a feed (``_balance_model_leg``, decision 406)."""
    grouped = _pending_transfer(expected)
    grouped_pool = None
    for leg in _real_legs(expected):
        if expected.split_account_id is not None and leg.account_id != expected.split_account_id:
            continue
        if grouped_pool is None:
            pool = _candidates_for(
                session,
                leg.account_id,
                expected.date,
                claimed,
                days=days,
                grouped_only=grouped,
                on_cards=on_cards,
            )
            if proposed is not None:
                pool.append(proposed)
            available = available_receipt_ids(session, pool, bank_transfers_only=grouped)
            pool = [row for row in pool if row.id in available]
            if not grouped:
                if _balance_model_leg(expected, leg.account_id):
                    # A loan's or property's own row never takes a transfer
                    # occurrence (decision 406); a bank transfer between its
                    # two accounts still does.
                    pool = [row for row in pool if _same_transfer_accounts(expected, row)]
                yield leg, pool
                continue
            grouped_pool = [row for row in pool if _same_transfer_accounts(expected, row)]
        if expected.schedule_id is None:
            yield leg, grouped_pool
            continue
        one_sided = _candidates_for(
            session, leg.account_id, expected.date, claimed, days=days, on_cards=on_cards
        )
        if proposed is not None:
            one_sided.append(proposed)
        yield (
            leg,
            grouped_pool + [row for row in one_sided if variation_receipt(session, expected, row)],
        )


def _on_bank_lines(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, set[uuid.UUID]]:
    """``{row: the rows that carry its bank line now}``: forward through
    corrections and pending rows that posted, in any order
    (``lineage.current_rows``), and on into the transfer the line was linked
    into. A linked transfer carries the lines of the bank rows it was made
    of, so once it is unlinked they are its rows."""
    heads = bank_lineage.current_rows(session, ids)
    merged = {
        row_id: transfer
        for row_id, transfer in session.execute(
            select(Transaction.id, Transaction.superseded_by).where(
                Transaction.id.in_(heads.values()), Transaction.superseded_by.is_not(None)
            )
        ).all()
        if transfer is not None
    }
    transfers = bank_lineage.current_rows(session, set(merged.values()))
    chains = bank_lineage.correction_chains(session, {*heads.values(), *transfers.values()})
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    for row_id, head in heads.items():
        out[row_id] = {row_id} | chains[head]
    unlinked = _unlinked_rows(session, set().union(*out.values()))
    parts = _on_bank_lines(session, set().union(*unlinked.values())) if unlinked else {}
    for row_id, head in heads.items():
        for transfer in out[row_id] & unlinked.keys():
            out[row_id] = out[row_id].union(*(parts[part] for part in unlinked[transfer]))
        if head in merged:
            out[row_id] |= chains[transfers[merged[head]]]
    return out


def _unlinked_rows(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, set[uuid.UUID]]:
    """``{transfer: the bank rows a person's unlink gave back}`` for the
    ``ids`` that were unlinked."""
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    for transfer_id, payload in session.execute(
        select(Event.entity_id, Event.payload).where(
            Event.type == "transfer.unlinked", id_in(Event.entity_id, ids)
        )
    ).all():
        out.setdefault(transfer_id, set()).update(
            uuid.UUID(row["id"]) for row in payload.get("resurrected", [])
        )
    return out


def _rejected_rows(session: Session, expected: Transaction) -> set[uuid.UUID]:
    """The bank rows a person rejected for this expected, however the
    bank line went on since (``_on_bank_lines``, decision 86): never its
    candidates. A match a person undid is rejected too (``unmatch``)."""
    rejected = suggestions_service.rejected_bank_rows(session, expected)
    return set().union(*_on_bank_lines(session, rejected).values()) if rejected else rejected


def _forget_rejection(
    session: Session, expected: Transaction, posted: Transaction, *, actor_token_id: uuid.UUID
) -> None:
    """A person puts a pair together again after rejecting it (a match by
    hand, a pair sent back to review): the later decision wins, whichever row
    of the bank line the rejection named."""
    rejected = suggestions_service.rejected_bank_rows(session, expected)
    named = {
        row_id for row_id, line in _on_bank_lines(session, rejected).items() if posted.id in line
    }
    if named:
        suggestions_service.forget_rejections(
            session, expected, named, actor_token_id=actor_token_id
        )


def stored_payee_rule(
    mode: str, texts: Sequence[Mapping[str, Any]] | None
) -> core_matching.PayeeRule | None:
    """The bank-text rule a schedule (or an entered occurrence's terms)
    stores (decision 224), None for ``automatic``."""
    if mode == "automatic" or not texts:
        return None
    return core_matching.PayeeRule(
        mode,
        tuple(core_matching.BankText(str(t["text"]), anywhere=bool(t["anywhere"])) for t in texts),
    )


def schedule_payee_rule(schedule: Schedule) -> core_matching.PayeeRule | None:
    return stored_payee_rule(schedule.payee_match, schedule.payee_match_texts)


def _payee_rule(session: Session, expected: Transaction) -> core_matching.PayeeRule | None:
    """The bank-text rule of the occurrence's schedule (decision 224), None
    for ``automatic`` and for a row no schedule made."""
    if expected.entry_terms is not None:
        terms = expected.entry_terms
        texts = terms.get("payee_match_texts")
        if texts is None and terms.get("payee_match_text"):
            # Entered before a schedule had a list (#1622): one whole-word text.
            texts = [{"text": terms["payee_match_text"], "anywhere": False}]
        return stored_payee_rule(str(terms["payee_match"]), texts)
    if expected.schedule_id is None:
        return None
    schedule = session.get(Schedule, expected.schedule_id)
    return schedule_payee_rule(schedule) if schedule is not None else None


def _occurrence_payee(session: Session, tx: Transaction) -> str | None:
    """The payee name a schedule's occurrence is called by (decision 405):
    its own, else its schedule's, since a transfer schedule's instances
    store none. None for a row no schedule made that has no payee."""
    if tx.payee is not None:
        return str(tx.payee.name)
    if tx.schedule_id is None:
        return None
    schedule = session.get(Schedule, tx.schedule_id)
    payee = session.get(Payee, schedule.payee_id) if schedule and schedule.payee_id else None
    return str(payee.name) if payee is not None else None


def passes_payee_rule(rule: core_matching.PayeeRule, row: Transaction) -> bool:
    """Whether a bank row passes a schedule's bank-text rule: its payee name
    or its description (``core.matching.payee_rule_passes``)."""
    return core_matching.payee_rule_passes(
        rule, payee=row.payee.name if row.payee else None, description=row.description
    )


@dataclass(frozen=True)
class _Wanted:
    """What an occurrence asks of a bank row on one of its accounts: its
    schedule's three criteria, and the occurrence seen from there."""

    criteria: core_criteria.Criteria
    entry: core_matching.MatchInput
    window: schedule_timing.Window | None = None


def _wanted(session: Session, occurrence: Transaction, account_id: uuid.UUID) -> _Wanted | None:
    """None for a row no schedule made, or one with no leg there. The payee
    looked for is the schedule's, whatever a person calls one occurrence;
    an entered occurrence keeps the options it was entered with."""
    from purser import schedules as schedules_service

    option = _occurrence_amount_rule(session, occurrence)
    schedule = session.get(Schedule, occurrence.schedule_id) if occurrence.schedule_id else None
    entry = _match_input(occurrence, account_id)
    if option is None or schedule is None or entry is None:
        return None
    payee = schedules_service.schedule_payee(schedule)
    if payee is not None:
        entry = replace(entry, normalized_payee=core.normalize_payee(payee))
    other = next((p for p in _real_legs(occurrence) if p.account_id != account_id), None)
    plain_transfer = entry.counterparty_account_id is not None and other is not None
    return _Wanted(
        core_criteria.Criteria(
            rule=_payee_rule(session, occurrence),
            payee=payee,
            amount=option,
            other_account=str(other.account.name) if plain_transfer and other else None,
        ),
        entry,
        schedule_timing.window_for(session, occurrence, schedule),
    )


def bank_text_rows(
    session: Session, rows: Collection[Transaction]
) -> dict[uuid.UUID, list[Transaction]]:
    """The rows whose text the bank sent for each linked transfer in
    ``rows``, on either of its accounts: the originals it was made of, and
    the transfer itself when it is a converted bank row. A link can carry a
    generated label, so its own text says nothing otherwise. The schedule
    form's preview reads the same rows (``match_criteria``)."""
    from purser import transfers

    linked = {row.id: row for row in rows if len(_real_legs(row)) > 1}
    if not linked:
        return {}
    originals = session.scalars(
        select(Transaction)
        .options(selectinload(Transaction.payee))
        .where(
            id_in(Transaction.superseded_by, linked),
            Transaction.status == "void",
            transfers.linked_original_clause(),
        )
        .order_by(Transaction.date, Transaction.id)
    ).all()
    from_bank = bank_line_ids(session, [*originals, *linked.values()])
    out: dict[uuid.UUID, list[Transaction]] = {}
    for original in originals:
        if original.id in from_bank and original.superseded_by is not None:
            out.setdefault(original.superseded_by, []).append(original)
    for row in linked.values():
        if row.id in from_bank:
            out.setdefault(row.id, []).append(row)
    return out


def _agreement(
    session: Session,
    wanted: _Wanted,
    row: Transaction,
    bank: core_matching.MatchInput,
    *,
    linked_with: Transaction | None = None,
) -> core_matching.Agreement | None:
    """Which of the occurrence's criteria ``row`` meets, seen as ``bank``. A
    linked transfer is held to the texts the bank sent (``bank_text_rows``);
    None when the schedule has a text of its own and the bank sent none."""
    entry = wanted.entry
    linked = True if bank.counterparty_account_id is not None else None
    texts = [row]
    if linked and linked_with is None and wanted.criteria.rule is not None:
        texts = bank_text_rows(session, [row]).get(row.id, [])
    agreements = [
        core_criteria.check(
            wanted.criteria,
            expected_amount=entry.amount,
            due=entry.date,
            date_agrees=wanted.window.includes(bank.date) if wanted.window else None,
            row=core_criteria.BankRow(
                payee=text.payee.name if text.payee else None,
                description=text.description,
                amount=bank.amount,
                date=bank.date,
                linked=linked,
            ),
        )
        for text in texts
    ]
    return next((a for a in agreements if a.bank_text), agreements[0] if agreements else None)


def _judge(
    session: Session, wanted: _Wanted, row: Transaction, *, linked_with: Transaction | None = None
) -> core_matching.Scored | None:
    """One bank row held to an occurrence's criteria (``core.criteria``,
    decision 456), or None when it is nothing to it: not on that account in
    that direction and currency, more than ``DATE_WINDOW_DAYS`` away, a
    transfer when the occurrence is not one, or neither a match nor a
    suggestion. ``linked_with`` is the other side of a pair about to be
    linked: ``row`` is judged as the transfer the two will be."""
    entry = wanted.entry
    bank = _match_input(row, entry.account_id)
    if bank is not None and linked_with is not None:
        far = _real_leg(linked_with)
        assert far is not None
        bank = replace(
            bank, counterparty_account_id=far.account_id, date=min(row.date, linked_with.date)
        )
    if (
        bank is None
        or not (
            wanted.window.includes(bank.date, minimum_days=core_matching.DATE_WINDOW_DAYS)
            if wanted.window
            else abs((bank.date - entry.date).days) <= core_matching.DATE_WINDOW_DAYS
        )
        or not core_matching.compatible(entry, bank)
        or (bank.counterparty_account_id is not None and entry.counterparty_account_id is None)
    ):
        return None
    agreement = _agreement(session, wanted, row, bank, linked_with=linked_with)
    if agreement is None:
        return None
    scored = core_matching.score(entry, replace(bank, payee_agreed=agreement.bank_text))
    tier = core_criteria.tier(wanted.criteria.amount, agreement, variance=scored.variance)
    if tier is core_matching.Tier.NONE:
        return None
    return replace(scored, tier=tier, agreement=agreement)


def _claim(
    session: Session, occurrence: Transaction, row: Transaction
) -> core_matching.Scored | None:
    """What a schedule's occurrence makes of ``row``, through whichever of
    its real accounts makes the most of it. None when the row neither
    matches it nor would be suggested for it."""
    best: core_matching.Scored | None = None
    for leg in _real_legs(occurrence):
        wanted = _wanted(session, occurrence, leg.account_id)
        scored = _judge(session, wanted, row) if wanted is not None else None
        if scored is not None and (best is None or scored.rank > best.rank):
            best = scored
    return best


def failed_criteria(
    session: Session, entry: Transaction, row: Transaction
) -> tuple[list[core_matching.Criterion], bool]:
    """Which criteria ``row`` does not meet for ``entry`` (decision 491), of
    ``bank_text``, ``amount`` and ``date``, and whether the amount failed on
    a fixed bill, whose new price accepting the match offers (decision 197).
    Read now, whatever reason the proposal stores, through the account they
    share on which most agrees. A row no schedule made wants its exact amount
    within the household's days (decision 222), and has no text to meet."""
    on_row = {p.account_id for p in _real_legs(row)}
    best: core_matching.Agreement | None = None
    for leg in _real_legs(entry):
        bank = _match_input(row, leg.account_id) if leg.account_id in on_row else None
        if bank is None:
            continue
        wanted = _wanted(session, entry, leg.account_id)
        found: core_matching.Agreement | None
        if wanted is not None:
            found = _agreement(session, wanted, row, bank)
        else:
            days = abs((row.date - entry.date).days)
            found = core_matching.Agreement(
                bank_text=True,
                amount=bank.amount == Decimal(leg.amount),
                date=days <= appsettings.entry_match_days(),
            )
        if found is not None and (best is None or len(found.failed) < len(best.failed)):
            best = found
    failed = best.failed if best is not None else []
    return failed, "amount" in failed and _fixed_bill(session, entry)


def _fixed_bill(session: Session, entry: Transaction) -> bool:
    from purser import schedules

    schedule = session.get(Schedule, entry.schedule_id) if entry.schedule_id else None
    amount = schedules.fixed_amount(schedule) if schedule is not None else None
    return amount is not None and amount < 0


def _loses_a_side(entry: Transaction) -> bool:
    """A two-leg row no schedule made with a bank feed on exactly one of its
    accounts (``hand_entries.feed_on_one_side``): settled against that
    account's one-sided bank row, the other account would never get its
    side. The server refuses to make one (``refuse_one_sided_transfer``),
    but a feed connected or removed since, and a file import's uncleared
    transfer, still give this shape."""
    real = _real_legs(entry)
    return (
        entry.split_account_id is None
        and len(real) == 2
        and hand_entries.feed_on_one_side(real[0].account, real[1].account)
    )


def _entry_fit(
    entry: Transaction, row: Transaction, account_id: uuid.UUID, days: int
) -> tuple[core_matching.MatchInput, core_matching.MatchInput] | None:
    """``(entry, row)`` as seen through ``account_id`` when the bank row
    fits the row no schedule made there (``core.matching.entry_fits``,
    decision 222), else None. A transfer entry that would lose a side
    (``_loses_a_side``) fits no one-sided bank row: only a transfer between
    its two accounts."""
    ei, pi = _match_input(entry, account_id), _match_input(row, account_id)
    if ei is None or pi is None:
        return None
    if pi.counterparty_account_id is None and _loses_a_side(entry):
        return None
    return (ei, pi) if core_matching.entry_fits(ei, pi, days=days) else None


def _entry_fits_row(entry: Transaction, row: Transaction, days: int) -> bool:
    """Whether a row no schedule made fits ``row`` on one of its real
    accounts (``_entry_fit``)."""
    return any(
        _entry_fit(entry, row, leg.account_id, days) is not None for leg in _real_legs(entry)
    )


def _open_near(
    session: Session, entry: Transaction, row: Transaction, days: int
) -> list[Transaction]:
    """The other open entries on ``row``'s accounts dated near enough to
    claim it, in a stated order."""
    accounts = {p.account_id for p in _real_legs(row)}
    window = timedelta(days=max(days, core_matching.DATE_WINDOW_DAYS))
    varying = (
        select(Schedule.id)
        .where(Schedule.id == Transaction.schedule_id, Schedule.timing_varies.is_(True))
        .exists()
    )
    wide = timedelta(days=schedule_timing.MAX_DAYS)
    others = session.execute(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            open_clause(),
            Transaction.id != entry.id,
            or_(
                Transaction.date.between(row.date - window, row.date + window),
                and_(
                    or_(
                        varying,
                        Transaction.entry_terms.is_not(None),
                    ),
                    Transaction.date.between(row.date - wide, row.date + wide),
                ),
            ),
            Transaction.id.in_(
                select(Posting.transaction_id).where(Posting.account_id.in_(accounts))
            ),
        )
        .order_by(Transaction.date, Transaction.id)
    ).scalars()
    nearby = []
    for other in others:
        if other.schedule_id is None:
            close = abs((other.date - row.date).days) <= window.days
        elif (actual_window := schedule_timing.window_for(session, other)) is not None:
            close = actual_window.includes(row.date, minimum_days=core_matching.DATE_WINDOW_DAYS)
        else:
            close = abs((other.date - row.date).days) <= core_matching.DATE_WINDOW_DAYS
        if close:
            nearby.append(other)
    return [
        other
        for other in _open_rows(session, nearby)
        if not _pending_transfer(other) or _pending_claims(session, other, row)
    ]


def _best_for_expected(
    session: Session,
    expected: Transaction,
    claimed: set[uuid.UUID],
    *,
    proposed_row: Transaction | None = None,
    holds_match: bool = False,
) -> core_matching.Scored | None:
    """The bank row a schedule's occurrence would take, judged on each of its
    real accounts — a two-leg expected transfer can be settled by a merged
    transfer or by the bank row on either side (#232) — or None when there
    is none, or another occurrence has the better claim to it (decision
    214: it takes nothing this pass, not its next row).

    A row that meets every criterion comes before any that does not, and the
    score orders the rest. It keeps the auto tier only when nothing competes
    for the occurrence (DESIGN §5.6): no account has two rows that meet every
    criterion, and nothing else wants any of those rows. That is counted over
    facts: a row or an occurrence an open card holds is as much a rival as a
    free one, so an unanswered card never makes another pair certain.

    A bank row a person rejected for this expected's slot is never a
    candidate again (``_rejected_rows``). An explicit ``match`` can still
    pair them. ``proposed_row`` is the bank row the expected's own open
    proposal holds, judged beside the rest unless another live match holds
    its bank line (#824 round 3). ``holds_match`` says it has a live match,
    and then it stands back from nobody."""
    proposal_free = proposed_row is not None and not any(
        m.expected_id != expected.id
        for m in _live_matches_on_lineage(session, [proposed_row]).get(proposed_row.id, [])
    )
    rejected = _rejected_rows(session, expected)
    on_cards = _OnCards(expected.id)
    found: dict[uuid.UUID, core_matching.Scored] = {}
    # The accounts each row meets every criterion on: a transfer's two sides
    # are on two accounts, and are no rivals of each other.
    meets: dict[uuid.UUID, set[uuid.UUID]] = {}
    window = schedule_timing.window_for(session, expected)
    search_days = core_matching.DATE_WINDOW_DAYS
    if window is not None:
        search_days = max(search_days, window.early_days, window.late_days)
    for leg, pool in candidate_pools(
        session,
        expected,
        claimed,
        days=search_days,
        proposed=proposed_row if proposal_free else None,
        on_cards=on_cards,
    ):
        wanted = _wanted(session, expected, leg.account_id)
        if wanted is None:
            continue
        for candidate in pool:
            if candidate.id == expected.id or candidate.id in rejected:
                continue
            scored = _judge(session, wanted, candidate)
            if scored is None:
                continue
            if scored.tier is core_matching.Tier.AUTO:
                meets.setdefault(candidate.id, set()).add(leg.account_id)
            if candidate.id not in found or scored.rank > found[candidate.id].rank:
                found[candidate.id] = scored
    free = [scored for row_id, scored in found.items() if row_id not in on_cards.rows]
    if not free:
        return None
    best = max(free, key=lambda item: (item.rank, str(item.candidate_id)))
    certain = best.tier is core_matching.Tier.AUTO
    if certain:
        on_account = Counter(account for accounts in meets.values() for account in accounts)
        ambiguous = max(on_account.values()) > 1
    else:
        ambiguous = any(
            item.candidate_id != best.candidate_id
            and item.score >= best.score - core_matching.AMBIGUITY_MARGIN
            for item in free
        )
    entry_days = appsettings.entry_match_days()
    slot = expected.occurrence_date or expected.date
    varies = window is not None
    ahead: dict[uuid.UUID, Transaction] = {}
    meeting: set[uuid.UUID] = set()  # the others whose criteria it meets
    # Contention is decided over every row that meets the criteria, never
    # over the one that happens to rank first.
    judged = [_load_tx(session, i) for i in ([*meets] if certain else [best.candidate_id])]
    near = [(row, o) for row in judged for o in _open_near(session, expected, row, entry_days)]
    for row, other in near:
        scored = found[row.id]
        if other.schedule_id is None:
            # A row no schedule made competes by its own test (decision 222).
            competes, outranks = _entry_fits_row(other, row, entry_days), False
        else:
            claim = _claim(session, other, row)
            if claim is None:
                continue
            if other.schedule_id == expected.schedule_id:
                earlier = (other.occurrence_date or other.date) <= slot
                if varies and (certain or claim.tier is core_matching.Tier.AUTO):
                    competes = claim.tier is core_matching.Tier.AUTO
                    outranks = competes and (not certain or earlier)
                else:
                    competes = outranks = earlier
            else:
                competes = claim.tier is core_matching.Tier.AUTO or (
                    not certain and claim.score >= scored.score - core_matching.AMBIGUITY_MARGIN
                )
                outranks = claim.rank > scored.rank or (
                    claim.rank == scored.rank
                    and (other.date, str(other.id)) < (expected.date, str(expected.id))
                )
            if claim.tier is core_matching.Tier.AUTO:
                meeting.add(other.id)
        # An answered question is not asked again.
        if (competes or outranks) and row.id not in _rejected_rows(session, other):
            ambiguous = ambiguous or competes
            if outranks and row.id == best.candidate_id:
                ahead[other.id] = other
    if ahead and not holds_match:
        holding = set(
            session.scalars(
                select(Match.expected_id).where(
                    Match.expected_id.in_(ahead), Match.state.in_(LIVE_MATCH_STATES)
                )
            )
        )
        if ahead.keys() - holding or (
            not certain and any(_can_take(session, ahead[i]) for i in ahead.keys() & meeting)
        ):
            return None
    return replace(best, tier=core_matching.Tier.PROPOSED, ambiguous=True) if ambiguous else best


def _meets(session: Session, occurrence: Transaction, row: Transaction) -> bool:
    """Whether ``row`` meets every criterion of a schedule's occurrence."""
    claim = _claim(session, occurrence, row)
    return claim is not None and claim.tier is core_matching.Tier.AUTO


def _can_take(session: Session, occurrence: Transaction) -> bool:
    """Whether an occurrence that meets another bank row's criteria would
    take that row: it has no live match, or only the matcher's own card on a
    row that does not meet them."""
    live = session.scalars(
        select(Match).where(Match.expected_id == occurrence.id, Match.state.in_(LIVE_MATCH_STATES))
    ).all()
    return all(
        match.state == "proposed"
        and match.review_reason != "returned"
        and not _meets(session, occurrence, _load_tx(session, match.posted_id))
        for match in live
    )


def _gives_way(session: Session, expected: Transaction, row: Transaction) -> bool:
    """Whether the matcher's own card of ``expected`` on ``row`` goes: the
    row does not meet its criteria, and meets those of another occurrence
    that would take it. Which occurrence got a card first then decides
    nothing (decision 214)."""
    if _meets(session, expected, row):
        return False
    slot = expected.occurrence_date or expected.date
    varies = schedule_timing.window_for(session, expected) is not None
    return any(
        other.schedule_id is not None
        and (
            varies
            or other.schedule_id != expected.schedule_id
            or (other.occurrence_date or other.date) <= slot
        )
        and _meets(session, other, row)
        and row.id not in _rejected_rows(session, other)
        and _can_take(session, other)
        for other in _open_near(session, expected, row, appsettings.entry_match_days())
    )


def _contested(session: Session, entry: Transaction, row: Transaction, days: int) -> bool:
    """Whether another open expected row could claim the one bank row that
    fits ``entry`` (decision 222): an open expected row whose rejection
    memory does not name the row, that is another row no schedule made which
    the row fits by the same test, or a schedule's occurrence that the row
    matches or would be suggested for (``_claim``).

    A rival that already holds a proposal on another bank row still
    contests: with two entries of one amount and two bank rows of it, each
    entry is a review, and neither settles because the other's proposal took
    one row out of the pool (which purchase is which row is the person's to
    say). Once a person confirms one pair, its entry is no longer open, and
    the other is the only claimant of the row that is left."""
    for other in _open_near(session, entry, row, days):
        claims = (
            _entry_fits_row(other, row, days)
            if other.schedule_id is None
            else _claim(session, other, row) is not None
        )
        if claims and row.id not in _rejected_rows(session, other):
            return True
    return False


def _best_for_entry(
    session: Session,
    expected: Transaction,
    claimed: set[uuid.UUID],
    *,
    proposed_row: Transaction | None = None,
) -> core_matching.Scored | None:
    """The decision for an expected row no schedule made (a hand entry, an
    uncleared imported row; decision 222), in an occurrence's shape. Its
    candidates are the pool's rows (``_candidates_for``, every exclusion
    kept, less the rejection memory) on each of its real accounts inside the
    household's entry match window whose leg there has the entry's currency
    and exactly its signed amount (``_entry_fit``: a two-leg bank row only
    for a transfer between the same accounts, and no one-sided row for a
    transfer entry that would lose a side); the payee plays no part. **The
    only fit both ways** is certain (the auto tier): one fitting row that no
    other open expected row could claim (``_contested``). Anything else that
    fits is a review (``ambiguous``) on the nearest-dated fit; no fit is
    None. A fit that another entry's open card holds cannot be taken, and is
    counted (``_OnCards``): an unanswered card settles nothing.

    ``proposed_row`` is the bank row the entry's open proposal holds, judged
    beside the pool as in ``_best_for_expected``."""
    days = appsettings.entry_match_days()
    proposal_free = proposed_row is not None and not any(
        m.expected_id != expected.id
        for m in _live_matches_on_lineage(session, [proposed_row]).get(proposed_row.id, [])
    )
    rejected = _rejected_rows(session, expected)
    on_cards = _OnCards(expected.id)
    entry_input: core_matching.MatchInput | None = None
    fits: dict[uuid.UUID, core_matching.MatchInput] = {}
    rows: dict[uuid.UUID, Transaction] = {}
    for leg, pool in candidate_pools(
        session,
        expected,
        claimed,
        days=days,
        proposed=proposed_row if proposal_free else None,
        on_cards=on_cards,
    ):
        if _match_input(expected, leg.account_id) is None:
            continue
        for candidate in pool:
            if candidate.id == expected.id or candidate.id in rejected or candidate.id in fits:
                continue
            fit = _entry_fit(expected, candidate, leg.account_id, days)
            if fit is not None:
                # A two-leg entry is seen through the first account a row
                # fits it on: every fit is exact, whichever leg it matched.
                entry_input = entry_input or fit[0]
                fits[candidate.id] = fit[1]
                rows[candidate.id] = candidate
    if entry_input is None:
        return None
    contested = len(fits) > 1 or _contested(session, expected, next(iter(rows.values())), days)
    free = [fit for row_id, fit in fits.items() if row_id not in on_cards.rows]
    return core_matching.entry_match(entry_input, free, contested=contested)


def _varying_schedule(session: Session, schedule_id: uuid.UUID) -> bool:
    schedule = session.get(Schedule, schedule_id)
    return schedule is not None and schedule.timing_varies


def amount_match_rule(schedule: Schedule | None) -> core_matching.AmountMatch | None:
    """A schedule's amount match (decisions 142 and 186), None for a row no
    schedule made."""
    if schedule is None:
        return None
    return core_matching.AmountMatch(
        mode=schedule.amount_match,
        amount=(Decimal(schedule.within_amount) if schedule.within_amount is not None else None),
        percent=(Decimal(schedule.within_percent) if schedule.within_percent is not None else None),
        days=schedule.match_days,
    )


def _occurrence_amount_rule(session: Session, tx: Transaction) -> core_matching.AmountMatch | None:
    terms = tx.entry_terms
    if terms is None:
        return amount_match_rule(session.get(Schedule, tx.schedule_id)) if tx.schedule_id else None
    return core_matching.AmountMatch(
        mode=str(terms["amount_match"]),
        amount=None if terms["within_amount"] is None else Decimal(terms["within_amount"]),
        percent=None if terms["within_percent"] is None else Decimal(terms["within_percent"]),
        days=int(terms["match_days"]),
    )


def _awaits_scheduled_bank_pair(
    session: Session,
    expected: Transaction,
    candidate: Transaction,
) -> bool:
    from purser import replacement, transfers

    sides = _transfer_sides(expected)
    if sides is None or sides[0] is not core.TransferShape.PLAIN:
        return False
    _, outgoing, incoming = sides
    # Settling would make the bank row a transfer to the account with no
    # feed (#1299): a category a person chose on it is theirs to give up,
    # so the pair stays a proposal for them to accept.
    if replacement.receipt_target(
        expected, candidate
    ) is not None and hand_entries.category_chosen_by_person(session, candidate):
        return True
    if (
        _hold_target(candidate, expected) is not None
        and hand_entries.sends_own_rows(outgoing.account)
        and hand_entries.sends_own_rows(incoming.account)
    ):
        # The first bank row that fits settles the occurrence, from either
        # account (decision 422, amending 244): it is held for the other
        # account's row (decision 65), which pairs with it when it comes.
        # Not a bank-pending row (the automatic paths take posted rows
        # only: a pending row comes back posted as a new row), and not one
        # whose category a person chose: that is theirs to give up.
        return candidate.status != "posted" or hand_entries.category_chosen_by_person(
            session, candidate
        )
    # Matching can see a receipt before the transfer is booked. Automatic
    # confirmation cannot remove the other leg, including when a rule edit
    # re-scores the resulting proposal.
    if due_entries.is_plan(expected) and _hold_target(candidate, expected) is not None:
        schedule = session.get(Schedule, expected.schedule_id)
        if (
            schedule is not None
            and not schedule.timing_varies
            and schedule.autopost_policy == "auto_post"
        ):
            return True
    if not (
        transfers.synced_account(outgoing.account) and transfers.synced_account(incoming.account)
    ):
        return False
    backed = transfers.posted_backed_sides(session, candidate)
    return outgoing.account_id not in backed or incoming.account_id not in backed


def _transfer_correction(
    session: Session, expected: Transaction, original: Transaction
) -> Transaction | None:
    """A transfer correction on the proposal's bank line can cover both legs."""
    sides = _transfer_sides(expected)
    if (
        expected.schedule_id is None
        or sides is None
        or sides[0] is not core.TransferShape.PLAIN
        or original.status not in MATCHABLE_STATUSES
        or original.superseded_by is not None
    ):
        return None
    head_id = bank_lineage.current_rows(session, [original.id])[original.id]
    if head_id == original.id:
        return None
    head = _load_tx(session, head_id)
    head_sides = _transfer_sides(head)
    if (
        head.status in MATCHABLE_STATUSES
        and head.superseded_by is None
        and head.reverses_id is not None
        and head_sides is not None
        and head_sides[0] is core.TransferShape.PLAIN
        and sides[1].account_id == head_sides[1].account_id
        and sides[2].account_id == head_sides[2].account_id
    ):
        return head
    return None


def _lock_open_expected(session: Session, expected: Transaction) -> Transaction:
    if _pending_transfer(expected):
        lock_entry_account(session, expected, skip_locked=True)
    if (
        due_entries.is_plan(expected)
        and expected.schedule_id is not None
        and due_entries.lock_schedule(session, expected.schedule_id, skip_locked=True) is None
    ):
        raise ledger_service.RowBusy("the schedule is held by another writer")
    return ledger_service.lock_transaction(session, expected.id, skip_locked=True)


def _is_current_correction(
    session: Session, original_id: uuid.UUID, head: Transaction, line: set[uuid.UUID]
) -> bool:
    return (
        original_id in line
        and head.superseded_by is None
        and bank_lineage.current_rows(session, [original_id])[original_id] == head.id
    )


def _retarget_transfer_proposal(
    session: Session,
    expected: Transaction,
    proposal: Match,
    head: Transaction,
    *,
    reason: str | None = None,
) -> None:
    """Keep a retained proposal, but mirror the bank revision now in the register."""
    original_id = proposal.posted_id
    try:
        expected = _lock_open_expected(session, expected)
        if not is_open(session, expected):
            return
        line = lock_bank_line(session, head.id, skip_locked=True)
        head = ledger_service.lock_transaction(session, head.id, skip_locked=True)
        if head.status not in MATCHABLE_STATUSES or not _is_current_correction(
            session, original_id, head, line
        ):
            return
        if not is_match_pair(session, expected, head):
            return
        _refuse_voided_line(session, head, line)
        if not _lock_proposals(session, [proposal.id], skip_locked=True):
            return
    except _SKIPPED:
        return
    if proposal.posted_id != original_id or any(
        match.id != proposal.id
        for match in _live_matches_on_lineage(session, [head]).get(head.id, [])
    ):
        return
    expected_input = _match_input(expected)
    if expected_input is None or expected_input.counterparty_account_id is None:
        return
    bank_input = _match_input(head, expected_input.account_id)
    if (
        bank_input is None
        or bank_input.counterparty_account_id != expected_input.counterparty_account_id
        or not core_matching.compatible(expected_input, bank_input)
    ):
        return
    scored = core_matching.score(expected_input, bank_input)
    suggestions_service.on_proposal_closed(
        session,
        proposal,
        outcome=suggestions_service.STATUS_WITHDRAWN,
        actor_token_id=None,
        reason="bank_row_corrected",
    )
    proposal.posted_id = head.id
    proposal.score = scored.score
    proposal.variance = scored.variance
    if reason is not None and proposal.review_reason != "returned":
        proposal.review_reason = reason
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="match.refresh",
        entity_type="match",
        entity_id=proposal.id,
        before={"posted_id": str(original_id)},
        after={"posted_id": str(head.id), "review_reason": proposal.review_reason},
    )
    suggestions_service.upsert_match_suggestion(session, proposal)


def _match_expected(
    session: Session,
    expected: Transaction,
    *,
    claimed: set[uuid.UUID] | None = None,
) -> str | None:
    """Decide one open expected and act on it — the matcher's single
    decision, shared by the nightly pass and the re-match a transfer merge
    triggers (decision 65). A schedule's occurrence is held to its criteria
    (``_best_for_expected``); a row no schedule made fits by exact amount
    inside the entry match window (``_best_for_entry``, decision 222).
    Returns the stats key it counts toward, or None when there is nothing to
    count (no real leg, or its live match stands). ``claimed`` is the pass's
    trade-cash lineage (read here when absent)."""
    if not _real_legs(expected):
        return None
    if claimed is None:
        claimed = ledger_service.trade_cash_lineage_set(session)
    live = list(
        session.execute(
            select(Match).where(
                Match.expected_id == expected.id,
                Match.state.in_(LIVE_MATCH_STATES),
            )
        ).scalars()
    )
    automatic = appsettings.matches_on_its_own()
    scheduled = expected.schedule_id is not None
    proposal = next((m for m in live if m.state == "proposed"), None)
    correction: tuple[Match, Transaction] | None = None
    proposed_row = None
    if proposal is not None:
        original = _load_tx(session, proposal.posted_id)
        head = _transfer_correction(session, expected, original)
        if proposal.review_reason != "returned":
            proposed_row = head or original
            unfit = (
                _claim(session, expected, proposed_row) is None
                if scheduled
                else not _entry_fits_row(expected, proposed_row, appsettings.entry_match_days())
            )
            # Only a card from before decision 472 is on a row the person
            # rejected for the entry's earlier row, corrected since.
            refused = not scheduled and proposed_row.id in _rejected_rows(session, expected)
            if is_match_pair(session, expected, original) and (
                unfit or refused or (scheduled and _gives_way(session, expected, proposed_row))
            ):
                # The matcher's own card no longer matches and would not be
                # suggested (the schedule or the entry was changed, or an
                # earlier matcher suggested it), or its row meets another
                # occurrence's criteria and not its own. The expected is
                # decided afresh.
                why = (
                    "rejected_before"
                    if refused
                    else "criteria_not_met"
                    if unfit
                    else "meets_another"
                )
                if not _rescind(session, proposal, reason=why, skip_locked=True):
                    return None
                live.remove(proposal)
                head = proposed_row = None
        if head is not None:
            correction = (proposal, head)
    scored_date = expected.date
    best = (
        _best_for_expected(
            session, expected, claimed, proposed_row=proposed_row, holds_match=bool(live)
        )
        if scheduled
        else _best_for_entry(session, expected, claimed, proposed_row=proposed_row)
    )
    if best is None:
        # No row, or its best row is another open bill's (decision 214):
        # it takes nothing this pass and writes nothing. A row no schedule
        # made never stands back: another claimant makes its pair a review
        # instead (decision 222).
        if correction is not None:
            _retarget_transfer_proposal(session, expected, *correction)
        return "unmatched"
    # Certain: every criterion met and nothing competing (decision 456); for
    # a row no schedule made, the only fit both ways (decision 222). Under
    # "Recommend" (decision 186) a certain pair is proposed instead.
    certain = best.tier is core_matching.Tier.AUTO
    best_row = _load_tx(session, best.candidate_id) if scheduled and certain else None
    awaits_bank_pair = (
        best_row is not None
        and automatic
        and _awaits_scheduled_bank_pair(session, expected, best_row)
    )
    # A pending transfer and a one-sided row (decision 396) are only ever
    # proposed: whatever the join would settle on its own it takes itself
    # (``variation_receipt``), so a certain pair here is one it refused.
    held_back = (
        best_row is not None and _pending_transfer(expected) and len(_real_legs(best_row)) == 1
    )
    settle = certain and automatic and not awaits_bank_pair and not held_back
    same = next((m for m in live if m.posted_id == best.candidate_id), None)
    if correction is not None and correction[1].id == best.candidate_id:
        same = correction[0]
    refresh_ambiguity = (
        same is not None
        and same.state == "proposed"
        and same.review_reason not in ("returned", "ambiguous")
        and best.ambiguous
        and scheduled
        and _transfer_sides(expected) is not None
    )
    # The exits that decide nothing come before any lock (#824 round 6): the
    # pass holds what it locks until the whole job commits, so a lock taken
    # here and then left unused would make a person's Accept, Mark paid or
    # undone rejection on this expected wait for the job. Leaving on what was
    # read without a lock is safe: nothing is written, and the next pass
    # decides again.
    if same is not None and (
        # The pair is already live: a proposal settles once it is certain
        # (criteria changed, matching back on its own, decision 186); a pair
        # a person sent back to review, or one already confirmed, stays.
        same.state != "proposed"
        or same.review_reason == "returned"
        or (not settle and (not refresh_ambiguity or correction is not None))
    ):
        if correction is not None:
            reason = (
                "ambiguous"
                if best.ambiguous
                else "recommend"
                if certain and not automatic
                else None
            )
            _retarget_transfer_proposal(session, expected, *correction, reason=reason)
        return None
    if (
        same is None
        and live
        and (
            any(m.review_reason == "returned" for m in live)
            or (
                best.ambiguous
                and not (
                    # A row that meets every criterion is always better than
                    # one that does not, contested or not.
                    scheduled
                    and proposed_row is not None
                    and _meets(session, expected, _load_tx(session, best.candidate_id))
                    and not _meets(session, expected, proposed_row)
                )
            )
        )
    ):
        # An open proposal already exists for this expected on another bank
        # row; one live match per expected (matches_expected_live_uniq). A
        # clearly better row replaces it (decision 213): the best of this
        # pass, not ambiguous or the only one of the two that meets every
        # criterion, withdraws the matcher's proposal and is proposed or
        # settled in its place. Any other row only slightly better, or
        # contested, replaces nothing, and no row replaces a proposal a
        # person sent back to review or put back (``returned``): only a
        # person settles that (decision 142).
        if correction is not None:
            _retarget_transfer_proposal(
                session, expected, *correction, reason="ambiguous" if best.ambiguous else None
            )
        return None
    seen = {(m.id, m.state, m.posted_id) for m in live}
    # Before acting on any tier that writes, the expected row (level 1 of the
    # lock order), without waiting, and then everything read above that a
    # concurrent decision could have changed (#824 round 5): a person
    # matching this expected now holds its row, and a proposal inserted
    # beside their match would wait on the one-live-match index and then
    # abort the whole pass (or the import that re-decides it). A busy or
    # since-decided expected is left for the next pass.
    try:
        expected = _lock_open_expected(session, expected)
    except ledger_service.RowBusy:
        return None
    if not is_open(session, expected):
        return None
    relive = list(
        session.execute(
            select(Match)
            .where(Match.expected_id == expected.id, Match.state.in_(LIVE_MATCH_STATES))
            .execution_options(populate_existing=True)
        ).scalars()
    )
    if {(m.id, m.state, m.posted_id) for m in relive} != seen:
        return None
    if same is not None and refresh_ambiguity:
        try:
            lock_bank_line(session, same.posted_id, skip_locked=True)
            locked = _lock_matches(session, [same.id], state="proposed", skip_locked=True)
        except ledger_service.RowBusy:
            return None
        if locked and locked[0].review_reason not in ("returned", "ambiguous"):
            prior = locked[0].review_reason
            locked[0].review_reason = "ambiguous"
            audit.record(
                session,
                actor_token_id=None,
                action="match.refresh",
                entity_type="match",
                entity_id=same.id,
                before={"review_reason": prior},
                after={"review_reason": "ambiguous"},
            )
        return None
    if settle:
        option = _occurrence_amount_rule(session, expected)
        try:
            with balances.savepoint(session):
                _execute_match(
                    session,
                    expected=expected,
                    posted_id=best.candidate_id,
                    score=best.score,
                    variance=best.variance,
                    token=None,
                    auto=True,
                    recheck_entry_fit=not scheduled,
                    scored_occurrence=(scored_date, best.expected_amount) if scheduled else None,
                    match=same,
                    claimed=claimed,
                    auto_rule=option.mode if option is not None else None,
                )
        except _SKIPPED:
            # Another writer holds the bank row (a sale linking it, a
            # merge), its bank line settles another bill, or a void took
            # the line out since the candidates were read (decision 174):
            # the next pass decides it on what that writer commits.
            return None
        except ledger_service.LedgerError as exc:
            # A match the ledger refuses stays open and stops no other bill.
            log.warning(
                "automatic match refused",
                expected_id=str(expected.id),
                posted_id=str(best.candidate_id),
                reason=str(exc),
            )
            return None
        # At another amount than the scheduled one: what "Confirmed
        # automatically" lists (``list_rule_confirmed``).
        return "rule_confirmed" if scheduled and best.variance != 0 else "auto_matched"
    try:
        # A proposal holds the bank row too: same locks and re-check as an
        # auto-match, so it never lands on a row a sale is linking, nor on a
        # line a concurrent decision settled or a void took out (decision
        # 174) since the candidates were read.
        line = lock_bank_line(session, best.candidate_id, skip_locked=True)
        candidate = ledger_service.lock_transaction(session, best.candidate_id, skip_locked=True)
    except ledger_service.RowBusy:
        return None
    grouped = _pending_transfer(expected)
    if not is_match_pair(session, expected, candidate):
        return None
    if grouped and (
        not _is_current_correction(session, candidate.id, candidate, line)
        or (
            not scheduled
            and not _entry_fits_row(expected, candidate, appsettings.entry_match_days())
        )
        or (scheduled and expected.date != scored_date)
    ):
        return None
    if voids.voided_ids(session, line) or _live_matches_on_lineage(session, [candidate]):
        return None
    # A clearly better row replaces the matcher's proposal (decision 213):
    # withdrawn, never rejected, so its bank row is free again and no
    # rejection memory names it; under its match row's lock (level 3), so a
    # person deciding it meanwhile keeps their decision and the next pass
    # decides again. A settled pair withdraws it in ``_execute_match``.
    replaced = next((m for m in relive if m.state == "proposed"), None)
    if replaced is not None and not _rescind(
        session, replaced, reason="better_candidate", skip_locked=True
    ):
        return None
    if not certain:
        reason = core_matching.review_reason(best)
    elif not automatic:
        reason = "recommend"
    else:
        reason = None  # held back for the transfer's other side
    match = Match(
        expected_id=expected.id,
        posted_id=best.candidate_id,
        score=best.score,
        variance=best.variance,
        state="proposed",
        review_reason=reason,
        restore_expected_status="pending" if grouped else None,
    )
    session.add(match)
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="match.propose",
        entity_type="match",
        entity_id=match.id,
        after={
            "expected_id": str(expected.id),
            "posted_id": str(best.candidate_id),
            "score": best.score,
            "variance": str(best.variance),
            "review_reason": reason,
        },
    )
    events.emit(
        session,
        type_="match.proposed",
        entity_type="match",
        entity_id=match.id,
        payload={
            "expected_id": str(expected.id),
            "posted_id": str(best.candidate_id),
            "score": best.score,
            "variance": str(best.variance),
        },
    )
    # The inbox mirrors the proposal (decision 86); the matches row stays the
    # source of truth.
    suggestions_service.upsert_match_suggestion(session, match)
    return "proposed"


def outstanding_transfer_debits(
    session: Session, *, account_id: uuid.UUID, today: date_type, end: date_type
) -> list[tuple[Transaction, Decimal]]:
    """Scheduled payments matched on the receiving side only (#1804).

    The slot is settled, but the paying balance still lacks the debit. Keep
    the bank's amount only while the credit can still meet its other side.
    """
    window = timedelta(days=appsettings.transfer_window_days())
    plan = aliased(Transaction)
    credits = set(
        session.scalars(
            select(Match.posted_id)
            .join(Transaction, Transaction.id == Match.posted_id)
            .join(plan, plan.id == Match.expected_id)
            .join(Posting, Posting.transaction_id == plan.id)
            .where(
                Match.state == "confirmed",
                Transaction.date.between(today - window, today),
                plan.schedule_id.is_not(None),
                plan.entry_terms.is_(None),
                plan.date <= end,
                Posting.account_id == account_id,
                Posting.amount < 0,
            )
        )
    )
    if not credits:
        return []
    # A linked transfer or a converted row already carries both sides.
    holds = scheduled_transfer_holds(session, only=credits)
    result = []
    for hold in holds.values():
        if hold.pair_account_id != account_id or hold.match.state != "confirmed":
            continue
        credit = hold.row
        debit = -Decimal(_real_legs(credit)[0].amount)
        arrived = session.scalar(
            select(Posting.id)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.account_id == account_id,
                Posting.amount == debit,
                Transaction.status.in_(MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Transaction.date.between(credit.date - window, credit.date + window),
            )
            .limit(1)
        )
        if arrived is None:
            result.append((hold.expected, debit))
    return result


def proposed_settlements(
    session: Session, *, account_id: uuid.UUID, expected_ids: Iterable[uuid.UUID]
) -> set[uuid.UUID]:
    """The expected rows whose payment ``account_id``'s balance already holds
    through an open match proposal (decision 76): forecasting them as well
    would subtract the money twice.

    The proposal's bank row must be live (pending or posted, not superseded).
    It counts on the account it posts to, and a transfer's proposal also on
    the transfer's other account once the payment's bank row there has come
    (``_other_sides``, decision 478).

    The ``matches`` row is the source of truth — never the suggestions
    inbox: a snoozed card must not move a forecast. A rejected proposal
    settles nothing, so its expected is due again on the next read."""
    ids = list(expected_ids)
    if not ids:
        return set()
    named = {
        expected: posted
        for expected, posted in session.execute(
            select(Match.expected_id, Match.posted_id)
            .join(Transaction, Transaction.id == Match.posted_id)
            .where(
                Match.state == "proposed",
                Match.expected_id.in_(ids),
                Transaction.status.in_(MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
            )
        ).all()
    }
    occupied = receipts_claimed_elsewhere(session, set(named.values()))
    return _counted_on(
        session,
        account_id,
        {expected: posted for expected, posted in named.items() if posted not in occupied},
    )


def _counted_on(
    session: Session, account_id: uuid.UUID, named: Mapping[uuid.UUID, uuid.UUID]
) -> set[uuid.UUID]:
    """The entries of ``named`` (``{entry: the live bank row its open proposal
    names}``) whose payment is in ``account_id``'s balance."""
    if not named:
        return set()
    here = set(
        session.scalars(
            select(Posting.transaction_id).where(
                Posting.account_id == account_id, Posting.transaction_id.in_(named.values())
            )
        )
    )
    elsewhere = {entry: row for entry, row in named.items() if row not in here}
    return (named.keys() - elsewhere.keys()) | _other_sides(session, account_id, elsewhere)


def _other_sides(
    session: Session, account_id: uuid.UUID, named: Mapping[uuid.UUID, uuid.UUID]
) -> set[uuid.UUID]:
    """The entries of ``named`` whose proposal names the row on the
    transfer's other account, and whose own side on ``account_id`` has come
    too (#1681, decision 478).

    The two rows are one payment when they are a transfer candidate (DESIGN
    §5.11): exactly opposite amounts, the entry's two accounts, one currency,
    inside the transfer window or a transfer rule's. Text plays no part, as
    for a waiting side (decision 196): the entry names the accounts. A
    person's entry, a row a person, an agent or a rule filed under a category
    (decision 401), a row rejected for the entry and a row proposed for
    another one are no payment's other side.

    Several rows of one amount can fit several payments, and an entry counts
    only when its payment has a row here however they pair
    (``core.matching.surely_paired``). In doubt the plan stays: the paying
    account then shows too little money, the receiving one too much.

    A person's entry or a filed row may still be the other side of a transfer
    that is no payment, so it pairs with rows nothing proposed, but only
    where that leaves less money in the forecast. Money in does, on either
    account: a debit it may explain is not surely this payment's, and does
    not compete for this payment's credit. Money out would do the opposite,
    freeing a debit this payment needs for another one, and takes no part. For
    the same reason a debit rejected for one payment may be another's, but
    explains no other credit."""
    if not named:
        return set()
    from purser import transfers

    proposals = {
        entry: row
        for entry, row in session.execute(
            select(Match.expected_id, Match.posted_id).where(Match.state == "proposed")
        ).all()
    }
    # A correction leaves the proposal on the row it was made for.
    heads = bank_lineage.current_rows(session, {*proposals.values(), *named.values()})
    entry_of = {heads[row]: entry for entry, row in proposals.items()}
    amounts = {
        abs(Decimal(amount))
        for amount in session.scalars(
            select(Posting.amount)
            .join(Account, Account.id == Posting.account_id)
            .where(
                Posting.transaction_id.in_({heads[row] for row in named.values()}),
                Account.is_virtual.is_(False),
            )
        )
    }
    found = [
        (outgoing, incoming)
        for _, outgoing, incoming in transfers.candidate_pairs(session, amounts=amounts, band=False)
        # Two rows proposed for two entries are two payments, and a waiting
        # transfer with a proposal is already here through the row it names.
        if not (outgoing.id in entry_of and incoming.id in entry_of)
        and outgoing.id not in proposals
        and incoming.id not in proposals
    ]
    rows = {tx.id: tx for pair in found for tx in pair}
    unfit = hand_rows(session, rows.values()) | {
        tx.id
        for tx in rows.values()
        if tx.id not in entry_of and _real_leg(tx) is not None and transfers.filed(session, tx)
    }
    entries = {
        tx.id: tx
        for tx in session.scalars(
            select(Transaction)
            .options(selectinload(Transaction.postings))
            .where(id_in(Transaction.id, [entry_of[row] for row in rows.keys() & entry_of.keys()]))
        )
    }
    rejected = {
        row: _rejected_rows(session, entries[entry_of[row]])
        for row in rows.keys() & entry_of.keys()
    }
    refused = {row for rows_refused in rejected.values() for row in rows_refused}
    # Only rows of one amount compete.
    pairs: dict[Decimal, list[tuple[uuid.UUID, uuid.UUID]]] = {}
    for outgoing, incoming in found:
        if (
            outgoing.id in unfit
            or (incoming.id in unfit and outgoing.id in entry_of)
            or (outgoing.id in refused and incoming.id not in entry_of)
            or incoming.id in rejected.get(outgoing.id, ())
            or outgoing.id in rejected.get(incoming.id, ())
        ):
            continue
        leg = _real_leg(outgoing) or _real_leg(incoming)
        assert leg is not None  # one side of every candidate is a bank row
        pairs.setdefault(abs(Decimal(leg.amount)), []).append((outgoing.id, incoming.id))
    sure = {row for group in pairs.values() for row in core_matching.surely_paired(group)}
    return {
        entry
        for entry, posted in named.items()
        if heads[posted] in sure
        and any(p.account_id == account_id for p in entries[entry].postings)
    }


def run_matching(
    session: Session,
    *,
    actor_token_id: uuid.UUID | None = None,
    deferred_entry_ids: set[uuid.UUID] | None = None,
) -> dict[str, int]:
    """Decide every open expected against the bank's rows: match the certain
    pairs, propose the rest worth asking about."""
    with schedule_timing.matching_pass(session):
        return _run_matching(session, actor_token_id, deferred_entry_ids)


def _run_matching(
    session: Session,
    actor_token_id: uuid.UUID | None,
    deferred_entry_ids: set[uuid.UUID] | None,
) -> dict[str, int]:
    stats = {"auto_matched": 0, "rule_confirmed": 0, "proposed": 0, "unmatched": 0}
    # Read once for the pass: an auto-match settles a bill and changes no
    # trade's cash, so the set stays true while the pass runs (a concurrent
    # link is caught by the row lock in _execute_match).
    claimed = ledger_service.trade_cash_lineage_set(session)
    # A card whose bank line already settles a bill goes first, so its
    # expected is scored afresh in this pass (#824 round 3).
    withdraw_held_proposals(session, actor_token_id=actor_token_id)
    # A person's match the feed could not carry to a busy successor is
    # settled again before the tiers score its bill (#824 round 5).
    stats["carried"] = _settle_busy_carries(session, claimed)
    today = clock.ledger_today()
    for expected in _expected_transactions(session):
        schedule = (
            session.get(Schedule, expected.schedule_id)
            if deferred_entry_ids is not None
            and due_entries.is_plan(expected)
            and expected.date <= today
            else None
        )
        before_entry = (
            schedule is not None
            and schedule.status == "active"
            and not schedule.timing_varies
            and schedule.autopost_policy == "auto_post"
        )
        outcome = _match_expected(session, expected, claimed=claimed)
        if outcome is not None:
            stats[outcome] += 1
        elif deferred_entry_ids is not None and before_entry:
            # A skipped write leaves no new Match for promotion to see.
            deferred_entry_ids.add(expected.id)
    # Cards for every open proposal (the backfill, and held legs whose window
    # passed) and none for a proposal that is gone (decision 86).
    suggestions_service.sync_match_suggestions(session, actor_token_id=actor_token_id)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="matching.run",
        entity_type="system",
        after=dict(stats),
    )
    return stats


def settle_counted_entries(session: Session, account_ids: Collection[uuid.UUID]) -> None:
    """Match the entries the balance of ``account_ids`` already counts (manual
    transactions and entered bills on one account) with the bank rows an
    import brought. For the accounts whose reported balance is compared with
    their whole register (decision 469): an entry and the lender's row for it
    must be one transaction before the comparison, or the adjustment would
    cover the pair and matching them afterwards would leave the register off
    until the next report."""
    if not account_ids:
        return
    entries = session.scalars(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            Posting.account_id.in_(account_ids),
            Transaction.status == "pending",
            due_entries.open_clause(),
            bank_lineage.own_bank_leg_clause(),
        )
        .order_by(Transaction.date, Transaction.id)
    ).all()
    claimed = ledger_service.trade_cash_lineage_set(session) if entries else set()
    for entry in entries:
        _match_expected(session, entry, claimed=claimed)


def _refuse_voided_line(session: Session, posted: Transaction, line: Collection[uuid.UUID]) -> None:
    """Refuse to settle a bill with any row of a voided bank line: ``line``
    is the correction chain ``lock_bank_line`` locked, and a void's record
    names its first row, so a row in the middle of the chain is caught too.
    ``RowChanged``: a void that landed after an automatic pass read its
    candidates skips the row rather than abort the pass."""
    if voids.voided_ids(session, line):
        raise ledger_service.RowChanged(
            f"transaction {posted.id} is voided and matches nothing; restore it first if it "
            "is this bill's payment"
        )


def withdraw_held_proposals(session: Session, *, actor_token_id: uuid.UUID | None) -> int:
    """Withdraw every open proposal whose bank line a confirmed match already
    settles (on another row of its correction chain): it can never be
    confirmed, and its card would wait for a person to reject it. An earlier
    matcher could leave one (#824 round 3). Also every open proposal whose
    bank row is void (#824 round 6): a void row settles nothing, and the
    writer that voided it withdraws the proposal under its row lock, except
    when an automatic pass met that row held (``_carry_settlements`` with
    ``skip_busy``) and its holder then rolled back — the expected would get
    no new proposal and drop out of the late count. Also every open
    proposal whose entry is no longer open (#1646): pausing or ending a
    schedule, or moving its dates, voids the planned entry, and nobody can
    answer its card. Returns how many it withdrew."""
    proposals = list(
        session.execute(
            select(Match).where(Match.state == "proposed").order_by(Match.created_at, Match.id)
        ).scalars()
    )
    if not proposals:
        return 0
    rows = {
        tx.id: tx
        for tx in session.execute(
            select(Transaction).where(Transaction.id.in_({m.posted_id for m in proposals}))
        ).scalars()
    }
    entries = session.scalars(
        select(Transaction)
        .options(selectinload(Transaction.postings).selectinload(Posting.account))
        .where(Transaction.id.in_({m.expected_id for m in proposals}))
    )
    still_open = {tx.id for tx in _open_rows(session, entries)}
    on_line = _live_matches_on_lineage(session, list(rows.values()))
    occupied = receipts_claimed_elsewhere(session, rows.keys())
    stale_transfers = {
        match.id for match, _, eligible in pending_transfer_proposals(session) if not eligible
    }
    withdrawn = 0
    for proposal in proposals:
        bank_row = rows.get(proposal.posted_id)
        if bank_row is not None and bank_row.status == "void":
            reason = "bank_row_void"
        elif (
            proposal.posted_id in occupied
            or _other_confirmed(on_line.get(proposal.posted_id, []), proposal) is not None
        ):
            reason = "line_settled"
        elif proposal.id in stale_transfers:
            reason = "transfer_no_longer_matches"
        elif proposal.expected_id not in still_open:
            reason = "entry_not_open"
        else:
            continue
        if _rescind(
            session, proposal, reason=reason, actor_token_id=actor_token_id, skip_locked=True
        ):
            withdrawn += 1
    return withdrawn


def lock_bank_line(
    session: Session, row_id: uuid.UUID, *, skip_locked: bool = False
) -> set[uuid.UUID]:
    """Lock every row of ``row_id``'s correction chain (``FOR NO KEY
    UPDATE``) before a match decision reads the chain's matches, and return
    the chain as it stands once locked (#824 round 4).

    One bank line settles one bill (§5), and the chain's rows are what the
    line is: two requests matching two rows of one chain must not both read
    "no confirmed match here" under READ COMMITTED. Every match decision
    (``_execute_match``, a proposal, a carry to a posted successor) takes
    this lock first, so they serialize per bank line.

    The order is fixed: the chain's root first, then the other rows by id.
    The root is the one row every view of the chain contains (a correction
    adds replacements, it never changes the root), so two deciders whose
    reads of the chain differ — one read it before a correction committed —
    still meet on the root before either holds anything else of it: no
    lock-order cycle between them. Corrections, merges and conversions lock
    only the rows they change (``ledger.lock_rows``), a row of some chain:
    one of them and a match decision on that row serialize, one waiting for
    the other, and a correction then takes the balance watermark — so a
    cycle can close only through the watermark, when a writer holding it
    waits for a row (the LOCK ORDER at the head of this module says who may
    and what happens then). The chain is re-read after the root is held: a
    correction of the head needs the head's lock, so once every row is held
    the chain cannot grow, and a replacement written between the two reads
    is locked with the rest.

    ``skip_locked`` is the automatic passes' mode: they never wait (they may
    hold the balance watermark) and raise ``RowBusy`` when another writer
    holds any row of the chain."""
    root = bank_lineage.correction_roots(session, [row_id])[row_id]
    _lock_rows_in_order(session, [root], skip_locked=skip_locked)
    chain = bank_lineage.correction_chains(session, [row_id])[row_id]
    _lock_rows_in_order(session, sorted(chain - {root}), skip_locked=skip_locked)
    return chain


def _lock_rows_in_order(session: Session, ids: list[uuid.UUID], *, skip_locked: bool) -> None:
    """``FOR NO KEY UPDATE`` on ``ids`` in the given order, one row at a time
    so the order holds (a single ``IN`` query locks in scan order)."""
    for row_id in ids:
        locked = session.execute(
            select(Transaction.id)
            .where(Transaction.id == row_id)
            .with_for_update(key_share=True, skip_locked=skip_locked)
        ).scalar_one_or_none()
        if locked is None and skip_locked:
            raise ledger_service.RowBusy(f"transaction {row_id} is held by another writer")


def _lock_matches(
    session: Session,
    match_ids: Collection[uuid.UUID],
    *,
    state: str,
    skip_locked: bool = False,
) -> list[Match]:
    """Lock these match rows (``FOR UPDATE``, by id: level 3 of the lock
    order) and return those still in ``state``, read afresh (#824 rounds 4
    and 5). A match another session decided since it was read is left as
    that session left it: deciding it again on the stale read would
    overwrite the first decision. Waiting, the lock re-reads the row once
    the other session commits. ``skip_locked`` (the automatic passes)
    raises ``RowBusy`` instead of waiting."""
    ids = sorted(set(match_ids))
    if not ids:
        return []
    rows = list(
        session.execute(
            select(Match)
            .where(Match.id.in_(ids))
            .order_by(Match.id)
            .with_for_update(skip_locked=skip_locked)
            .execution_options(populate_existing=True)
        ).scalars()
    )
    if skip_locked and len(rows) < len(ids):
        raise ledger_service.RowBusy("a match row is held by another writer")
    return [m for m in rows if m.state == state]


def _lock_proposals(
    session: Session, match_ids: Collection[uuid.UUID], *, skip_locked: bool = False
) -> list[Match]:
    """``_lock_matches`` for proposals: withdrawing a proposal another
    session confirmed meanwhile would overwrite a confirmed match with
    ``rejected``, leaving its bill void and settled by nothing."""
    return _lock_matches(session, match_ids, state="proposed", skip_locked=skip_locked)


def lock_entry_account(session: Session, entry: Transaction, *, skip_locked: bool = False) -> None:
    """Take the feed's account lock before a counted entry and its receipt."""
    sides = _transfer_sides(entry)
    if sides is not None and (_pending_transfer(entry) or due_entries.is_plan(entry)):
        accounts = {leg.account_id for leg in sides[1:]}
        if len(locks.lock_accounts(session, accounts, skip_locked=skip_locked)) != len(accounts):
            raise ledger_service.RowBusy("this account is busy; try matching again")
        return
    leg = _real_leg(entry)
    if leg is None or (
        entry.status != "pending"
        and due_entries.dated_status_of(session, entry, core.Status.EXPECTED, entry.date)
        != core.Status.PENDING
    ):
        return
    from purser import splits

    accounts = splits.destination_ids(session, entry, [], include_own=True)
    if len(locks.lock_accounts(session, accounts, skip_locked=skip_locked)) != len(accounts):
        raise ledger_service.RowBusy("this account is busy; try matching again")


@dataclass(frozen=True)
class DifferenceChoice:
    """Where a person or an agent puts one match's difference (decision 493):
    ``category`` is an id or a path; ``keep`` makes it the schedule's from now
    on."""

    category: str
    keep: bool = False


def difference_choice(category: str | None, keep: bool) -> DifferenceChoice | None:
    """What a request says about the difference; None when it names no category."""
    if category is None or not category.strip():
        if keep:
            raise LedgerError("keep_for_schedule needs difference_category")
        return None
    return DifferenceChoice(category.strip(), keep)


def can_choose_difference(placement: "Placement | None") -> bool:
    """Whether the difference of a previewed match can go to a category
    someone names: there is one, on lines that can all be written."""
    return placement is not None and placement.difference != 0 and not placement.broken


def _chosen_difference(
    session: Session, expected: Transaction, posted: Transaction, choice: DifferenceChoice
) -> Account:
    """The category of ``choice``, checked against what confirming would make
    of the pair now. The caller holds the rows, and the schedule to keep it."""
    from purser import replacement, schedule_lines, splits

    ((_, placement),) = replacement.preview(
        session,
        [(expected, posted)],
        described=splits.describe_lines_many(
            session, [expected] if expected.split_account_id is not None else []
        ),
    )
    own = splits.own_leg(posted)
    if not can_choose_difference(placement) or own is None:
        raise LedgerError(
            "difference_category names where a split's difference goes; this match has no"
            " difference to place on split lines"
        )
    category = schedule_lines.difference_category(session, choice.category, own.account)
    if choice.keep:
        schedule = session.get(Schedule, expected.schedule_id) if expected.schedule_id else None
        if not schedule_lines.can_keep(schedule):
            raise LedgerError(
                "keep_for_schedule needs a schedule with split lines and occurrences to come"
            )
    return category


def previewed_difference(session: Session, match: Match, category: str) -> Account:
    """The category a preview of the proposal ``match`` names for its
    difference, refused as confirming with it would be."""
    return _chosen_difference(
        session,
        _load_tx(session, match.expected_id),
        _load_tx(session, match.posted_id),
        DifferenceChoice(category),
    )


def _execute_match(
    session: Session,
    *,
    expected: Transaction,
    posted_id: uuid.UUID,
    score: float,
    variance: Decimal,
    token: ApiToken | None,
    auto: bool,
    recheck_entry_fit: bool = False,
    scored_occurrence: tuple[date_type, Decimal] | None = None,
    match: Match | None = None,
    via_suggestion: uuid.UUID | None = None,
    claimed: set[uuid.UUID] | None = None,
    auto_rule: str | None = None,
    difference: DifferenceChoice | None = None,
    difference_account_id: uuid.UUID | None = None,
) -> Match:
    """Expected superseded (void + link), posted is truth, variance recorded.

    ``token`` is whoever decided the match — a confirmed proposal or a manual
    match — and ``None`` the matcher's own auto-confirm. ``auto_rule`` names
    the schedule rule that confirmed it (decision 142), recorded on the match
    so "Confirmed automatically" can list it. ``difference`` is where the
    decider puts the difference; ``difference_account_id`` one decided earlier
    on this pair, settled again."""
    decided_by = token.id if token is not None else None
    proposal_posted_id = match.posted_id if match is not None else None
    if expected.id == posted_id:
        raise LedgerError("a transaction cannot match itself")
    lock_entry_account(session, expected, skip_locked=auto)
    keep = difference is not None and difference.keep
    if (
        (keep or due_entries.is_plan(expected))
        and expected.schedule_id is not None
        and due_entries.lock_schedule(session, expected.schedule_id, skip_locked=auto) is None
    ):
        raise ledger_service.RowBusy("the schedule is held by another writer")
    expected = ledger_service.lock_transaction(session, expected.id, skip_locked=auto)
    # Validate LIVE state — a match decided against rows that have since
    # moved on (voided originals, replayed confirms) is stale, not actionable.
    if not is_open(session, expected):
        raise LedgerError(f"expected transaction is {expected.status}; match is stale")
    # The bank row is locked before the checks, so a sale linking it as its
    # cash and this match exclude each other — and with it every row of its
    # correction chain, so two matches on one bank line serialize (#824
    # round 4; lock order: the expected, then the chain, then match rows).
    # The matcher's own auto-match (``auto``) never waits: it skips a row
    # another writer holds (RowBusy).
    # A void of the line takes the same lock (``voids.void``), so the two
    # exclude each other whichever row of the line each names.
    line = lock_bank_line(session, posted_id, skip_locked=auto)
    posted = ledger_service.lock_transaction(session, posted_id, skip_locked=auto)
    if scored_occurrence is not None and (
        expected.date != scored_occurrence[0]
        or not _is_current_correction(session, posted_id, posted, line)
    ):
        raise ledger_service.RowChanged("the scored occurrence or bank revision changed")
    grouped_match = _pending_transfer(expected)
    if match is not None and match.restore_expected_status == "pending" and not grouped_match:
        raise ledger_service.RowChanged("the pending transfer no longer takes a match")
    current = posted
    if scored_occurrence is None and (grouped_match or len(line) > 1):
        head_id = bank_lineage.current_rows(session, [posted_id])[posted_id]
        if head_id != posted_id:
            if head_id not in line:
                raise ledger_service.RowChanged("the bank transfer moved to another row")
            current = ledger_service.lock_transaction(session, head_id, skip_locked=auto)
            if grouped_match:
                posted, posted_id = current, current.id
            elif current.status == "void" and current.superseded_by is not None:
                raise ledger_service.RowChanged(
                    "the bank transaction has already joined another transfer"
                )
    if posted.status not in MATCHABLE_STATUSES:
        raise LedgerError(f"posted transaction is {posted.status}; match is stale")
    if posted.id in due_entries.waiting_for_bank(session, [posted]):
        raise LedgerError("the selected transaction is waiting for its bank transaction")
    # Sale cash never settles a bill (decision 103): not Purser's own trade
    # row, not the bank row a trade linked, whichever path decided the match.
    ledger_service.refuse_trade_cash_lineage(session, posted, what="match a bill", claimed=claimed)
    # A voided bank line settles nothing (decision 174), whichever path
    # decided it and whichever row of the line it names.
    _refuse_voided_line(session, posted, line)
    fits = (
        is_match_pair(session, expected, current)
        if match is None
        else proposal_is_actionable(session, match, expected, current)
    )
    if not fits:
        raise ledger_service.RowChanged(
            "the bank transaction no longer fits or already matches an entry"
        )
    if recheck_entry_fit:
        # The ordinary scoring pass can precede a correction to the bank
        # amount. The locked line's current row decides whether it still fits.
        current = posted
        if len(line) > 1:
            head = bank_lineage.current_rows(session, [posted.id])[posted.id]
            if head != posted.id:
                current = ledger_service.lock_transaction(session, head, skip_locked=auto)
        if not _entry_fits_row(expected, current, appsettings.entry_match_days()):
            raise ledger_service.RowChanged("the bank transaction no longer fits the entry")
    if scored_occurrence is not None and _awaits_scheduled_bank_pair(session, expected, posted):
        raise ledger_service.RowChanged("the transfer is waiting for its bank backing")
    shared = {p.account_id for p in _real_legs(expected)} & {
        p.account_id for p in _real_legs(posted)
    }
    compatible = []
    for account_id in shared:
        ei, pi = _match_input(expected, account_id), _match_input(posted, account_id)
        if (
            ei is not None
            and pi is not None
            and ei.amount * pi.amount > 0
            and ei.currency == pi.currency
            and not (
                ei.counterparty_account_id is not None
                and pi.counterparty_account_id is not None
                and ei.counterparty_account_id != pi.counterparty_account_id
            )
        ):
            compatible.append((ei, pi))
    if scored_occurrence is not None:
        _, scored_amount = scored_occurrence
        if not any(
            ei.amount == scored_amount and pi.amount == scored_amount + variance
            for ei, pi in compatible
        ):
            raise ledger_service.RowChanged("the scored amount changed")
    if not compatible:
        due_entries.refuse_unsized(expected)
        raise LedgerError(
            "match requires the same account, currency, direction and compatible counterparty"
        )
    if grouped_match and not auto:
        ei, pi = min(compatible, key=lambda pair: pair[0].amount)
        current_score = core_matching.score(ei, pi)
        score, variance = current_score.score, current_score.variance
    # The proposal being confirmed is still one: another session may have
    # withdrawn or decided it since the caller read it.
    if match is not None:
        if not _lock_proposals(session, [match.id], skip_locked=auto):
            raise LedgerError(f"match is {match.state}, not proposed; it was decided since")
        if match.posted_id != proposal_posted_id:
            raise MatchDecided("the proposed bank transaction changed. Read the proposal again.")
        if posted.id != match.posted_id and not _is_current_correction(
            session, match.posted_id, posted, line
        ):
            raise ledger_service.RowChanged("the proposed bank line has moved on")
    # One bank line settles one bill (§5, #824 round 3): a correction leaves a
    # match on the row it was decided on, so every row of the correction
    # chain — the original and each replacement — carries the same line. Read
    # with the chain locked, so it sees every match a concurrent decision on
    # the line committed.
    on_line = _live_matches_on_lineage(session, [posted]).get(posted.id, [])
    held = _other_confirmed(on_line, match)
    if held is not None and held.posted_id == posted.id:
        raise BankLineHeld("posted transaction already has a live match")
    if held is not None:
        raise BankLineHeld(
            "this bank transaction was corrected, and another version of it is already "
            f"matched to expected {held.expected_id}"
        )
    if expected.schedule_id is not None:
        occurrences.ensure(session, expected)
    estimate_probe = _estimate_probe(session, expected)

    # Rescind competing proposals on either side before this match goes live —
    # the partial unique indexes allow one live match per expected/posted row.
    # A proposal on another row of the bank line's chain is a sibling too.
    line_proposals = [m.id for m in on_line if m.state == "proposed"]
    sibling_conditions = [
        Match.state == "proposed",
        or_(
            Match.expected_id == expected.id,
            Match.posted_id == posted_id,
            Match.id.in_(line_proposals),
        ),
    ]
    if match is not None:
        sibling_conditions.append(Match.id != match.id)
    # Withdrawn only while still proposed, under the row lock (#824 round 4).
    siblings = _lock_proposals(
        session,
        list(session.execute(select(Match.id).where(*sibling_conditions)).scalars()),
        skip_locked=auto,
    )
    now = clock.ledger_now()
    if siblings:
        for sibling in siblings:
            sibling.state = "rejected"
            sibling.decided_by = decided_by
            sibling.decided_at = now
        session.flush()
        audit.record(
            session,
            actor_token_id=decided_by,
            action="match.rescind",
            entity_type="match",
            after={
                "expected_id": str(expected.id),
                "posted_id": str(posted_id),
                "rescinded_match_ids": [str(s.id) for s in siblings],
            },
        )
        for sibling in siblings:
            suggestions_service.on_proposal_closed(
                session,
                sibling,
                outcome=suggestions_service.STATUS_WITHDRAWN,
                actor_token_id=decided_by,
                reason="sibling_confirmed",
            )

    if match is None:
        match = Match(
            expected_id=expected.id,
            posted_id=posted_id,
            score=score,
            variance=variance,
            state="confirmed",
            decided_by=decided_by,
            decided_at=now,
            auto_rule=auto_rule,
        )
        session.add(match)
    else:
        match.state = "confirmed"
        match.decided_by = decided_by
        match.decided_at = now
        match.auto_rule = auto_rule
        # A rule confirming an older proposal records what it confirmed.
        match.score = score
        match.variance = variance
        # A proposal confirmed: its card is accepted by whoever confirmed it,
        # unless that card is the very one being decided (decision 86).
        suggestions_service.on_proposal_closed(
            session,
            match,
            outcome=(
                suggestions_service.STATUS_ACCEPTED
                if token is not None
                else suggestions_service.STATUS_WITHDRAWN
            ),
            actor_token_id=decided_by,
            reason="confirmed",
            via_suggestion=via_suggestion,
        )
        match.posted_id = posted_id
    if difference is not None:
        category = _chosen_difference(session, expected, posted, difference)
        difference_account_id = category.id
    match.difference_account_id = difference_account_id
    was_counted = expected.status == "pending"
    if _pending_transfer(expected):
        match.restore_expected_status = expected.status
    session.flush()
    audit.record(
        session,
        actor_token_id=decided_by,
        action="match.confirm",
        entity_type="match",
        entity_id=match.id,
        before=(
            {"posted_id": str(proposal_posted_id)}
            if proposal_posted_id is not None and proposal_posted_id != posted_id
            else None
        ),
        after={
            "expected_id": str(expected.id),
            "posted_id": str(posted_id),
            "score": score,
            "variance": str(variance),
            "auto": auto,
            **({"rule": auto_rule} if auto_rule is not None else {}),
            **(
                {
                    "difference_category_id": str(difference_account_id),
                    "kept_for_schedule": keep,
                }
                if difference is not None
                else {}
            ),
        },
    )
    events.emit(
        session,
        type_="match.confirmed",
        entity_type="match",
        entity_id=match.id,
        payload={
            "auto": auto,
            "variance": str(variance),
            "score": score,
            **({"rule": auto_rule} if auto_rule is not None else {}),
        },
    )
    # A flat hand entry or schedule occurrence names this transaction's category: the
    # bank row takes it unless a person chose its category (decisions 177, 189). The match
    # stays on this row, a correction's original when it is posted.
    from purser import replacement

    replacement.take(session, entry=expected, bank_row=posted, match=match)
    replacement.release_source_merges(session, expected)
    if keep:
        from purser import schedule_lines

        schedule_lines.keep_difference(
            session,
            session.get_one(Schedule, expected.schedule_id),
            session.get_one(Account, difference_account_id),
            token=token,
        )
    # A "split like last time?" card on the bank row is withdrawn: the match
    # decides what the row becomes (#1486, decision 412).
    from purser import splits

    splits.withdraw_for_match(
        session,
        posted_id,
        match_id=match.id,
        expected_id=expected.id,
        actor_token_id=decided_by,
    )
    expected.status = "void"
    expected.superseded_by = posted_id
    session.flush()
    if expected.schedule_id is not None:
        # The matched slot stays filled (occurrence_date kept); the schedule's
        # next_due moves to the next live instance (#231).
        from purser import schedules as schedules_service

        schedules_service.touch_instance(session, expected, pin=False, payment=True)
    if was_counted:
        balances.mark_dirty(session, expected.date)
    expected_input = _match_input(expected)  # payer's view for a two-leg expected
    if expected_input is not None and core_matching.exceeds_variance_threshold(
        expected_input.amount, variance
    ):
        ratio = core_matching.variance_ratio(expected_input.amount, variance)
        events.emit(
            session,
            type_="variance.threshold",
            entity_type="match",
            entity_id=match.id,
            payload={
                "expected_amount": str(expected_input.amount),
                "variance": str(variance),
                "ratio": str(ratio),
            },
        )
    _emit_price_change(session, estimate_probe, match=match)
    return match


def get_match(session: Session, match_id: uuid.UUID) -> Match:
    match = session.get(Match, match_id)
    if match is None:
        raise NotFoundError(f"match {match_id} not found")
    return match


def confirm_match(
    session: Session,
    *,
    match_id: uuid.UUID,
    token: ApiToken,
    via_suggestion: uuid.UUID | None = None,
    difference: DifferenceChoice | None = None,
) -> Match:
    """Confirm a proposal. ``via_suggestion`` is the inbox card deciding it,
    which closes itself; any other path accepts the card here."""
    if not security.can_write(token.scopes):
        raise LedgerError("confirming a match requires write scope")
    match = get_match(session, match_id)
    if match.state != "proposed":
        raise LedgerError(f"match is {match.state}, not proposed")
    expected = _load_tx(session, match.expected_id)
    return _execute_match(
        session,
        expected=expected,
        posted_id=match.posted_id,
        score=match.score,
        variance=Decimal(match.variance) if match.variance is not None else Decimal(0),
        token=token,
        auto=False,
        match=match,
        via_suggestion=via_suggestion,
        difference=difference,
    )


@dataclass(frozen=True)
class CompetingProposal:
    suggestion: Suggestion
    match: Match
    expected: Transaction
    posted: Transaction


def _competing_proposals(session: Session, account_id: uuid.UUID) -> list[CompetingProposal]:
    cards = {
        card.fingerprint: card
        for card in session.scalars(
            select(Suggestion).where(
                Suggestion.kind == suggestions_service.KIND_MATCH,
                Suggestion.status == suggestions_service.STATUS_OPEN,
                Suggestion.subject_account_id == account_id,
                or_(
                    Suggestion.snooze_until.is_(None),
                    Suggestion.snooze_until <= clock.ledger_today(),
                ),
            )
        )
    }
    if not cards:
        return []
    proposals = []
    for match in session.scalars(
        select(Match)
        .join(Posting, Posting.transaction_id == Match.expected_id)
        .where(
            Match.state == "proposed",
            Match.review_reason == "ambiguous",
            Posting.account_id == account_id,
        )
        .execution_options(populate_existing=True)
    ).unique():
        loaded = suggestions_service._match_rows(session, match)
        if loaded is None:
            continue
        expected, posted = loaded
        if (
            expected.schedule_id is None
            or len(_real_legs(expected)) != 1
            or len(_real_legs(posted)) != 1
            or not suggestions_service._actionable(session, match, expected, posted)
            or _claim(session, expected, posted) is None
        ):
            continue
        card = cards.get(suggestions_service.match_fingerprint(expected, posted.id))
        if card is None:
            continue
        draft = suggestions_service.MatchDraft.model_validate(card.draft)
        entry, bank = _shared_perspective(expected, posted)
        if (
            draft.expected_id == entry.id
            and draft.expected_date == entry.date
            and draft.expected_amount == entry.amount
            and draft.posted_id == bank.id
            and draft.posted_date == bank.date
            and draft.posted_amount == bank.amount
        ):
            proposals.append(CompetingProposal(card, match, expected, posted))
    return proposals


def _can_swap_receipt(
    session: Session, planned: CompetingProposal, bank: CompetingProposal
) -> bool:
    return (
        planned.expected.schedule_id != bank.expected.schedule_id
        and _claim(session, planned.expected, bank.posted) is not None
        and bank.posted.id not in _rejected_rows(session, planned.expected)
    )


def competing_proposal(
    session: Session, suggestion_id: uuid.UUID
) -> tuple[CompetingProposal, CompetingProposal] | None:
    card = suggestions_service.get_suggestion(session, suggestion_id)
    return competing_proposals(session, [card]).get(suggestion_id)


def competing_proposals(
    session: Session, cards: Sequence[Suggestion]
) -> dict[uuid.UUID, tuple[CompetingProposal, CompetingProposal]]:
    """Read each account's proposals once for the suggestions on this page."""
    by_account: dict[uuid.UUID, list[CompetingProposal]] = {}
    result: dict[uuid.UUID, tuple[CompetingProposal, CompetingProposal]] = {}
    for card in cards:
        account_id = card.subject_account_id
        if (
            card.kind != suggestions_service.KIND_MATCH
            or card.status != suggestions_service.STATUS_OPEN
            or account_id is None
        ):
            continue
        if account_id not in by_account:
            by_account[account_id] = _competing_proposals(session, account_id)
        pair = _competing_pair(session, card.id, by_account[account_id])
        if pair is not None:
            result[card.id] = pair
    return result


def _competing_pair(
    session: Session, suggestion_id: uuid.UUID, proposals: Sequence[CompetingProposal]
) -> tuple[CompetingProposal, CompetingProposal] | None:
    source = next((p for p in proposals if p.suggestion.id == suggestion_id), None)
    if source is None:
        return None
    contenders = [
        p
        for p in proposals
        if _can_swap_receipt(session, source, p) or _can_swap_receipt(session, p, source)
    ]
    if len(contenders) != 1:
        return None
    [other] = contenders
    if not (
        _can_swap_receipt(session, source, other) and _can_swap_receipt(session, other, source)
    ):
        return None
    if any(
        p is not source
        and (_can_swap_receipt(session, other, p) or _can_swap_receipt(session, p, other))
        for p in proposals
    ):
        return None
    return source, other


def _lock_competing_matches(session: Session, matches: Sequence[Match], *, state: str) -> None:
    # Take both pairs' transaction locks before either changes the ledger.
    # Fail fast against a concurrent single-pair decision or feed update.
    entries = [_load_tx(session, m.expected_id) for m in matches]
    for entry in sorted(entries, key=lambda row: row.id):
        lock_entry_account(session, entry, skip_locked=True)
    for schedule_id in sorted({row.schedule_id for row in entries if row.schedule_id is not None}):
        if due_entries.lock_schedule(session, schedule_id, skip_locked=True) is None:
            raise ledger_service.RowBusy("a schedule is busy; try matching again")
    _lock_rows_in_order(session, sorted(row.id for row in entries), skip_locked=True)
    identities = [(m.expected_id, m.posted_id) for m in matches]
    for posted_id in sorted({posted for _, posted in identities}):
        lock_bank_line(session, posted_id, skip_locked=True)
    if len(_lock_matches(session, [m.id for m in matches], state=state, skip_locked=True)) != 2:
        raise MatchDecided("one of the matches has already been decided")
    if identities != [(m.expected_id, m.posted_id) for m in matches]:
        raise MatchDecided("a transaction in the match changed; refresh and review it again")
    # The rows might have changed while the locks were being acquired.
    session.expire_all()


def confirm_proposals(
    session: Session,
    *,
    suggestion_ids: tuple[uuid.UUID, uuid.UUID],
    match_ids: tuple[uuid.UUID, uuid.UUID],
    swapped: bool,
    token: ApiToken,
) -> list[Match]:
    if not security.can_write(token.scopes):
        raise LedgerError("confirming matches requires write scope")
    with session.begin_nested():
        original = [get_match(session, mid) for mid in match_ids]
        _lock_competing_matches(session, original, state="proposed")
        pair = competing_proposal(session, suggestion_ids[0])
        if pair is None or [(p.suggestion.id, p.match.id) for p in pair] != list(
            zip(suggestion_ids, match_ids, strict=True)
        ):
            raise MatchDecided("the competing proposals changed; refresh and review them again")
        chosen = original
        if swapped:
            for match in original:
                _rescind(session, match, reason="swap_proposals", actor_token_id=token.id)
            chosen = [
                propose_pair(
                    session,
                    expected=planned.expected,
                    posted=bank.posted,
                    reason="returned",
                    actor_token_id=token.id,
                    via="swap_proposals",
                )
                for planned, bank in (pair, pair[::-1])
            ]
        confirmed = [confirm_match(session, match_id=m.id, token=token) for m in chosen]
        first, second = sorted(m.id for m in confirmed)
        audit.record(
            session,
            actor_token_id=token.id,
            action="match.confirm_pair",
            entity_type="match",
            entity_id=first,
            after={"other_match_id": str(second), "swapped": swapped},
        )
    return confirmed


def undo_proposals(
    session: Session, *, match_ids: tuple[uuid.UUID, uuid.UUID], token: ApiToken
) -> None:
    if not security.can_write(token.scopes):
        raise LedgerError("undoing matches requires write scope")
    first, second = sorted(match_ids)
    marker = session.scalar(
        select(AuditLog).where(AuditLog.action == "match.confirm_pair", AuditLog.entity_id == first)
    )
    if marker is None or (marker.before_after or {}).get("after", {}).get("other_match_id") != str(
        second
    ):
        raise LedgerError("the matches were not confirmed together")
    with session.begin_nested():
        matches = [get_match(session, mid) for mid in (first, second)]
        _lock_competing_matches(session, matches, state="confirmed")
        for match in matches:
            return_to_review(session, match_id=match.id, token=token)


def reject_match(
    session: Session,
    *,
    match_id: uuid.UUID,
    token: ApiToken | None,
    via_suggestion: uuid.UUID | None = None,
) -> Match:
    """``token=None`` is the system actor (the guarded retired-rows purge
    clears a doomed row's proposals this way, #284); scope gating applies to
    token-bearing callers only — ``unlink_transfer``'s convention.

    A token's rejection is durable: its card becomes ``rejected`` (created
    so when the proposal had none), and the matcher never proposes that
    pair again (decision 86). The purge's is a withdrawal."""
    if token is not None and not security.can_write(token.scopes):
        raise LedgerError("rejecting a match requires write scope")
    match = get_match(session, match_id)
    if match.state != "proposed":
        raise LedgerError(f"match is {match.state}, not proposed")
    # Under the match row's lock (#824 round 5): a confirm that is running
    # now holds it, and its match must not be overwritten with ``rejected``
    # — its bill would be void and settled by nothing.
    if not _lock_proposals(session, [match.id]):
        raise MatchDecided(f"match is {match.state}, not proposed: it was decided since")
    match.state = "rejected"
    match.decided_by = token.id if token else None
    match.decided_at = clock.ledger_now()
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="match.reject",
        entity_type="match",
        entity_id=match.id,
        after={"expected_id": str(match.expected_id), "posted_id": str(match.posted_id)},
    )
    suggestions_service.on_proposal_closed(
        session,
        match,
        outcome=(
            suggestions_service.STATUS_REJECTED
            if token is not None
            else suggestions_service.STATUS_WITHDRAWN
        ),
        actor_token_id=token.id if token else None,
        reason="rejected" if token is not None else "purged",
        via_suggestion=via_suggestion,
    )
    return match


def manual_match(
    session: Session,
    *,
    expected_id: uuid.UUID,
    posted_id: uuid.UUID,
    token: ApiToken,
    difference: DifferenceChoice | None = None,
) -> Match:
    if not security.can_write(token.scopes):
        raise LedgerError("matching requires write scope")
    expected = _load_tx(session, expected_id)
    posted = _load_tx(session, posted_id)
    if not is_open(session, expected):
        raise LedgerError("the entry is no longer open")
    if posted.status not in MATCHABLE_STATUSES:
        raise LedgerError("candidate must be pending or posted")
    live = session.execute(
        select(Match).where(Match.posted_id == posted.id, Match.state.in_(LIVE_MATCH_STATES))
    ).scalar_one_or_none()
    if live is not None and live.state == "proposed" and live.expected_id == expected.id:
        # The matcher already proposed this very pair: marking it paid is
        # confirming that proposal (decision 76) — an agent has no other way
        # to decide one, and the proposal itself holds the bank row.
        return _execute_match(
            session,
            expected=expected,
            posted_id=posted.id,
            score=live.score,
            variance=Decimal(live.variance) if live.variance is not None else Decimal(0),
            token=token,
            auto=False,
            match=live,
            difference=difference,
        )
    if live is not None and live.state == "proposed":
        raise LedgerError(
            "posted transaction already has a live match: it is proposed for expected "
            f"{live.expected_id}; decide that proposal first"
        )
    if live is not None:
        raise LedgerError("posted transaction already has a live match")
    # View both rows through an account they share (#232): a two-leg expected
    # settles against a merged transfer or against the bank row on either side.
    shared = {p.account_id for p in _real_legs(expected)} & {
        p.account_id for p in _real_legs(posted)
    }
    if not shared:
        raise LedgerError("the two transactions share no real account")
    perspective = min(shared, key=str)
    e_input, p_input = _match_input(expected, perspective), _match_input(posted, perspective)
    if e_input is None or p_input is None:
        raise LedgerError("both transactions need a real-account leg")
    scored = core_matching.score(e_input, p_input)
    match = _execute_match(
        session,
        expected=expected,
        posted_id=posted.id,
        score=scored.score,
        variance=p_input.amount - e_input.amount,
        token=token,
        auto=False,
        difference=difference,
    )
    _forget_rejection(session, expected, posted, actor_token_id=token.id)
    return match


def unmatch(
    session: Session,
    *,
    match_id: uuid.UUID,
    token: ApiToken | None,
    restore_category: bool = True,
) -> Transaction:
    """Undo a confirmed match. Void is terminal, so the superseded expected is
    not resurrected — a fresh expected clone is created with lineage. The undo
    rejects the pair: a pass never makes or proposes it again for that entry,
    while another bank row still may match (``_rejected_rows``). Every other
    release (a void, an unlink, a sweep) rejects nothing, and keeps the
    rejections there were.

    ``token=None`` is the system actor (the guarded retired-rows purge hands a
    doomed row's settled bill back this way, #284); scope gating applies to
    token-bearing callers only."""
    if token is not None and not security.can_write(token.scopes):
        raise LedgerError("unmatching requires write scope")
    match = get_match(session, match_id)
    if match.state != "confirmed":
        raise LedgerError(f"match is {match.state}, not confirmed")
    if restore_category:
        # The bank line before the match row (the lock order), and before it
        # the accounts a schedule's split books to: giving the row its
        # category back writes to them (decision 189).
        from purser import schedule_lines

        schedule_lines.lock_for_release(session, match)
        from purser import replacement

        replacement.refuse_linked_conversion(session, match)
    clone = release_settlement(
        session,
        match=match,
        actor_token_id=token.id if token is not None else None,
        restore_category=restore_category,
    )
    if token is not None:
        suggestions_service.on_proposal_closed(
            session,
            match,
            outcome=suggestions_service.STATUS_REJECTED,
            actor_token_id=token.id,
            reason="unmatched",
        )
    return clone


def reopened_status(session: Session, match: Match, expected: Transaction) -> str:
    return match.restore_expected_status or str(
        due_entries.dated_status_of(session, expected, core.Status.EXPECTED, expected.date)
    )


def release_settlement(
    session: Session,
    *,
    match: Match,
    actor_token_id: uuid.UUID | None,
    reason: str | None = None,
    keep_pin: bool = False,
    restore_category: bool = True,
) -> Transaction:
    """The body of ``unmatch``: reject a confirmed match and re-open its
    expected as a fresh clone in the same slot. Also what unlinking a
    merge-created transfer does to the settlement it carried (decision 65):
    a voided transfer settles nothing, so the instance is due again.
    ``actor_token_id=None`` is the system actor; scope is the caller's.
    ``keep_pin`` carries the instance's pin onto the clone: the feed taking a
    pending back (decision 69) re-opens the instance exactly as the user left
    it, so an override survives the next estimate refresh — and so does a
    recorded card statement (decision 80), copied onto the clone.
    ``restore_category`` gives the bank row back the category it had before
    the match (decisions 189 and 248, ``replacement.undo``); the
    retired-rows purge, which deletes the row, turns it off.

    The match row is locked first and read afresh (#824 round 5): of two
    requests undoing one match (a double-click, an unmatch beside a send
    back to review) the second waits and is refused with ``MatchDecided``,
    so the bill is opened once."""
    if not _lock_matches(session, [match.id], state="confirmed"):
        raise MatchDecided(f"match is {match.state}, not confirmed: it was undone since")
    old_expected = _load_tx(session, match.expected_id)
    if not _real_legs(old_expected):
        raise LedgerError("original expected has no real leg")
    if old_expected.entry_terms is not None or match.restore_expected_status == "pending":
        from purser import replacement

        replacement.require_open_reopened_entry(session, old_expected)
    estimate_probe = _estimate_probe(session, old_expected)

    if old_expected.schedule_id is not None:
        occurrences.remember(session, old_expected, reason="unmatch", actor=actor_token_id)

    match.state = "rejected"
    match.decided_by = actor_token_id
    match.decided_at = clock.ledger_now()

    # A hand entry's copy keeps the entry's origin and author, so it is still
    # a hand entry (#824): tagged, listed, waited for and settled as one.
    by_hand = hand_entries.entered_by_hand(old_expected)
    clone = Transaction(
        stable_id=old_expected.stable_id,
        reopened_from_id=old_expected.id,
        date=old_expected.date,
        payee_id=old_expected.payee_id,
        description=old_expected.description,
        status=reopened_status(session, match, old_expected),
        origin=old_expected.origin if by_hand or match.restore_expected_status else "system",
        schedule_id=old_expected.schedule_id,
        entry_terms=old_expected.entry_terms,
        split_account_id=old_expected.split_account_id,
        split_line_date=old_expected.split_line_date,
        # The clone re-fills the same rule slot (#231): materialization must
        # not create a second instance for it.
        occurrence_date=old_expected.occurrence_date,
        schedule_pinned_at=old_expected.schedule_pinned_at
        if keep_pin
        or match.restore_expected_status
        or old_expected.split_account_id is not None
        or (
            old_expected.schedule_id is not None
            and _varying_schedule(session, old_expected.schedule_id)
        )
        else None,
        created_by=old_expected.created_by
        if by_hand or match.restore_expected_status
        else actor_token_id,
        # ... and the day it was first entered, which the late rule reads
        # (#824 rounds 3 and 4): an entry recorded ahead stays late, and one
        # entered after the fact waits from when it was entered, not from the
        # unmatch. Its own created_at stays its real creation time: the
        # search text cache finds new rows by it (decision 135).
        entered_on=hand_entries.entered_on(old_expected) if by_hand else None,
        remind_on=old_expected.remind_on if match.restore_expected_status else None,
        change_note=old_expected.change_note,
    )
    session.add(clone)
    session.flush()
    for p in old_expected.postings:
        session.add(
            Posting(
                transaction_id=clone.id,
                account_id=p.account_id,
                amount=p.amount,
                currency=p.currency,
                memo=p.memo,
                takes_difference=p.takes_difference,
                tag_links=[PostingTag(tag_id=link.tag_id) for link in p.tag_links],
            )
        )
    statement = session.get(InstanceStatement, occurrences.evidence_id(session, old_expected))
    if statement is not None:
        session.add(
            InstanceStatement(
                transaction_id=clone.id,
                statement_balance=statement.statement_balance,
                minimum_due=statement.minimum_due,
                statement_date=statement.statement_date,
                source=statement.source,
                recorded_by=statement.recorded_by,
                recorded_at=statement.recorded_at,
            )
        )
    session.flush()
    if clone.schedule_id is not None:
        occurrences.clone(session, old_expected, clone)
    if clone.schedule_id is not None:
        from purser import schedules as schedules_service

        schedules_service.touch_instance(session, clone, pin=False)
    # The bank row gets back the category it had before the match (decision 189),
    # unless the caller is deleting the row (``restore_category=False``).
    if restore_category:
        from purser import clearing, lineage, memos, replacement, splits, tags

        matched = session.get(
            Transaction, lineage.current_rows(session, [match.posted_id])[match.posted_id]
        )
        lines = (
            splits.describe_lines(session, matched)
            if matched is not None and matched.split_account_id is not None
            else []
        )
        replacement.undo(session, match=match, actor_token_id=actor_token_id, reopened=clone)

        # A memo the match carried onto the bank row goes back (decision
        # 413), after the undo's row locks: the memo row is the last lock.
        head = session.get(
            Transaction, lineage.current_rows(session, [match.posted_id])[match.posted_id]
        )
        if head is not None:
            memos.give_back(
                session,
                stable_id=head.stable_id,
                token_id=actor_token_id,
                reason={"match_id": str(match.id)},
            )
            tags.give_back(
                session, tx=head, token_id=actor_token_id, reason={"match_id": str(match.id)}
            )
            if lines and head.split_account_id is None:
                # The entry's lines went back to it, with the tags they have now.
                # One that is off the bank row itself stays on the entry's line.
                keep = tags.off_whole(session, head)
                splits.take_line_tags(session, clone, lines, token_id=actor_token_id, keep=keep)
            clearing.part_marks(session, survivor=head, part=clone, token_id=actor_token_id)
    if clone.status == "pending":
        balances.mark_dirty(session, clone.date)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="match.unmatch",
        entity_type="match",
        entity_id=match.id,
        before={"expected_id": str(old_expected.id), "posted_id": str(match.posted_id)},
        after={
            "recreated_expected_id": str(clone.id),
            # The copy carries the expected on: lifted into the row's plain
            # ``replacement_id``, it lets a history walk from the copy back
            # to the entry it re-opens (#981).
            "replacement_id": str(clone.id),
            **({"reason": reason} if reason is not None else {}),
        },
    )
    _emit_price_change(session, estimate_probe, match=match)
    return clone


# ---------------------------------------------------------------------------
# Amount matches and sending a decision back to review (#705, decisions 142, 186)
# ---------------------------------------------------------------------------

# "Confirmed automatically" looks back this far by default.
RULE_CONFIRMED_DAYS = 7


def apply_criteria(session: Session, schedule: Schedule) -> int:
    """Decide the schedule's planned occurrences with a waiting proposal
    again when a person changes its payee or its matching criteria: the
    matcher's own decision, run at once rather than at the next pass. A
    proposal the criteria no longer support is withdrawn, one that now meets
    them all is matched (never under "Recommend", decision 186). Returns how
    many it matched."""
    # As a matching pass does (#824 rounds 3 and 4): a proposal whose bank
    # line a confirmed match already settles goes first, so its expected is
    # decided afresh instead of waiting on a card that can never be accepted.
    withdraw_held_proposals(session, actor_token_id=None)
    proposed = select(Match.expected_id).where(Match.state == "proposed")
    expecteds = list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(
                Transaction.schedule_id == schedule.id,
                Transaction.status == "expected",
                Transaction.superseded_by.is_(None),
                Transaction.id.in_(proposed),
            )
            .order_by(Transaction.date, Transaction.id)
        ).scalars()
    )
    if not expecteds:
        return 0
    claimed = ledger_service.trade_cash_lineage_set(session)
    outcomes = [_match_expected(session, expected, claimed=claimed) for expected in expecteds]
    return outcomes.count("rule_confirmed") + outcomes.count("auto_matched")


def match_label(expected: Transaction, other_account: Account | None = None) -> str:
    """Who an expected row is for, as the review card and "Confirmed
    automatically" name it (#705): its payee, else a transfer's other
    account, else its description."""
    if expected.payee is not None and expected.payee.name:
        return expected.payee.name
    if other_account is not None:
        return other_account.name
    return expected.description or ""


def _shared_perspective(
    expected: Transaction, posted: Transaction
) -> tuple[core_matching.MatchInput, core_matching.MatchInput]:
    """Both rows seen through an account they share (#232), as ``match``
    views them: the expected's payer leg first."""
    shared = {p.account_id for p in _real_legs(expected)} & {
        p.account_id for p in _real_legs(posted)
    }
    if not shared:
        raise LedgerError("the two transactions share no real account")
    leg = min(
        (p for p in _real_legs(expected) if p.account_id in shared),
        key=lambda p: (Decimal(p.amount), str(p.account_id)),
    )
    e_input, p_input = _match_input(expected, leg.account_id), _match_input(posted, leg.account_id)
    if e_input is None or p_input is None:
        raise LedgerError("both transactions need a real-account leg")
    return e_input, p_input


def propose_pair(
    session: Session,
    *,
    expected: Transaction,
    posted: Transaction,
    reason: str,
    actor_token_id: uuid.UUID | None,
    via: str,
    skip_locked: bool = False,
) -> Match:
    """Put a pair (back) in front of a person: a proposal that holds the bank
    row like any other, mirrored by its card (decision 86). ``reason`` is the
    proposal's ``review_reason``; ``via`` is what asked for it, audited.
    ``skip_locked`` is an automatic caller's (a returned pair following its
    bank row, decision 220), which may hold later levels of the lock order:
    it never waits and raises ``RowBusy`` for a row another writer holds."""
    if reason not in core_matching.REVIEW_REASONS:
        raise ValueError(f"unknown review reason {reason}")
    # A proposal holds both rows like any match decision (#824 rounds 4 and
    # 5): the expected, then the bank line, are locked first and everything
    # below is read after them — so a card never reopens on a line another
    # version of this bank row already settles (its accept could only be
    # refused), and two requests putting one pair back (two undone
    # rejections) meet on the locks: the second is refused here (422)
    # instead of failing on the one-live-match index (a 500).
    expected = ledger_service.lock_transaction(session, expected.id, skip_locked=skip_locked)
    line = lock_bank_line(session, posted.id, skip_locked=skip_locked)
    posted = ledger_service.lock_transaction(session, posted.id, skip_locked=skip_locked)
    if not is_match_pair(session, expected, posted):
        raise LedgerError("the scheduled transaction is no longer open")
    if posted.status not in MATCHABLE_STATUSES or posted.superseded_by is not None:
        raise LedgerError("the bank transaction has moved on")
    live = session.scalar(
        select(Match.id)
        .where(
            Match.state.in_(LIVE_MATCH_STATES),
            or_(Match.expected_id == expected.id, Match.posted_id == posted.id),
        )
        .limit(1)
    )
    if live is not None:
        raise LedgerError(
            "the scheduled or the bank transaction has another match since; decide that one first"
        )
    e_input, p_input = _shared_perspective(expected, posted)
    # A proposal settles its expected in the forecast (decision 76), so a
    # voided line is never proposed (decision 174).
    _refuse_voided_line(session, posted, line)
    held = _other_confirmed(_live_matches_on_lineage(session, [posted]).get(posted.id, []))
    if held is not None:
        raise BankLineHeld(
            "this bank transaction was corrected, and another version of it is already "
            f"matched to expected {held.expected_id}"
        )
    if actor_token_id is not None:
        # A person's: a rejected pair's card could not open again otherwise.
        _forget_rejection(session, expected, posted, actor_token_id=actor_token_id)
    scored = core_matching.score(e_input, p_input)
    match = Match(
        expected_id=expected.id,
        posted_id=posted.id,
        score=scored.score,
        variance=p_input.amount - e_input.amount,
        state="proposed",
        review_reason=reason,
        restore_expected_status="pending" if _pending_transfer(expected) else None,
    )
    session.add(match)
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="match.propose",
        entity_type="match",
        entity_id=match.id,
        after={
            "expected_id": str(expected.id),
            "posted_id": str(posted.id),
            "score": match.score,
            "variance": str(match.variance),
            "review_reason": reason,
            "via": via,
        },
    )
    events.emit(
        session,
        type_="match.proposed",
        entity_type="match",
        entity_id=match.id,
        payload={
            "expected_id": str(expected.id),
            "posted_id": str(posted.id),
            "score": match.score,
            "variance": str(match.variance),
        },
    )
    suggestions_service.upsert_match_suggestion(session, match, actor_token_id=actor_token_id)
    return match


def return_to_review(session: Session, *, match_id: uuid.UUID, token: ApiToken) -> Match:
    """Undo a confirmed match into a question (#705): the settlement is
    released (a fresh expected in the same slot, as ``unmatch``) and the same
    pair is proposed on it with ``review_reason = returned``, so its card is
    open again. The matcher never settles a returned pair on its own, and
    an earlier rejection of the pair is forgotten. Write scope."""
    if not security.can_write(token.scopes):
        raise LedgerError("sending a match back to review requires write scope")
    match = get_match(session, match_id)
    if match.state != "confirmed":
        raise LedgerError(f"match is {match.state}, not confirmed")
    # The bank line before the match row (the lock order): the proposal
    # below needs the line, and taking it after the match row would close a
    # cycle with the feed voiding this bank row, which holds the line and
    # waits for the match row (#824 round 5). The bank row is read under it;
    # a schedule's split's accounts come first (decision 189).
    from purser import schedule_lines

    schedule_lines.lock_for_release(session, match)
    from purser import replacement

    replacement.refuse_linked_conversion(session, match)
    posted = ledger_service.lock_transaction(session, match.posted_id)
    if posted.status not in MATCHABLE_STATUSES or posted.superseded_by is not None:
        raise LedgerError(
            "the bank transaction has moved on since; unmatch it in the register instead"
        )
    clone = release_settlement(
        session, match=match, actor_token_id=token.id, reason="returned_to_review"
    )
    session.flush()
    return propose_pair(
        session,
        expected=_load_tx(session, clone.id),
        posted=posted,
        reason="returned",
        actor_token_id=token.id,
        via="returned_to_review",
    )


def _propose_returned_again(
    session: Session, match: Match, replacement: Transaction, *, via: str
) -> None:
    """A pair a person sent back to review follows its bank row (decision
    220): the ``returned`` proposal ``match`` was just withdrawn because its
    row was replaced (a pending's posted successor, the transfer it merged
    into), and the same bill is proposed on ``replacement`` with
    ``returned``, as the system's carry (``via`` the withdrawal's reason),
    so only a person settles it (decision 142). The caller may hold the old
    row's bank line, its match row and the balance watermark, so the
    expected and then the replacement's line are taken without waiting
    (``RowBusy``). When the replacement cannot hold the proposal (busy,
    held by another live match, no longer live or sharing no account with
    the bill, the bill no longer open) nothing is written and the next pass
    decides the bill as any bill."""
    try:
        expected = _load_tx(session, match.expected_id)
        if _pending_transfer(expected):
            head_id = bank_lineage.current_rows(session, [replacement.id])[replacement.id]
            replacement = _load_tx(session, head_id)
        propose_pair(
            session,
            expected=expected,
            posted=replacement,
            reason="returned",
            actor_token_id=None,
            via=via,
            skip_locked=True,
        )
    except LedgerError:
        return


def _matched_at_another_amount() -> ColumnElement[bool]:
    return and_(Match.auto_rule.is_not(None), Match.variance != 0)


def list_rule_confirmed(
    session: Session, *, days: int = RULE_CONFIRMED_DAYS, account_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """The scheduled transactions matched on their own at another amount in
    the last ``days`` days, newest first (#705): what was scheduled against
    what the bank posted, from the schedule account's side, so a person can
    see each difference and send one back to review. Only matches still
    confirmed."""
    since = clock.ledger_now() - timedelta(days=days)
    matches = list(
        session.execute(
            select(Match)
            .where(
                Match.state == "confirmed",
                _matched_at_another_amount(),
                Match.decided_at >= since,
            )
            .order_by(Match.decided_at.desc(), Match.id)
        ).scalars()
    )
    items: list[dict[str, Any]] = []
    for match in matches:
        expected = _load_tx(session, match.expected_id)
        posted = _load_tx(session, match.posted_id)
        schedule = session.get(Schedule, expected.schedule_id) if expected.schedule_id else None
        if schedule is None:
            continue
        e_leg = next((p for p in expected.postings if p.account_id == schedule.account_id), None)
        p_leg = next((p for p in posted.postings if p.account_id == schedule.account_id), None)
        if e_leg is None or p_leg is None:
            continue
        if account_id is not None and account_id not in {
            p.account_id for p in _real_legs(expected)
        }:
            continue
        other = next(
            (p.account for p in _real_legs(expected) if p.account_id != schedule.account_id),
            None,
        )
        items.append(
            {
                "match_id": match.id,
                "schedule_id": schedule.id,
                "label": match_label(expected, other),
                "account_id": schedule.account_id,
                "account_name": e_leg.account.name,
                "expected_date": expected.date,
                "expected_amount": Decimal(e_leg.amount),
                "posted_date": posted.date,
                "posted_amount": Decimal(p_leg.amount),
                "posted_description": posted.description,
                "variance": Decimal(p_leg.amount) - Decimal(e_leg.amount),
                "rule": match.auto_rule,
                "decided_at": match.decided_at,
            }
        )
    return items


def rule_confirmed_count(
    session: Session, *, days: int = RULE_CONFIRMED_DAYS, account_id: uuid.UUID | None = None
) -> int:
    """How many rows ``list_rule_confirmed`` lists, in one count query (#750):
    the same matches (matched on their own in the last ``days`` days, whose
    expected row's schedule still exists and whose expected and bank rows
    both post to the schedule's account), on ``account_id`` when given. The
    needs-attention summary backs a number on every page, so it counts here
    instead of loading each match's rows; tests pin the two to agree."""
    since = clock.ledger_now() - timedelta(days=days)
    expected, posted = aliased(Transaction), aliased(Transaction)

    def leg_on(tx: Any, account: Any) -> ColumnElement[bool]:
        return (
            select(Posting.id)
            .where(Posting.transaction_id == tx.id, Posting.account_id == account)
            .exists()
        )

    stmt = (
        select(func.count(Match.id))
        .join(expected, expected.id == Match.expected_id)
        .join(posted, posted.id == Match.posted_id)
        .join(Schedule, Schedule.id == expected.schedule_id)
        .where(
            Match.state == "confirmed",
            _matched_at_another_amount(),
            Match.decided_at >= since,
            leg_on(expected, Schedule.account_id),
            leg_on(posted, Schedule.account_id),
        )
    )
    if account_id is not None:
        real_leg = (
            select(Posting.id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                Posting.transaction_id == expected.id,
                Posting.account_id == account_id,
                Account.is_virtual.is_(False),
            )
            .exists()
        )
        stmt = stmt.where(real_leg)
    return int(session.scalar(stmt) or 0)


# ---------------------------------------------------------------------------
# Feed lifecycle: a live match whose pending bank row the feed voids (#273)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveMatch:
    """A live match on a bank row, captured BEFORE the feed voids that row:
    the estimate probe has to see the schedule's actuals as they were."""

    match: Match
    probe: tuple[Schedule, Decimal] | None


def live_match_on(session: Session, tx: Transaction) -> LiveMatch | None:
    """The proposed or confirmed match naming ``tx`` as its bank row, if any
    (``matches_posted_live_uniq`` allows at most one)."""
    match = session.execute(
        select(Match).where(Match.posted_id == tx.id, Match.state.in_(LIVE_MATCH_STATES))
    ).scalar_one_or_none()
    if match is None:
        return None
    probe = None
    if match.state == "confirmed":
        expected = session.get(Transaction, match.expected_id)
        if expected is not None:
            probe = _estimate_probe(session, expected)
    return LiveMatch(match=match, probe=probe)


def settle_voided_pending(
    session: Session,
    live: LiveMatch,
    *,
    successor: Transaction | None,
    actor_token_id: uuid.UUID | None = None,
    reason: str | None = None,
) -> str:
    """The pending row ``live`` names was just voided — by the feed, or by
    hand through ``transition_status`` (DESIGN §4/§5, decision 69). A void
    row settles nothing, so the match must not stay on it; the settlement
    follows the bank line as it does into a merge (decision 65):

    - a **confirmed** match moves to the posted ``successor`` when no other
      confirmed match holds it (``matches.posted_id`` and the expected's
      ``superseded_by``, audited ``match.carry``; a proposal sitting on the
      successor yields and its expected is matched again at once);
    - a **proposal** is rescinded (``match.rescind``) — and, when the pending
      posted, its expected is matched again at once against what the bank
      really posted, except a pair a person sent back to review
      (``returned``), which is proposed again on the successor as it was
      (decision 220);
    - otherwise the confirmed match is released through
      ``release_settlement`` (``match.unmatch`` with the reason): the
      instance is due again in its slot, pin kept, and the next matching pass
      can settle it against whatever the bank really posted.

    The feed acts as the system actor with its own reasons. A manual void
    has no successor and passes the voiding token as ``actor_token_id`` and
    ``reason="pending_voided"`` (#343): the proposal is rescinded by that
    actor and not re-decided, the confirmed match released by that actor —
    pin kept, since the person decided about the bank row, not the instance.
    Returns the outcome (carried | rescinded | released)."""
    match = live.match
    if match.state == "proposed":
        # Withdrawn only while still proposed: a person who rejected it
        # meanwhile (under the match row's lock) already closed it.
        withdrawn = _rescind(
            session,
            match,
            reason=reason or ("pending_posted" if successor else "pending_vanished"),
            actor_token_id=actor_token_id,
        )
        if not withdrawn:
            return "undone"
        if successor is not None and match.review_reason == "returned":
            _propose_returned_again(session, match, successor, via="pending_posted")
        elif successor is not None:
            _match_expected(session, _load_tx(session, match.expected_id))
        return "rescinded"
    # Sale cash never settles a bill (decision 103): a successor a securities
    # trade holds as its cash (or its corrected original) takes no carry, and
    # the bill is released, pin kept, to be settled by what really pays it.
    trade_cash = successor is not None and ledger_service.is_trade_cash_lineage(session, successor)
    not_carried = None
    if successor is not None and not trade_cash:
        not_carried = _carry_to_successor(session, match, successor)
        if not_carried is None:
            from purser import schedules as service

            tx = _load_tx(session, match.expected_id)
            if tx.schedule_id is not None and _varying_schedule(session, tx.schedule_id):
                service.touch_instance(session, tx, pin=False, payment=True)
            _emit_price_change(session, live.probe, match=match)
            return "carried"
        if not_carried == "undone":
            return "undone"
    if reason is None:
        if successor is None:
            reason = "pending_vanished"
        elif trade_cash:
            reason = "successor_trade_cash"
        else:
            reason = not_carried
    try:
        release_settlement(
            session,
            match=match,
            actor_token_id=actor_token_id,
            reason=reason,
            keep_pin=True,
        )
    except MatchDecided:
        # A person undid it meanwhile (under the match row's lock): the bill
        # is open again already, and nothing is left on the void row.
        return "undone"
    return "released"


def estimate_probes_on(session: Session, *txs: Transaction) -> list[LiveMatch]:
    """Before ``txs`` change: one probe per estimated schedule whose estimate
    reads one of them (#330), each with a confirmed match that leads there,
    for ``emit_estimate_changes`` to compare across the change.

    ``matched_actuals`` follows each confirmed match's bank row to its
    lineage head, so the matches that read a row are those whose bank row is
    that row or a row it superseded — a merge leaves a flat bill's match on
    the voided original (decision 65). Only ``superseded_by`` leads into a
    row that can still change status; a correction chain ends at a posted
    replacement. Each candidate's head is confirmed with the walk the
    estimate itself uses. Several rows are probed together when one change
    moves them all — a transfer absorb flips the transfer and supersedes the
    bank row into it (#343). Two matches of one schedule count it once, so a
    change emits once per schedule."""
    from purser import schedules as schedules_service

    ids = {tx.id for tx in txs}
    lineage = frontier = set(ids)
    for _ in range(schedules_service.CHAIN_MAX_HOPS):
        frontier = (
            set(
                session.execute(
                    select(Transaction.id).where(Transaction.superseded_by.in_(frontier))
                ).scalars()
            )
            - lineage
        )
        if not frontier:
            break
        lineage = lineage | frontier
    matches = list(
        session.execute(
            select(Match)
            .where(Match.state == "confirmed", Match.posted_id.in_(lineage))
            .order_by(Match.created_at, Match.id)
        ).scalars()
    )
    if not matches:
        return []
    heads = schedules_service.chain_heads(session, [m.posted_id for m in matches])
    probes: dict[uuid.UUID, LiveMatch] = {}
    for match in matches:
        if heads[match.posted_id] not in ids:
            continue
        expected = _load_tx(session, match.expected_id)
        if expected.schedule_id is None or expected.schedule_id in probes:
            continue
        probe = _estimate_probe(session, expected)
        if probe is not None:
            probes[expected.schedule_id] = LiveMatch(match=match, probe=probe)
    return list(probes.values())


def emit_estimate_changes(session: Session, probes: list[LiveMatch]) -> None:
    """After the change: ``recurring.price_changed`` for each probed schedule
    whose estimate moved (#330)."""
    for live in probes:
        _emit_price_change(session, live.probe, match=live.match)


def _carry_to_successor(session: Session, match: Match, successor: Transaction) -> str | None:
    """Move a confirmed ``match`` from its voided pending to the pending's
    posted ``successor``, unless a confirmed match already holds that row
    (it settles another expected; this one is released instead). Variance is
    kept: a successor carries the pending's exact amount on the same account
    (the reconciler pairs on amount), so the perspective leg is unchanged.

    Returns None when it carried, else why not: ``successor_busy`` (another
    writer holds the successor's line; the feed never waits for it, so the
    match is released and the next pass settles the bill against the
    successor, ``_settle_busy_carries``), ``successor_matched`` (another
    confirmed match holds the line) or ``undone`` (a person undid the match
    meanwhile: nothing to carry)."""
    # The successor's whole correction chain, as every match decision reads
    # it (#824 round 3): the categorize pass may have corrected it already.
    # Locked first, as every match decision locks it (#824 round 4), then the
    # match row (the lock order), read afresh (#824 round 5).
    from purser import replacement

    expected = _load_tx(session, match.expected_id)
    if replacement.unfed_side(expected) is not None:
        # The carry may make the successor a transfer to the account with no
        # feed (#1299): its accounts first (level 0), without waiting, as the
        # feed may hold later levels already.
        accounts = {p.account_id for p in _real_legs(expected)}
        if len(locks.lock_accounts(session, accounts, skip_locked=True)) != len(accounts):
            return "successor_busy"
    try:
        lock_bank_line(session, successor.id, skip_locked=True)
    except ledger_service.RowBusy:
        return "successor_busy"
    if not _lock_matches(session, [match.id], state="confirmed"):
        return "undone"
    expected = _load_tx(session, match.expected_id)
    grouped_receiver = match.restore_expected_status == "pending"
    if grouped_receiver:
        head_id = bank_lineage.current_rows(session, [successor.id])[successor.id]
        successor = _load_tx(session, head_id)
        if not _same_transfer_accounts(expected, successor):
            return "successor_is_not_the_transfer"
    if successor.id not in available_receipt_ids(
        session, [successor], bank_transfers_only=grouped_receiver
    ):
        return "successor_is_not_the_transfer"
    on_line = _live_matches_on_lineage(session, [successor]).get(successor.id, [])
    if _other_confirmed(on_line, match) is not None:
        return "successor_matched"
    displaced = []
    for holder in on_line:  # a proposal yields to a decided match
        if holder.state == "proposed" and _rescind(session, holder, reason="successor_claimed"):
            displaced.append(_load_tx(session, holder.expected_id))
    previous_receipt = session.get(Transaction, match.posted_id)
    before = str(match.posted_id)
    match.posted_id = successor.id
    expected.superseded_by = successor.id
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="match.carry",
        entity_type="match",
        entity_id=match.id,
        before={"posted_id": before},
        after={
            "posted_id": str(successor.id),
            "expected_id": str(expected.id),
            "reason": "pending_posted",
        },
    )
    # The settlement follows the bank line, and so does a hand entry's
    # category (decision 177): the bank posts a pending row as a new row,
    # which arrives without the category the pending took.
    from purser import replacement

    replacement.take(
        session, entry=expected, bank_row=successor, match=match, previous_receipt=previous_receipt
    )
    for expected_row in displaced:
        _match_expected(session, expected_row)
    return None


def _settle_busy_carries(session: Session, claimed: set[uuid.UUID]) -> int:
    """Settle again what a carry left because the successor was busy (#824
    round 5). The feed voiding a matched pending never waits for the posted
    successor's line, so when another writer held it the confirmed match was
    released (``match.unmatch``, reason ``successor_busy``) and its bill
    opened again as a clone. That match was a decision, not a question: the
    next pass settles the clone against the successor as the carry would
    have, whatever the pair scores, unless something was decided about
    either since (the clone has a match of its own, or is no longer open; the
    successor's line settles another bill: ``BankLineHeld``). A pair that
    cannot be settled is left to the ordinary tiers.

    Found from the matches table — a rejected match on a void pending that
    has a successor, whose expected still points at that pending — and the
    release's audit entry, which names the reason and the clone (the audit
    is already read this way for a hand entry's category, decision 177)."""
    from purser.models import AuditLog

    pending = aliased(Transaction)
    old = aliased(Transaction)
    chosen: dict[uuid.UUID, uuid.UUID | None] = {}
    released: dict[uuid.UUID, uuid.UUID] = {}
    for match_id, successor_id, difference_id in session.execute(
        select(Match.id, pending.superseded_by, Match.difference_account_id)
        .join(pending, pending.id == Match.posted_id)
        .join(old, old.id == Match.expected_id)
        .where(
            Match.state == "rejected",
            pending.status == "void",
            pending.superseded_by.is_not(None),
            old.superseded_by == Match.posted_id,
        )
    ).all():
        if successor_id is not None:
            released[match_id] = successor_id
            chosen[match_id] = difference_id
    if not released:
        return 0
    owed: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID | None]] = []
    for entry in session.execute(
        select(AuditLog)
        .where(AuditLog.action == "match.unmatch", AuditLog.entity_id.in_(released))
        .order_by(*audit.latest_first())
    ).scalars():
        after = (entry.before_after or {}).get("after") or {}
        clone_id = after.get("recreated_expected_id")
        if after.get("reason") == "successor_busy" and clone_id and entry.entity_id:
            owed.append(
                (uuid.UUID(str(clone_id)), released[entry.entity_id], chosen[entry.entity_id])
            )
    settled = 0
    for clone_id, successor_id, difference_id in owed:
        clone = session.get(Transaction, clone_id)
        if (
            clone is None
            or not is_open(session, clone)
            or session.scalar(select(Match.id).where(Match.expected_id == clone_id).limit(1))
        ):
            continue
        successor = _load_tx(session, successor_id)
        if _pending_transfer(clone):
            head_id = bank_lineage.current_rows(session, [successor.id])[successor.id]
            successor = _load_tx(session, head_id)
        try:
            e_input, p_input = _shared_perspective(clone, successor)
            _execute_match(
                session,
                expected=clone,
                posted_id=successor_id,
                score=core_matching.score(e_input, p_input).score,
                variance=p_input.amount - e_input.amount,
                token=None,
                auto=True,
                claimed=claimed,
                difference_account_id=difference_id,
            )
        except LedgerError:
            # Busy again, held by another bill, moved on (merged, sold):
            # the ordinary tiers decide it.
            continue
        settled += 1
    return settled


def _rescind(
    session: Session,
    match: Match,
    *,
    reason: str,
    actor_token_id: uuid.UUID | None = None,
    skip_locked: bool = False,
) -> bool:
    """Withdraw a proposal whose bank row moved on — the system actor, or the
    token that voided the row by hand (#343). Only while it is still
    proposed (#824 round 4): a match another session confirmed or withdrew
    since ``match`` was read keeps its state, and nothing is recorded.
    ``skip_locked`` (an automatic sweep) leaves a row another writer holds
    for a later pass. Returns whether it withdrew the proposal."""
    try:
        if not _lock_proposals(session, [match.id], skip_locked=skip_locked):
            return False
    except ledger_service.RowBusy:
        return False
    match.state = "rejected"
    match.decided_by = actor_token_id
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="match.rescind",
        entity_type="match",
        entity_id=match.id,
        after={
            "expected_id": str(match.expected_id),
            "posted_id": str(match.posted_id),
            "rescinded_match_ids": [str(match.id)],
            "reason": reason,
        },
    )
    suggestions_service.on_proposal_closed(
        session,
        match,
        outcome=suggestions_service.STATUS_WITHDRAWN,
        actor_token_id=actor_token_id,
        reason=reason,
    )
    return True


def rescind_expected_proposals(
    session: Session,
    expected_id: uuid.UUID,
    *,
    actor_token_id: uuid.UUID | None,
    reason: str = "expected_voided",
    pending_transfer: bool = False,
) -> None:
    """Release proposed bank rows when their receiver leaves the match path."""
    stmt = select(Match).where(Match.expected_id == expected_id, Match.state == "proposed")
    if pending_transfer:
        stmt = stmt.where(Match.restore_expected_status == "pending")
    for match in session.scalars(stmt):
        _rescind(session, match, reason=reason, actor_token_id=actor_token_id)


# ---------------------------------------------------------------------------
# Unmatched reporting (both directions, with aging)
# ---------------------------------------------------------------------------


def listed_leg(session: Session, tx: Transaction) -> Posting | None:
    """The leg an expected row is listed on (the unmatched report's account,
    the late-bills count's): its schedule's account leg, else the real leg
    with the lowest amount (the payer's side of a transfer)."""
    schedule = session.get(Schedule, tx.schedule_id) if tx.schedule_id else None
    legs = _real_legs(tx)
    return next(
        (p for p in legs if schedule and p.account_id == schedule.account_id),
        min(legs, key=lambda p: Decimal(p.amount)) if legs else None,
    )


def _proposed_pairs(
    session: Session, rows: Collection[Transaction]
) -> dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID]]:
    """``{open row: (bank row, match)}`` of the open proposals that can still
    be confirmed (at most one per open row, matches_expected_live_uniq):
    ``match`` on exactly that pair confirms the proposal (decision 76), so
    the unmatched report names it."""
    if not rows:
        return {}
    stale = (
        {match.id for match, _, eligible in pending_transfer_proposals(session) if not eligible}
        if any(_pending_transfer(tx) for tx in rows)
        else set()
    )
    proposals = session.execute(
        select(Match.expected_id, Match.posted_id, Match.id).where(
            Match.state == "proposed",
            Match.expected_id.in_([tx.id for tx in rows]),
        )
    ).all()
    occupied = receipts_claimed_elsewhere(session, {posted_id for _, posted_id, _ in proposals})
    return {
        expected_id: (posted_id, match_id)
        for expected_id, posted_id, match_id in proposals
        if match_id not in stale and posted_id not in occupied
    }


def list_unmatched(
    session: Session, *, direction: str, as_of: date_type | None = None
) -> list[dict[str, Any]]:
    today = as_of or clock.ledger_today()
    if direction == "expected":
        from purser import schedule_amounts, transfer_clearing, transfers

        rows = _expected_transactions(session)
        recorded = [
            row for row in rows if row.status in MATCHABLE_STATUSES and transfers.is_transfer(row)
        ]
        transfer_ids = {row.id for row in recorded}
        confirmation = transfer_clearing.read(session, recorded, today)
        proposed = _proposed_pairs(session, rows)
        owners = schedule_timing.varying_owners(session, rows)
        calendars = schedule_timing.load(session, list(owners.values()))
        # The occurrences their schedule entered that still wait for their
        # bank row (#1453): one read for them all.
        waiting = due_entries.waiting_for_bank(
            session, [tx for tx in rows if tx.entry_terms is not None]
        )
        scheduled = [tx for tx in rows if tx.schedule_id is not None]
        figures = schedule_amounts.figures(
            session,
            scheduled,
            {
                s.id: s
                for s in session.scalars(
                    select(Schedule).where(Schedule.id.in_({tx.schedule_id for tx in scheduled}))
                )
            },
        )
        out = []
        for tx in rows:
            from purser import expected as expected_service

            schedule = session.get(Schedule, tx.schedule_id) if tx.schedule_id else None
            leg = listed_leg(session, tx)
            window = schedule_timing.window_for(
                session,
                tx,
                schedule,
                timeline=calendars.get(tx.schedule_id) if tx.schedule_id else None,
            )
            late = hand_entries.is_late(tx, today, window=window)
            if tx.id in transfer_ids:
                projected = confirmation.get(tx.id)
                late = projected is not None and projected.overdue_count > 0
            certainty = occurrences.describe(session, tx, figures=figures) if schedule else {}
            out.append(
                {
                    "transaction_id": tx.id,
                    "account_id": leg.account_id if leg else None,
                    "account_path": leg.account.path if leg else None,
                    "account_name": leg.account.name if leg else None,
                    "schedule_id": tx.schedule_id,
                    "schedule_status": schedule.status if schedule else None,
                    "pending": tx.status == "pending",
                    "amount_estimated": certainty.get("amount_estimated"),
                    "amount_source": certainty.get("amount_source"),
                    "date_estimated": certainty.get("date_estimated"),
                    "date": tx.date,
                    "amount": Decimal(leg.amount) if leg else None,
                    "payee": tx.payee.name if tx.payee else None,
                    "description": tx.description,
                    "aging_days": max(0, (today - tx.date).days),
                    # Late by the one rule (#824): a hand entry entered after
                    # the fact waits the entry match window plus the feed's
                    # lag (hand_entries.grace_days) for its bank row first.
                    "late": late,
                    # Which register view lists it (decision 225): a hand
                    # entry dated today or earlier is in Unmatched, every
                    # other expected row in Upcoming.
                    "hand_entry": hand_entries.is_hand_entry(tx),
                    # Where Needs attention lists it today, and which actions
                    # fit it there (#1188, decision 231).
                    "attention": None
                    if tx.id in transfer_ids
                    else expected_service.attention_of(
                        tx, today, proposed=tx.id in proposed, waiting=tx.id in waiting, late=late
                    ),
                    "flow": expected_service.flow_of(tx, leg),
                    "connected": expected_service.connected(tx),
                    "one_time": expected_service.one_time(schedule),
                    "remind_on": tx.remind_on if expected_service.reminded(tx, today) else None,
                    "has_proposed_match": tx.id in proposed,
                    "proposed_posted_id": proposed[tx.id][0] if tx.id in proposed else None,
                    "proposal_id": proposed[tx.id][1] if tx.id in proposed else None,
                }
            )
        return sorted(out, key=lambda r: -r["aging_days"])
    if direction == "posted":
        matched = select(Match.posted_id).where(Match.state.in_(["proposed", "confirmed"]))
        rows = list(
            session.execute(
                select(Transaction)
                .options(
                    selectinload(Transaction.postings).selectinload(Posting.account),
                    selectinload(Transaction.payee),
                )
                .where(
                    Transaction.status.in_(MATCHABLE_STATUSES),
                    Transaction.origin == "import",
                    Transaction.superseded_by.is_(None),
                    Transaction.id.not_in(matched),
                    # A voided bank row is not new spending to triage (decision 174).
                    ~voids.voided_clause(),
                )
            ).scalars()
        )
        # A trade's cash and the bank row it linked are not new spending to
        # triage, and offering them invites a match the guard refuses.
        claimed = ledger_service.trade_cash_lineage_set(session)
        out = []
        for tx in rows:
            if tx.id in claimed:
                continue
            info = _match_input(tx)
            out.append(
                {
                    "transaction_id": tx.id,
                    "date": tx.date,
                    "amount": info.amount if info else None,
                    "payee": tx.payee.name if tx.payee else None,
                    "description": tx.description,
                    "aging_days": max(0, (today - tx.date).days),
                    "late": False,
                    "has_proposed_match": False,
                    "proposed_posted_id": None,
                    "proposal_id": None,
                }
            )
        return sorted(out, key=lambda r: -r["aging_days"])
    raise LedgerError("direction must be expected | posted")


def late_expected_count(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    as_of: date_type | None = None,
    entries: bool = False,
) -> int:
    """How many rows of ``list_unmatched(direction="expected")`` Needs
    attention lists as a late bill (``attention`` = ``late_bill``), or with
    ``entries`` as an unmatched entry (``unmatched_entry``), in one count
    query (#750, #1188): ``late`` (``hand_entries.late_clause``: past their
    date, a hand entry entered after the fact only once past the entry match
    window plus 2 days, #824 and decision 222) with
    no proposed match and no reminder for a later ledger day, on
    ``account_id`` when given. An entry entered after the fact
    (``hand_entries.waits_clause``) is an unmatched entry, every other row a
    late bill (``expected.attention_of``, decision 232). With ``entries``
    the occurrences their schedule entered that still wait for their bank
    row past the same window count too (``_entered_waiting``, #1453). Recorded transfers use
    their account's transfer reminder. The account is the one the
    report names for the row: the schedule's account leg, else the real leg
    with the lowest amount. The needs-attention summary backs a number on
    every page, so it counts here instead of describing every expected row;
    tests pin the two to agree."""
    from purser import expected as expected_service

    today = as_of or clock.ledger_today()
    proposed = (
        select(Match.id)
        .where(Match.state == "proposed", Match.expected_id == Transaction.id)
        .exists()
    )
    loaded = (
        _entered_waiting(session, today, proposed=proposed, account_id=account_id) if entries else 0
    )
    varying = (
        select(Schedule.id)
        .where(Schedule.id == Transaction.schedule_id, Schedule.timing_varies.is_(True))
        .exists()
    )
    stmt = select(func.count(Transaction.id)).where(
        due_entries.open_clause(),
        ~varying,
        Transaction.entry_terms.is_(None),
        hand_entries.late_clause(today),
        ~proposed,
        ~expected_service.reminded_clause(today),
        hand_entries.waits_clause() if entries else ~hand_entries.waits_clause(),
    )
    if account_id is not None:
        real_legs = (
            select(Posting.account_id)
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == Transaction.id, Account.is_virtual.is_(False))
        )
        schedule_leg = (
            real_legs.join(Schedule, Schedule.id == Transaction.schedule_id)
            .where(Posting.account_id == Schedule.account_id)
            .limit(1)
            .scalar_subquery()
        )
        lowest_leg = real_legs.order_by(Posting.amount, Posting.id).limit(1).scalar_subquery()
        stmt = stmt.where(func.coalesce(schedule_leg, lowest_leg) == account_id)
    if entries:
        return int(session.scalar(stmt) or 0) + loaded

    # Return the small set of possible late plans alongside the ordinary
    # count. Households without a varying bill pay no extra round trip.
    candidates = (
        select(func.array_agg(Transaction.id))
        .select_from(Transaction)
        .join(Schedule, Schedule.id == Transaction.schedule_id)
        .where(
            Schedule.timing_varies.is_(True),
            due_entries.open_clause(),
            Transaction.entry_terms.is_(None),
            Transaction.date < today,
            ~proposed,
            ~expected_service.reminded_clause(today),
        )
        .correlate(None)
    )
    if account_id is not None:
        candidates = candidates.where(Schedule.account_id == account_id)
    count, ids = session.execute(stmt.add_columns(candidates.scalar_subquery())).one()
    if not ids:
        return int(count)
    plans = session.execute(
        select(Transaction, Schedule)
        .join(Schedule, Schedule.id == Transaction.schedule_id)
        .where(id_in(Transaction.id, ids))
    ).all()
    owners = {schedule.id: schedule for _, schedule in plans}
    calendars = schedule_timing.load(session, list(owners.values()))
    return int(count) + sum(
        hand_entries.is_late(
            tx,
            today,
            window=schedule_timing.window_for(
                session, tx, schedule, timeline=calendars[schedule.id]
            ),
        )
        for tx, schedule in plans
    )


def _on_listed_account(session: Session, tx: Transaction, account_id: uuid.UUID | None) -> bool:
    """Whether the unmatched report lists ``tx`` on ``account_id``, when given."""
    if account_id is None:
        return True
    leg = listed_leg(session, tx)
    return leg is not None and leg.account_id == account_id


def _entered_waiting(
    session: Session,
    today: date_type,
    *,
    proposed: ColumnElement[bool],
    account_id: uuid.UUID | None,
) -> int:
    """How many occurrences their schedule entered (decision 250) Needs
    attention lists as an unmatched entry (``expected.attention_of``,
    #1453): dated further back than the entry match window plus 2 days,
    with no proposed match and no reminder for a later ledger day, still
    waiting for their bank row (``due_entries.waiting_for_bank``), on
    ``account_id`` (the report's listed leg) when given. Narrowed in SQL to
    such rows with a leg on an account a bank feeds before any is loaded,
    so the cost follows the rows Needs attention lists, never the entered
    history of accounts no bank feeds; then read through the report's own
    rules (``_open_rows``, ``waiting_for_bank``) so the two agree."""
    from purser import expected as expected_service

    fed = (
        select(Posting.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Posting.transaction_id == Transaction.id,
            Account.is_virtual.is_(False),
            Account.connection_id.is_not(None),
        )
        .exists()
    )
    candidates = session.execute(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            Transaction.entry_terms.is_not(None),
            open_clause(),
            hand_entries.one_real_account_clause(),
            Transaction.date < today - timedelta(days=hand_entries.grace_days()),
            ~proposed,
            ~expected_service.reminded_clause(today),
            fed,
        )
    ).scalars()
    rows = _open_rows(session, candidates)
    waiting = due_entries.waiting_for_bank(session, rows)
    return sum(
        1
        for tx in rows
        if tx.id in waiting
        and expected_service.entered_late(tx, today)
        and _on_listed_account(session, tx, account_id)
    )


# ---------------------------------------------------------------------------
# Transfers — candidates only; merge requires explicit confirm
# ---------------------------------------------------------------------------


# The origins of a correction that leaves its bank line to automation: the
# categorize pass and categorize rules write ``rule``, the token-less system
# paths ``system``. A replacement a person or an agent wrote carries their
# decision when it carries a category: a transfer recommendation may offer it
# (#798), but no automatic merge discards it (#386 review).
AUTOMATED_ORIGINS = ("rule", "system")


def bank_line_head_clause(*, automatic: bool = False) -> ColumnElement[bool]:
    """SQL: the enclosing query's ``transactions`` row is a head transfer
    pairing may take (DESIGN §5, #386 review) — the current row of its
    correction chain, and either an import row or a row that carries an
    earlier bank row on: a replacement, or an unlinked original's clone.

    A recommendation ignores categories (#798): a card, the register's
    candidate list and an explicit confirm take any such row, whatever its
    category and whoever set it. ``automatic`` is the automatic paths' pool
    (the auto-link pass and its absorbs, a machine ``[account]`` conversion,
    the split-entry step): there a replacement counts only when automation
    wrote it — a rule's, payee memory's or the AI's category — or it is
    still uncategorized, and no row counts whose category is a recorded choice
    (``hand_entries.current_choice``), so a category a person or an agent chose
    is never discarded by a link nobody confirmed; such a pair is a card
    instead. The
    categorize pass corrects most uncategorized posted rows, and its
    replacement carries the bank line on: a lineage stays pairable through
    it, while its corrected original never pairs (merging that would leave
    the replacement live beside the transfer).

    THE one filter on which heads the transfer pool takes, shared by the
    unheld rows and the held legs: a head that must stay out whatever its
    lineage — #390's trade-cash rows — is ``trade_cash_clause``, the one term
    1b wires its helper into. That the row's lineage holds an import row is
    checked in Python (``_import_rooted``)."""
    # A void row superseded by this one: the row carries an earlier bank
    # row on — an unlinked original's clone (lineage._sightings).
    earlier = aliased(Transaction)
    carries_on = (
        select(earlier.id)
        .where(earlier.superseded_by == Transaction.id, earlier.status == "void")
        .correlate(Transaction)
        .exists()
    )
    carried = or_(Transaction.reverses_id.is_not(None), carries_on)
    if automatic:
        # Function-local: the importer imports this module (through transfers).
        from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME

        uncategorized = (
            select(Posting.id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                Posting.transaction_id == Transaction.id,
                Account.path.in_((UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME)),
            )
            .correlate(Transaction)
            .exists()
        )
        carried = and_(carried, or_(Transaction.origin.in_(AUTOMATED_ORIGINS), uncategorized))
    return and_(
        bank_lineage.chain_head_clause(),
        ~trade_cash_clause(),
        # A void's zero head never pairs (decision 174).
        ~voids.voided_clause(),
        or_(Transaction.origin == "import", carried),
        *([~hand_entries.current_choice().exists()] if automatic else []),
    )


def automatic_heads(session: Session, rows: Collection[Transaction]) -> set[uuid.UUID]:
    """The ``rows`` of the transfer pool that are in its automatic part too
    (``bank_line_head_clause(automatic=True)``, read in Python): an import
    row, or a replacement automation wrote or that is still uncategorized.
    A row a person or an agent categorized is offered, never linked on its
    own (#798)."""
    from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME

    chosen = hand_entries.chosen_ids(session, rows)
    return {
        tx.id
        for tx in rows
        if tx.id not in chosen
        and (
            tx.origin == "import"
            or tx.origin in AUTOMATED_ORIGINS
            or any(
                p.account.path in (UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME) for p in tx.postings
            )
        )
    }


def trade_cash_clause() -> ColumnElement[bool]:
    """SQL: the enclosing query's ``transactions`` row is a trade-cash row
    — a row with a leg on a system account (``equity.securities``: Purser's
    own trade cash, or the replacement a link booked there, decision 103) —
    which transfer pairing never takes: not as a pool head, an explicit
    counterpart, or a transfer to absorb into. On chain heads this is the
    whole trade-cash lineage test (``ledger.trade_cash_lineage_ids``): a
    head is claimed exactly when it carries the system leg, and the corrected
    originals behind it are no heads."""
    system_leg = aliased(Account)
    return and_(
        # A split whose line a merge settled is no trade cash (#1042).
        Transaction.split_account_id.is_(None),
        select(Posting.id)
        .join(system_leg, system_leg.id == Posting.account_id)
        .where(
            Posting.transaction_id == Transaction.id,
            system_leg.is_virtual.is_(True),
            system_leg.type.in_(ledger_service.SYSTEM_TYPES),
        )
        .correlate(Transaction)
        .exists(),
    )


def _bank_line_rows(
    session: Session, *, only: Collection[uuid.UUID] | None = None, automatic: bool = False
) -> list[Transaction]:
    """Live one-sided heads of import lineages (``bank_line_head_clause``):
    one real leg on an open account, not a split row (decision 87: absorbing
    or merging one would void its category legs, and split rows are
    read-only). Matched or not — the callers split them."""
    stmt = (
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            Transaction.status.in_(MATCHABLE_STATUSES),
            Transaction.superseded_by.is_(None),
            bank_line_head_clause(automatic=automatic),
        )
    )
    if only is not None:
        stmt = stmt.where(id_in(Transaction.id, only))
    # Rows on a CLOSED account leave the transfer pool: no new leg may post
    # there, so pairing/absorbing them could never complete (DESIGN §3.4).
    rows = [
        tx
        for tx in session.execute(stmt).scalars()
        if (leg := _real_leg(tx)) is not None
        and leg.account.closed_at is None
        and not _is_split(tx)
    ]
    return _import_rooted(session, rows)


def _import_rooted(session: Session, rows: list[Transaction]) -> list[Transaction]:
    """``rows`` less those that carry no bank line (``bank_line_ids``): a
    manual row the categorize pass corrected is still a manual row."""
    rooted = bank_line_ids(session, [tx for tx in rows if tx.origin != "import"])
    return [tx for tx in rows if tx.origin == "import" or tx.id in rooted]


def bank_line_ids(session: Session, rows: Collection[Transaction]) -> set[uuid.UUID]:
    """The ``rows`` that carry a bank line: an import row, or a row whose
    lineage (``lineage.ancestry``: back through corrections, a pending's
    posted successor, an unlinked original's clone) holds one — whoever
    wrote the row."""
    others = [tx.id for tx in rows if tx.origin != "import"]
    earlier = bank_lineage.ancestry(session, others) if others else {}
    ancestors = {row_id for ids in earlier.values() for row_id in ids}
    imported = (
        set(
            session.execute(
                select(Transaction.id).where(
                    Transaction.id.in_(ancestors), Transaction.origin == "import"
                )
            ).scalars()
        )
        if ancestors
        else set()
    )
    return {
        tx.id
        for tx in rows
        if tx.origin == "import" or any(row_id in imported for row_id in earlier[tx.id])
    }


def holds_a_match(session: Session, tx: Transaction) -> bool:
    """Whether a live match (proposed or confirmed) names ``tx`` or another
    row of its correction chain: a correction leaves the match on the
    corrected original, so the replacement carries a bank line that already
    settles a bill (or is proposed for one)."""
    return tx.id in _live_matches_on_lineage(session, [tx])


def rows_holding_a_match(session: Session, rows: Collection[Transaction]) -> set[uuid.UUID]:
    """``holds_a_match`` for many rows in one lineage walk: the ids of the
    ``rows`` whose correction chain holds a live match."""
    return set(_live_matches_on_lineage(session, rows))


def _live_matches_on_lineage(
    session: Session, rows: Collection[Transaction]
) -> dict[uuid.UUID, list[Match]]:
    """``{row: the live matches on any row of its correction chain}`` (only
    the rows that have one): the chain's root and every replacement since
    (``lineage.correction_chains``), whichever of them ``row`` is. A
    correction leaves a match on the row it was decided on — the matcher's
    bank row — so the bank line is matched (or held) however often it was
    corrected, before the match or after (#824 round 3). The one reading of
    "one bank line, one bill": the candidate pool, every match decision
    (``_execute_match``), the stale-proposal sweep, the transfer pool and
    the split backing all ask it."""
    corrected = [tx.id for tx in rows if tx.reverses_id is not None]
    chains: dict[uuid.UUID, set[uuid.UUID]] = {tx.id: {tx.id} for tx in rows}
    if rows:
        # A row no correction wrote may still have been corrected since; only
        # an original with no reversal pointing at it is a chain of one.
        reversal = aliased(Transaction)
        originals_corrected = {
            row_id
            for row_id in session.execute(
                select(reversal.reverses_id).where(
                    id_in(reversal.reverses_id, [tx.id for tx in rows if tx.reverses_id is None])
                )
            ).scalars()
            if row_id is not None
        }
        chains.update(bank_lineage.correction_chains(session, [*corrected, *originals_corrected]))
    owners: dict[uuid.UUID, list[uuid.UUID]] = {}
    for row_id, members in chains.items():
        for member in members:
            owners.setdefault(member, []).append(row_id)
    found: dict[uuid.UUID, list[Match]] = {}
    if not owners:
        return found
    for match in session.execute(
        select(Match)
        .where(id_in(Match.posted_id, owners), Match.state.in_(LIVE_MATCH_STATES))
        .order_by(Match.created_at, Match.id)
    ).scalars():
        for row_id in owners[match.posted_id]:
            found.setdefault(row_id, []).append(match)
    return found


def _other_confirmed(matches: Iterable[Match], match: Match | None = None) -> Match | None:
    """The first confirmed match among ``matches`` that is not ``match``."""
    return next(
        (m for m in matches if m.state == "confirmed" and (match is None or m.id != match.id)),
        None,
    )


def _one_sided_import_rows(
    session: Session, *, only: Collection[uuid.UUID] | None = None, automatic: bool = False
) -> list[Transaction]:
    """The bank lines no live match holds — the absorb pool, and the unheld
    part of ``transfer_pool``: the live heads of import lineages
    (``_bank_line_rows``) with no live match on them or on a row their
    correction chain replaced. ``only`` narrows it to those rows (one pair's
    check, ``live_transfer_pair``)."""
    rows = _bank_line_rows(session, only=only, automatic=automatic)
    matched = _live_matches_on_lineage(session, rows)
    return [tx for tx in rows if tx.id not in matched]


def _is_split(tx: Transaction) -> bool:
    """A split transaction (decisions 87 and 118): the row carries the split
    marker. Never in the transfer pool, whatever its legs."""
    return tx.split_account_id is not None


@dataclass(frozen=True)
class TransferHold:
    """A one-sided bank row whose live match (proposed or confirmed) is to an
    expected TRANSFER (issue #270, decision 65). The row is still one side of
    that transfer, so it stays in the pairing pool — held for the expected's
    other account, the only side it may pair with."""

    row: Transaction
    match: Match
    expected: Transaction
    pair_account_id: uuid.UUID


def _transfer_sides(tx: Transaction) -> tuple[core.TransferShape, Posting, Posting] | None:
    """The transfer shape ``tx``'s postings form (decision 62) with its
    (outgoing, incoming) real legs — a split's cash and principal legs — or
    None for any other row."""
    if any(p.account is None for p in tx.postings):
        return None
    shape = core.transfer_shape(
        [core.Leg(p.account_id, Decimal(p.amount), p.account.is_virtual) for p in tx.postings],
        split=tx.split_account_id is not None,
    )
    if shape is None:
        return None
    outgoing, incoming = sorted(_real_legs(tx), key=lambda p: Decimal(p.amount))
    return shape, outgoing, incoming


def _hold_target(row: Transaction, expected: Transaction) -> uuid.UUID | None:
    """The account ``row`` is held for when its live match is to ``expected``:
    the other side of a plain expected transfer the row is one side of (same
    account, same direction). None for a bill, or a row that is neither side."""
    leg = _real_leg(row)
    sides = _transfer_sides(expected)
    if leg is None or sides is None or sides[0] is not core.TransferShape.PLAIN:
        return None
    _, outgoing, incoming = sides
    amount = Decimal(leg.amount)
    if leg.account_id == outgoing.account_id and amount < 0:
        return incoming.account_id
    if leg.account_id == incoming.account_id and amount > 0:
        return outgoing.account_id
    return None


def _transfer_holds(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    only: Collection[uuid.UUID] | None = None,
    automatic: bool = False,
    scheduled_only: bool = False,
) -> dict[uuid.UUID, TransferHold]:
    """Bank lines a live match holds for an expected transfer, by the id of
    the row that carries the bank line now (optionally only bank lines on
    ``account_id``, or only the heads ``only`` names). A correction leaves the
    match on the corrected original, the matcher's bank row, while its
    replacement carries the bank line on, so the held row is the head of the
    matched row's correction chain — when that head is still in the pool
    (``_bank_line_rows``). The SQL keeps it to matches whose expected has no
    category leg — bills never load — and the shape check runs on what is
    left."""
    has_category_leg = (
        select(Posting.id)
        .join(Account, Account.id == Posting.account_id)
        .where(Posting.transaction_id == Match.expected_id, Account.is_virtual.is_(True))
        .exists()
    )
    held = (
        select(Match.id)
        .join(Transaction, Transaction.id == Match.posted_id)
        .where(
            Match.state.in_(LIVE_MATCH_STATES),
            Transaction.status.in_(MATCHABLE_STATUSES),
            Transaction.superseded_by.is_(None),
            ~has_category_leg,
        )
    )
    if scheduled_only:
        scheduled = aliased(Transaction)
        held = held.join(scheduled, scheduled.id == Match.expected_id).where(
            scheduled.schedule_id.is_not(None)
        )
    if account_id is not None:
        held = held.where(
            Match.posted_id.in_(
                select(Posting.transaction_id).where(Posting.account_id == account_id)
            )
        )
    if only is not None:
        ancestry = bank_lineage.correction_ancestry(session, only)
        held = held.where(
            id_in(
                Match.posted_id,
                [*only, *(ancestor for ancestors in ancestry.values() for ancestor in ancestors)],
            )
        )
    matches = list(
        session.execute(
            select(Match).where(Match.id.in_(held)).order_by(Match.created_at, Match.id)
        ).scalars()
    )
    if not matches:
        return {}
    heads = bank_lineage.current_rows(session, {m.posted_id for m in matches})
    rows = {
        tx.id: tx for tx in _bank_line_rows(session, only=set(heads.values()), automatic=automatic)
    }
    expected_of = {
        t.id: t
        for t in session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(Transaction.id.in_({m.expected_id for m in matches}))
        ).scalars()
    }
    holds: dict[uuid.UUID, TransferHold] = {}
    for match in matches:
        row = rows.get(heads[match.posted_id])
        if row is None or row.id in holds:
            continue  # merged, voided, out of the pool — or held already
        expected = expected_of[match.expected_id]
        target = _hold_target(row, expected)
        if target is not None:
            holds[row.id] = TransferHold(
                row=row, match=match, expected=expected, pair_account_id=target
            )
    return holds


def scheduled_transfer_holds(
    session: Session, *, only: Collection[uuid.UUID] | None = None
) -> dict[uuid.UUID, TransferHold]:
    return _transfer_holds(session, only=only, scheduled_only=True)


def transfer_pool(
    session: Session, *, only: Collection[uuid.UUID] | None = None, automatic: bool = False
) -> tuple[list[Transaction], dict[uuid.UUID, TransferHold]]:
    """The rows transfer pairing draws from (DESIGN §5, decision 65): the
    bank lines — the live one-sided head of each import lineage, so a
    corrected bank row pairs through its replacement — that no live match
    holds, plus the ones a live match holds for an expected transfer. A
    matched leg used to leave the pool, so when the two
    legs of a scheduled transfer posted on different days the matcher took
    the first and its counterpart never linked. Shared by the auto-linker's
    plan (``transfers.plan_auto_links`` — so a transfer_link rule's projected
    count too) and the candidate listing, so they pair from one pool.
    ``only`` narrows it to the rows named (``live_transfer_pair``);
    ``automatic`` is the automatic paths' pool (``bank_line_head_clause``),
    which leaves out a row a person or an agent categorized. Without it the
    pool takes the hand rows too (``_hand_rows``, decision 242): what a card,
    the candidate list and "Transfer to" offer; the auto-link plan links one
    only on an active transfer rule."""
    holds = _transfer_holds(session, only=only, automatic=automatic)
    rows = _one_sided_import_rows(session, only=only, automatic=automatic)
    hand = [] if automatic else _hand_rows(session, only=only)
    return rows + hand + [h.row for h in holds.values()], holds


def _hand_rows(session: Session, *, only: Collection[uuid.UUID] | None = None) -> list[Transaction]:
    """The hand rows of the suggestion pool (#1229, decision 242): live
    one-sided rows a person or an agent entered, pending or posted, or an
    open hand entry (``expected``) no live match proposal names, with one
    real leg on an open account, not a split, not voided, not trade cash
    (which keeps the equity rows out too), and carrying no bank line
    (``hand_rows``): a person's correction of a bank row is a bank line, in
    ``_bank_line_rows`` already. Not matched either, as a bank line; and not
    an open entry whose own bank row is here (``_represented_entries``)."""
    proposed = (
        select(Match.id)
        .where(Match.expected_id == Transaction.id, Match.state.in_(LIVE_MATCH_STATES))
        .correlate(Transaction)
        .exists()
    )
    stmt = (
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            or_(Transaction.status.in_(MATCHABLE_STATUSES), Transaction.status == "expected"),
            Transaction.superseded_by.is_(None),
            Transaction.schedule_id.is_(None),
            Transaction.origin.in_(hand_entries.HAND_ENTRY_ORIGINS),
            bank_lineage.chain_head_clause(),
            ~trade_cash_clause(),
            ~voids.voided_clause(),
            ~proposed,
        )
    )
    if only is not None:
        stmt = stmt.where(id_in(Transaction.id, only))
    rows = [
        tx
        for tx in session.execute(stmt).scalars()
        if (leg := _real_leg(tx)) is not None
        and leg.account.closed_at is None
        and not _is_split(tx)
    ]
    hand = hand_rows(session, rows)
    rows = [tx for tx in rows if tx.id in hand]
    matched = _live_matches_on_lineage(session, rows)
    represented = _represented_entries(
        session, [tx for tx in rows if hand_entries.is_hand_entry(tx)]
    )
    return [tx for tx in rows if tx.id not in matched and tx.id not in represented]


def _represented_entries(session: Session, entries: list[Transaction]) -> set[uuid.UUID]:
    """The open hand entries whose own bank row is already here (decision
    242): a live bank row the matcher would settle the entry with — on its
    account, exactly its amount, inside the household's entry match window,
    unmatched and not rejected for it (``_candidates_for``, ``_entry_fit``,
    ``_rejected_rows``). That row is the entry's settlement and stands for
    it in the transfer pool, so the entry is no second fit beside it.

    Read in batches, since every pool read asks it: the candidate rows once
    per account and run of entries whose windows touch, and the rejection
    memory once for every entry with a fit, so the cost follows the accounts
    and dates the entries span, not their number."""
    if not entries:
        return set()
    days = appsettings.entry_match_days()
    claimed = ledger_service.trade_cash_lineage_set(session)
    by_account: dict[uuid.UUID, list[Transaction]] = {}
    for entry in entries:
        leg = _real_leg(entry)
        if leg is not None:
            by_account.setdefault(leg.account_id, []).append(entry)
    fits: dict[uuid.UUID, set[uuid.UUID]] = {}
    for account_id, mine in by_account.items():
        mine.sort(key=lambda e: e.date)
        runs: list[list[Transaction]] = []
        for entry in mine:
            if runs and (entry.date - runs[-1][-1].date).days <= 2 * days:
                runs[-1].append(entry)
            else:
                runs.append([entry])
        for run in runs:
            low, high = run[0].date, run[-1].date
            middle = low + timedelta(days=(high - low).days // 2)
            # Each entry is tested only against the rows of its exact amount.
            by_amount: dict[Decimal, list[Transaction]] = {}
            for row in _candidates_for(
                session, account_id, middle, claimed, days=(high - middle).days + days
            ):
                for p in row.postings:
                    if p.account_id == account_id:
                        by_amount.setdefault(Decimal(p.amount), []).append(row)
            for entry in run:
                leg = _real_leg(entry)
                assert leg is not None  # grouped by it above
                found = {
                    row.id
                    for row in by_amount.get(Decimal(leg.amount), [])
                    if _entry_fit(entry, row, account_id, days) is not None
                }
                if found:
                    fits[entry.id] = found
    if not fits:
        return set()
    rejected = _rejected_rows_of(session, [e for e in entries if e.id in fits])
    return {entry_id for entry_id, rows in fits.items() if rows - rejected.get(entry_id, set())}


def _rejected_rows_of(
    session: Session, entries: list[Transaction]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """``_rejected_rows`` for many rows no schedule made, in two queries: the
    rejected match cards named by each row's public id, and the rows that carry the
    bank lines they name on."""
    prefix_of = {suggestions_service._match_slot_prefix(e): e.id for e in entries}
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    for fingerprint in session.execute(
        select(Suggestion.fingerprint).where(
            Suggestion.kind == suggestions_service.KIND_MATCH,
            Suggestion.status == suggestions_service.STATUS_REJECTED,
            or_(*(Suggestion.fingerprint.startswith(p, autoescape=True) for p in prefix_of)),
        )
    ).scalars():
        prefix = fingerprint[: fingerprint.rindex(":") + 1]
        if prefix in prefix_of:
            out.setdefault(prefix_of[prefix], set()).add(uuid.UUID(fingerprint[len(prefix) :]))
    rows = {row_id for ids in out.values() for row_id in ids}
    if rows:
        lines = _on_bank_lines(session, rows)
        out = {
            entry_id: set().union(*(lines[row_id] for row_id in ids))
            for entry_id, ids in out.items()
        }
    return out


def hand_rows(session: Session, rows: Collection[Transaction]) -> set[uuid.UUID]:
    """The ids of the ``rows`` a person or an agent entered by hand
    (``hand_entries.entered_by_hand``: origin human or agent, no schedule)
    that carry no bank line (``bank_line_ids``): THE test of a hand row in
    the transfer pool (decision 242). A person's correction of a bank row is
    origin human too, but it carries the bank line, so it is not one."""
    mine = [tx for tx in rows if hand_entries.entered_by_hand(tx)]
    return {tx.id for tx in mine} - bank_line_ids(session, mine)


@dataclass(frozen=True)
class LineagePairs:
    """Pairs remembered by bank line (#386 review): a pair a person rejected
    ("not a transfer") or unlinked stays that pair however its rows are
    corrected or posted since — the categorize pass corrects most posted
    rows, and a pending posts as a new row. ``values`` maps the pair key of
    two lineage roots to what remembers it (the rejected suggestion's id;
    None for an unlink); ``root_of`` maps every row of a remembered lineage
    to its root. Any other row is its own root and can match no key."""

    values: dict[str, uuid.UUID | None]
    root_of: dict[uuid.UUID, uuid.UUID]

    def key(self, a: uuid.UUID, b: uuid.UUID) -> str:
        return _pair_key(self.root_of.get(a, a), self.root_of.get(b, b))

    def __bool__(self) -> bool:
        return bool(self.values)

    def __contains__(self, pair: tuple[uuid.UUID, uuid.UUID]) -> bool:
        return bool(self.values) and self.key(*pair) in self.values

    def get(self, a: uuid.UUID, b: uuid.UUID) -> uuid.UUID | None:
        return self.values.get(self.key(a, b)) if self.values else None


NO_PAIRS = LineagePairs(values={}, root_of={})


def lineage_pairs(
    session: Session, pairs: Mapping[tuple[uuid.UUID, uuid.UUID], uuid.UUID | None]
) -> LineagePairs:
    """The :class:`LineagePairs` of stored ``pairs`` (two row ids each, as
    they were when the pair was rejected or unlinked): each side is mapped to
    its lineage root, and every row of those lineages to the same root —
    including, for a lineage whose live row is an open pending, the posted
    row a gap-window import brought in for it before any reconcile step
    linked the two (``lineage.open_pending_successors``, #407), and the rows
    that carry that one on. An unlinked original's clone is a member through
    the ``superseded_by`` the unlink writes."""
    if not pairs:
        return NO_PAIRS
    roots = bank_lineage.lineage_roots(session, {row_id for pair in pairs for row_id in pair})
    root_of = bank_lineage.lineage_members(session, set(roots.values()))
    root_of.update(roots)
    waiting = bank_lineage.open_pending_successors(session, root_of)
    if waiting:
        pending_of = {posted: pending for pending, posted in waiting.items()}
        for row_id, posted in bank_lineage.lineage_members(session, set(pending_of)).items():
            root_of.setdefault(row_id, root_of[pending_of[posted]])
    values: dict[str, uuid.UUID | None] = {}
    for (a, b), value in pairs.items():
        if roots[a] != roots[b]:
            values.setdefault(_pair_key(roots[a], roots[b]), value)
    return LineagePairs(values=values, root_of=root_of)


def card_keys(
    session: Session, pairs: Collection[tuple[uuid.UUID, uuid.UUID]]
) -> dict[tuple[uuid.UUID, uuid.UUID], str]:
    """The identity of each pair's transfer_pair card (#386): the pair key
    of the first rows of the two correction chains, so a correction never
    changes which card a pair has. Equal to the plain pair key for rows never
    corrected — what every card and ``transfer.candidate`` was keyed by
    before the review."""
    roots = bank_lineage.correction_roots(session, {row_id for pair in pairs for row_id in pair})
    return {(a, b): _pair_key(roots[a], roots[b]) for a, b in pairs}


def detect_transfer_pairs_for(
    session: Session,
    rows: list[Transaction],
    *,
    stages: Sequence[core_matching.Stage],
    holds: dict[uuid.UUID, TransferHold] | None = None,
    suppressed: LineagePairs = NO_PAIRS,
    wait: Collection[uuid.UUID] = frozenset(),
) -> tuple[list[core_matching.TransferCandidate], dict[uuid.UUID, Transaction]]:
    """Different-account opposite-amount pairs among ``rows`` + an id lookup.
    A row in ``holds`` pairs only with its expected's other side (decision
    65). ``stages`` are ``core.matching.pair_in_stages``'s windows, each a
    number of days or a per-pair window (decision 66): the auto-link plan
    passes one (the household transfer window, decision 195, or a widened
    rule's), the candidate list the window, a rule's declared reach and the
    recommendation band. ``wait`` (pending rows) pair after the others in
    each stage.

    Two rows pair only in one currency: an equal number in two currencies
    is not the same money, and ``create_transfer`` refuses the merge (v1 has
    no FX), which would fail the whole auto-link pass (#386 review).

    ``suppressed`` holds the pairs that may never form (unlinked or
    rejected, ``transfers._suppressed_pairs``), by bank line: a correction
    or a posting since does not make them a new pair. Two open hand entries
    (``expected``) never pair either (decision 242): linked, two placeholders
    would count before either bank has reported the money.

    Both rules act inside the greedy pairing, through the pair window, so
    the rows of a pair they rule out stay free to pair with their real
    counterparts; filtered out afterwards, such a pair would consume both
    rows (#386 review)."""
    holds = holds or {}
    entries = {
        tx.id
        for tx in rows
        if tx.status == "expected"
        or (
            hand_entries.is_hand_entry(tx) and tx.source_fetch_id is None and tx.reverses_id is None
        )
    }
    inputs: list[core_matching.MatchInput] = []
    account_of: dict[uuid.UUID, uuid.UUID] = {}
    currency_of: dict[uuid.UUID, str] = {}
    tx_of: dict[uuid.UUID, Transaction] = {}
    for tx in rows:
        info = _match_input(tx)
        leg = _real_leg(tx)
        if info is None or leg is None:
            continue
        hold = holds.get(tx.id)
        if hold is not None:
            info = replace(
                info,
                pair_account_id=hold.pair_account_id,
                provisional_schedule_hold=hold.expected.schedule_id is not None
                and hold.match.state == "proposed"
                and hold.match.review_reason != "returned",
            )
        inputs.append(info)
        account_of[tx.id] = leg.account_id
        currency_of[tx.id] = leg.currency.strip()
        tx_of[tx.id] = tx

    def guarded(stage: core_matching.Stage) -> core_matching.Stage:
        if isinstance(stage, core_matching.EveryFit):
            return core_matching.EveryFit(window_of(stage.window))
        return window_of(stage)

    def window_of(inner: core_matching.PairWindow | int) -> core_matching.PairWindow:
        def pair_window(out: core_matching.MatchInput, inc: core_matching.MatchInput) -> int | None:
            if currency_of[out.id] != currency_of[inc.id] or (out.id, inc.id) in suppressed:
                return None
            if out.id in entries and inc.id in entries:
                return None  # two open hand entries: neither bank has spoken (decision 242)
            return inner if isinstance(inner, int) else inner(out, inc)

        return pair_window

    found = core_matching.pair_in_stages(
        inputs, stages=[guarded(stage) for stage in stages], wait=wait
    )
    # account_id rides inside MatchInput now (issue #173) so the pure
    # function refuses same-account pairs during pairing; this filter stays
    # as belt-and-suspenders.
    pairs = [pair for pair in found if account_of[pair.outgoing_id] != account_of[pair.incoming_id]]
    return pairs, tx_of


def list_transfer_candidates(
    session: Session,
    *,
    lookback_days: int | None = None,
    account_id: uuid.UUID | None = None,
    transaction_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """The transfer candidates (DESIGN §5): opposite-amount pairs across
    accounts with no signal that links them on their own — a pure read
    (#386: it emits nothing and writes nothing; the matching pass emits
    ``transfer.candidate`` and keeps the inbox cards).

    Pairs a person unlinked or rejected are left out
    (``transfers._suppressed_pairs``). ``lookback_days`` keeps the pairs
    whose newer leg is at most that many days old (0 = dated today);
    ``account_id`` keeps the pairs with a row on that account (one
    register's: a transfer's row is on both of its accounts);
    ``transaction_id`` keeps the pairs that row is a side of (a register
    row's Find transfer, decision 417); omitted, the whole history of every
    account. Only the amounts such a pair can have
    are paired (``transfers.candidate_amounts``, #1431), which yields
    exactly the pairs the whole history gives them. Each pair names its
    open inbox card, ``suggestion_id``, or None when it has none (older
    than the card window, or no pass has run since it appeared)."""
    from purser import transfers  # function-local: transfers imports this module

    if lookback_days is not None and not 0 <= lookback_days <= CANDIDATE_LOOKBACK_MAX_DAYS:
        raise LedgerError(f"lookback_days must be 0 to {CANDIDATE_LOOKBACK_MAX_DAYS}")
    cutoff = (
        clock.ledger_today() - timedelta(days=lookback_days) if lookback_days is not None else None
    )
    cards = suggestions_service.open_transfer_pair_cards(session)
    amounts = transfers.candidate_amounts(
        session, account_id=account_id, since=cutoff, transaction_id=transaction_id
    )
    candidates = [
        (pair, outgoing, incoming)
        for pair, outgoing, incoming in transfers.candidate_pairs(session, amounts=amounts)
        if (cutoff is None or max(outgoing.date, incoming.date) >= cutoff)
        and (
            account_id is None
            or any(p.account_id == account_id for p in _real_legs(outgoing) + _real_legs(incoming))
        )
        and (transaction_id is None or transaction_id in (pair.outgoing_id, pair.incoming_id))
    ]
    keys = (
        card_keys(session, [(p.outgoing_id, p.incoming_id) for p, _, _ in candidates])
        if cards
        else {}
    )
    out = []
    for pair, outgoing, incoming in candidates:
        key = keys.get((pair.outgoing_id, pair.incoming_id))
        fingerprint = (
            suggestions_service.transfer_pair_fingerprint(key) if key is not None else None
        )
        out.append(
            {
                "outgoing_id": pair.outgoing_id,
                "incoming_id": pair.incoming_id,
                "amount": pair.amount,
                "date_gap_days": pair.date_gap_days,
                "outgoing_description": outgoing.description,
                "incoming_description": incoming.description,
                "outgoing_account_name": _side_account(outgoing, incoming),
                "incoming_account_name": _side_account(incoming, outgoing),
                "outgoing_date": outgoing.date,
                "incoming_date": incoming.date,
                "suggestion_id": cards.get(fingerprint) if fingerprint is not None else None,
            }
        )
    return out


def _side_account(side: Transaction, other: Transaction) -> str | None:
    """The name of the account ``side`` stands for in a pair with ``other``:
    a one-sided row's own account; a transfer's (a waiting side's join)
    account other than the row's."""
    own = {p.account_id for p in _real_legs(other)}
    leg = next((p for p in _real_legs(side) if p.account_id not in own), None)
    return leg.account.name if leg is not None else None


def row_transfer_cards(
    session: Session, rows: Sequence[Transaction], roots: Mapping[uuid.UUID, uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """A register page's rows -> each one's open transfer_pair card, in the
    candidate list's shape plus its ``suggestion_id`` (#1491, decision 417):
    what a row shows as its transfer recommendation. Only stored cards are
    read (the matching pass keeps them, decision 102), so the cost follows
    the page, never the ledger.

    ``roots`` are the page rows' correction roots (``lineage.correction_roots``),
    the identity a card's fingerprint names. A card counts when it is open
    and not snoozed, and when the row its other side's bank line is on now
    (``lineage.current_rows``, the walk a card's decision follows) is live,
    neither void nor superseded. Which side the page row is comes from the
    correction roots of the draft's two ids; the page row stands for its own
    side. A row two cards name (decision 205 lists every fit) shows the
    nearest: the smallest date gap, then the other side's (date, created_at,
    id). Each card is described as the candidate list describes its pair:
    the live rows' dates and bank texts, ``_side_account`` for the names."""
    if not rows:
        return {}
    by_root: dict[uuid.UUID, list[Transaction]] = {}
    for tx in rows:
        by_root.setdefault(roots.get(tx.id, tx.id), []).append(tx)
    names = [str(root) for root in by_root]
    low = func.split_part(Suggestion.fingerprint, ":", 2)
    high = func.split_part(Suggestion.fingerprint, ":", 3)
    today = clock.ledger_today()
    cards = session.execute(
        select(Suggestion.id, Suggestion.fingerprint, Suggestion.draft).where(
            Suggestion.kind == suggestions_service.KIND_TRANSFER_PAIR,
            Suggestion.status == suggestions_service.STATUS_OPEN,
            or_(Suggestion.snooze_until.is_(None), Suggestion.snooze_until <= today),
            or_(text_in(low, names), text_in(high, names)),
        )
    ).all()
    if not cards:
        return {}
    drafts = [
        (card_id, fingerprint, uuid.UUID(draft["outgoing_id"]), uuid.UUID(draft["incoming_id"]))
        for card_id, fingerprint, draft in cards
    ]
    draft_roots = bank_lineage.correction_roots(
        session, {row_id for _, _, out_id, in_id in drafts for row_id in (out_id, in_id)}
    )
    # (card id, page row's root, the page row is the outgoing side, other side's draft id)
    sides: list[tuple[uuid.UUID, uuid.UUID, bool, uuid.UUID]] = []
    for card_id, fingerprint, out_id, in_id in drafts:
        keys = {uuid.UUID(part) for part in fingerprint.split(":")[1:]}
        for root in keys & by_root.keys():
            row_out = draft_roots.get(out_id, out_id) == root
            if not row_out and draft_roots.get(in_id, in_id) != root:
                continue
            sides.append((card_id, root, row_out, in_id if row_out else out_id))
    if not sides:
        return {}
    now = bank_lineage.current_rows(session, {other for *_, other in sides})
    others = {
        tx.id: tx
        for tx in session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(id_in(Transaction.id, set(now.values())))
        ).scalars()
    }
    best: dict[uuid.UUID, tuple[tuple[Any, ...], dict[str, Any]]] = {}
    for card_id, root, row_outgoing, other_id in sides:
        other = others.get(now[other_id])
        if other is None or other.status == "void" or other.superseded_by is not None:
            continue
        for row in by_root[root]:
            outgoing, incoming = (row, other) if row_outgoing else (other, row)
            gap = abs((outgoing.date - incoming.date).days)
            rank = (gap, other.date, other.created_at, other.id)
            if row.id in best and best[row.id][0] <= rank:
                continue
            legs = _real_legs(row)
            amount = abs(legs[0].amount) if len(legs) == 1 else abs(_real_legs(other)[0].amount)
            best[row.id] = (
                rank,
                {
                    "outgoing_id": outgoing.id,
                    "incoming_id": incoming.id,
                    "amount": amount,
                    "date_gap_days": gap,
                    "outgoing_description": outgoing.description,
                    "incoming_description": incoming.description,
                    "outgoing_account_name": _side_account(outgoing, incoming),
                    "incoming_account_name": _side_account(incoming, outgoing),
                    "outgoing_date": outgoing.date,
                    "incoming_date": incoming.date,
                    "suggestion_id": card_id,
                },
            )
    return {row_id: card for row_id, (_, card) in best.items()}


def live_transfer_pair(
    session: Session, a_id: uuid.UUID, b_id: uuid.UUID
) -> tuple[core_matching.TransferCandidate, Transaction, Transaction] | None:
    """These two rows as a transfer pair, ``(pair, outgoing, incoming)``, if
    they still are one: both in the transfer pool (live one-sided bank rows,
    unmatched or held for an expected transfer, decision 65), exactly
    opposite amounts on two accounts, at most TRANSFER_WINDOW_MAX_DAYS apart
    (the widest reach any recommendation has: the band's 7 days, a rule's
    own window up to 14; decision 195), a held leg only with its expected's
    other side. Whether a third row would pair closer does not matter —
    this is the check before an explicit decision about THIS pair (a card's
    accept or reject, "not a transfer"), the way ``confirm_transfer``
    merges any pair it is given."""
    if a_id == b_id:
        return None
    rows, holds = transfer_pool(session, only=(a_id, b_id))
    if len({r.id for r in rows}) != 2:
        # A bank row and a transfer's waiting side it fits (decision 196).
        from purser import transfers  # function-local: transfers imports this module

        a, b = session.get(Transaction, a_id), session.get(Transaction, b_id)
        if a is None or b is None:
            return None
        return transfers.waiting_side_pair(session, a, b)
    pairs, tx_of = detect_transfer_pairs_for(
        session, rows, stages=[core_matching.TRANSFER_WINDOW_MAX_DAYS], holds=holds
    )
    if not pairs:
        return None
    pair = pairs[0]
    return pair, tx_of[pair.outgoing_id], tx_of[pair.incoming_id]


def _emit_transfer_candidate_once(session: Session, pair: core_matching.TransferCandidate) -> None:
    """``transfer.candidate``, once per pair ever: emitted by the matching
    pass (``transfers.sync_candidate_suggestions``), never by a read (#386).
    Once per pair of BANK LINES: the event is keyed (``dedup_key``) like the
    pair's card (``card_keys``), and a pair is quiet when an earlier event
    named any rows of the same two lineages — what the rows were before a
    correction, or the pendings they posted from (#386 review)."""
    from purser.models import Event

    earlier = bank_lineage.ancestry(session, (pair.outgoing_id, pair.incoming_id))
    seen = {
        _pair_key(a, b)
        for a in (pair.outgoing_id, *earlier[pair.outgoing_id])
        for b in (pair.incoming_id, *earlier[pair.incoming_id])
    }
    exists = session.execute(
        select(Event.id).where(Event.type == "transfer.candidate", Event.dedup_key.in_(seen))
    ).first()
    if exists is None:
        pair_key = card_keys(session, [(pair.outgoing_id, pair.incoming_id)])[
            (pair.outgoing_id, pair.incoming_id)
        ]
        events.emit(
            session,
            type_="transfer.candidate",
            entity_type="transaction",
            entity_id=pair.outgoing_id,
            payload={
                "pair_key": pair_key,
                "outgoing_id": str(pair.outgoing_id),
                "incoming_id": str(pair.incoming_id),
                "amount": str(pair.amount),
            },
            dedup_key=pair_key,
        )


def _confirm_transfer_pair(
    session: Session,
    *,
    outgoing: Transaction,
    incoming: Transaction,
    token: ApiToken | None,
    origin: core.Origin | None = None,
    action: str = "transfer.confirm",
    event_type: str = "transfer.confirmed",
    remainder_category_ref: str | None = None,
    signal: str | None = None,
    via_suggestion: uuid.UUID | None = None,
    accepts_card: bool = False,
    card_reason: str | None = None,
    claimed: set[uuid.UUID] | None = None,
    skip_busy: bool = False,
    recheck_selection: bool = False,
    plan_id: uuid.UUID | None = None,
) -> Transaction:
    """Merge two one-sided rows into ONE transfer transaction; the originals
    are voided with lineage links. ``token=None`` is the system auto-linker;
    human/agent confirms pass their token (scope checked by the caller).

    The pair's inbox card follows the merge (#386): accepted only when
    ``accepts_card`` — a person's (or agent's) explicit confirm of this pair,
    ``confirm_transfer_linked`` — and otherwise withdrawn, whoever
    merged it: the auto-linker, a conversion on the machine path even under
    a token, or an '[account]' edit that chose the counterpart itself. Any
    other open card naming either original is withdrawn too — except
    ``via_suggestion``, the card being decided, which ``suggestions.decide``
    closes itself. A withdrawn card's ``suggestion.withdraw`` audit row
    records ``card_reason`` — the path that merged it, ``transfer.convert``
    for an '[account]' conversion — or else ``action``.

    ``remainder_category_ref`` makes the merge a split loan payment (DESIGN
    §3.3, decision 62): the two bank legs keep their exact, unequal amounts
    and the difference books to that interest/fee category. It is
    explicit-only — a token-less (system) caller can never pass it.

    ``signal`` is the auto-linker's reason (``name``, ``rule:<id>``,
    ``schedule:<id>``), recorded on the audit row and the event. A live match
    on either original follows the bank line into the merge (decision 65,
    ``_carry_settlements``).

    Both rows are locked and reloaded before the checks, so a correction or
    another merge that committed meanwhile is seen (#386 review), and a
    sale's link of either row excludes the merge (decision 103). ``skip_busy``
    is an automatic caller's: it never waits on a row another writer holds,
    and skips it (``RowBusy``) for its next pass. An automatic selection
    rechecks live holds and rejection memory under these locks."""
    from purser import transfers

    transfers.lock_transfer_accounts(session, (outgoing, incoming), skip_locked=skip_busy)
    plan = None
    if remainder_category_ref is None and appsettings.matches_on_its_own():
        plan = transfers.plan_for_bank_pair(session, outgoing, incoming, skip_locked=skip_busy)
    if plan_id is not None and (plan is None or plan.id != plan_id):
        selected = _load_tx(session, plan_id)
        if selected.entry_terms is not None or selected.schedule_id is None:
            raise ledger_service.RowChanged("the transfer schedule changed after selection")
        if due_entries.lock_schedule(session, selected.schedule_id, skip_locked=skip_busy) is None:
            raise ledger_service.RowBusy("the transfer schedule is held by another writer")
        selected = ledger_service.lock_transaction(session, selected.id, skip_locked=skip_busy)
        confirmed = session.scalar(
            select(Match.id).where(Match.expected_id == selected.id, Match.state == "confirmed")
        )
        if not due_entries.is_plan(selected) and confirmed is None:
            raise ledger_service.RowChanged("the transfer schedule changed after selection")

    if skip_busy:
        for row_id in sorted({outgoing.id, incoming.id}):
            ledger_service.lock_transaction(session, row_id, skip_locked=True)
    ledger_service.lock_rows(session, (outgoing, incoming))
    for tx, other in ((outgoing, incoming), (incoming, outgoing)):
        # An open hand entry is a side too, beside a row that is not one (decision 242).
        entry = hand_entries.is_hand_entry(tx) and other.status != "expected"
        if (tx.status not in MATCHABLE_STATUSES and not entry) or tx.superseded_by is not None:
            # Replays land here: a confirmed merge already voided the originals.
            raise ledger_service.RowChanged(f"transaction {tx.id} is {tx.status}, not matchable")
        if _is_split(tx):
            raise LedgerError("a split transaction cannot be confirmed as a transfer")
        ledger_service.refuse_corrected(session, tx)
        # A trade's cash moves only with its trade (decision 103): voiding it
        # into a transfer would leave the trade's undo nothing to correct.
        ledger_service.refuse_trade_cash_lineage(
            session, tx, what="be linked as a transfer", claimed=claimed
        )
    out_leg, in_leg = _real_leg(outgoing), _real_leg(incoming)
    if out_leg is None or in_leg is None:
        raise LedgerError("both transactions need a single real-account leg")
    if out_leg.account_id == in_leg.account_id:
        raise LedgerError("transfer legs must be on different accounts")
    if remainder_category_ref is None and transfers._waiting_pair(
        session,
        outgoing,
        incoming,
        transfers._open_transfer_legs(session, account_id=out_leg.account_id)
        + transfers._open_transfer_legs(session, account_id=in_leg.account_id),
    ):
        raise ledger_service.RowChanged("the bank pair now fits an entered transfer")
    if recheck_selection:
        ids = (outgoing.id, incoming.id)
        holds = _transfer_holds(session, only=ids)
        live_matches = _live_matches_on_lineage(session, (outgoing, incoming))
        answers = transfers._account_answers(
            session, [row for row in (outgoing, incoming) if row.id not in holds]
        )
        if (
            any(row_id not in holds for row_id in live_matches)
            or transfers._account_answer_conflicts(answers.get(outgoing.id), in_leg.account_id)
            or transfers._account_answer_conflicts(answers.get(incoming.id), out_leg.account_id)
            or (outgoing.id in holds and holds[outgoing.id].pair_account_id != in_leg.account_id)
            or (incoming.id in holds and holds[incoming.id].pair_account_id != out_leg.account_id)
            or (len(holds) == 2 and any(hold.match.state == "confirmed" for hold in holds.values()))
            or ids in transfers._suppressed_pairs(session)
        ):
            raise ledger_service.RowChanged("the transfer pair changed after selection")
    out_amount, in_amount = Decimal(out_leg.amount), Decimal(in_leg.amount)
    if out_amount >= 0:
        raise LedgerError("outgoing leg must be negative")
    split = remainder_category_ref is not None
    if split and token is None:
        raise LedgerError("a split loan payment is confirmed explicitly, never automatically")
    if split and out_amount == -in_amount:
        raise LedgerError(
            f"the legs already cancel ({out_amount} / {in_amount}): confirm without "
            "remainder_category for an ordinary transfer"
        )
    if not split and out_amount != -in_amount:
        hint = (
            f"; if the {-(out_amount + in_amount)} difference is loan interest or fees, "
            "confirm with remainder_category (an expense category) to book it"
            if 0 < in_amount < -out_amount
            else ""
        )
        raise LedgerError(f"transfer legs must have opposite amounts{hint}")

    from_account = session.get(Account, out_leg.account_id)
    to_account = session.get(Account, in_leg.account_id)
    assert from_account is not None and to_account is not None
    status = (
        core.Status.POSTED
        if outgoing.status == "posted" and incoming.status == "posted"
        else core.Status.PENDING
    )
    description = f"Transfer: {outgoing.description or ''} / {incoming.description or ''}".strip()
    if remainder_category_ref is not None:
        merged = ledger_service.create_split_transfer(
            session,
            outgoing_account_ref=str(from_account.id),
            outgoing_amount=out_amount,
            incoming_account_ref=str(to_account.id),
            incoming_amount=in_amount,
            remainder_category_ref=remainder_category_ref,
            date=min(outgoing.date, incoming.date),
            description=description,
            requested_status=status,
            token=token,
            origin=origin,
            stable_id=outgoing.stable_id,
        )
    else:
        merged = ledger_service.create_transfer(
            session,
            from_account_ref=str(from_account.id),
            to_account_ref=str(to_account.id),
            amount=abs(out_amount),
            date=min(outgoing.date, incoming.date),
            description=description,
            requested_status=status,
            token=token,
            origin=origin,
            stable_id=outgoing.stable_id,
        )
    from purser import clearing, memos, tags

    # The outgoing identity survives; the transfer takes the incoming side's
    # memo when the outgoing had none (#1487), and its tags. Unlink gives
    # both back.
    memos.carry(
        session,
        source=incoming,
        survivor=merged,
        token_id=token.id if token is not None else None,
        reason={"transfer_id": str(merged.stable_id)},
    )
    tags.carry(
        session,
        source=incoming,
        survivor=merged,
        token_id=token.id if token is not None else None,
        reason={"transfer_id": str(merged.stable_id)},
    )
    clearing.carry_marks(
        session,
        source=incoming,
        survivor=merged,
        token_id=token.id if token is not None else None,
    )
    # Split-only keys, so the long-standing payload shape stays exact for
    # every ordinary transfer; the signal likewise rides only on auto-links.
    split_fields = _split_fields(merged)
    signal_field = {"signal": signal} if signal is not None else {}
    # Prior statuses ride on the event so unlink can resurrect each side
    # exactly as it was.
    prior_statuses = {
        "outgoing_status": outgoing.status,
        "incoming_status": incoming.status,
    }
    # Read before the originals are voided: what the bank lines settle — a
    # match on a row a correction replaced included, since the bank line
    # lives on in its replacement (#386 review).
    held = [
        match
        for matches in _live_matches_on_lineage(session, (outgoing, incoming)).values()
        for match in matches
    ]
    held.sort(key=lambda m: (m.created_at, m.id))
    for original in (outgoing, incoming):
        if original.status == "expected":
            rescind_expected_proposals(
                session, original.id, actor_token_id=token.id if token else None
            )
        original.status = "void"
        original.superseded_by = merged.id
    session.flush()
    # The funnel marked the merged transfer at min(dates); mark the voids
    # explicitly too so this stays correct if the ordering ever changes.
    balances.mark_dirty(session, min(outgoing.date, incoming.date))
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action=action,
        entity_type="transaction",
        entity_id=merged.id,
        after={
            "outgoing_id": str(outgoing.id),
            "incoming_id": str(incoming.id),
            "amount": str(abs(out_amount)),
            **({"incoming_amount": str(in_amount), **split_fields} if split_fields else {}),
            **signal_field,
        },
    )
    events.emit(
        session,
        type_=event_type,
        entity_type="transaction",
        entity_id=merged.id,
        payload={
            "outgoing_id": str(outgoing.id),
            "incoming_id": str(incoming.id),
            **prior_statuses,
            "pair_key": _pair_key(outgoing.id, incoming.id),
            **split_fields,
            **signal_field,
        },
        dedup_key=_pair_key(outgoing.id, incoming.id),
    )
    _carry_settlements(
        session,
        held=held,
        merged=merged,
        actor_token_id=token.id if token else None,
        skip_busy=skip_busy,
    )
    if plan is not None and due_entries.is_plan(plan):
        # A confirmed settlement can follow either bank line into the merge.
        settlements = _live_matches_on_lineage(session, (outgoing, incoming, merged))
        if all(_other_confirmed(matches) is None for matches in settlements.values()):
            e_input, p_input = _shared_perspective(plan, merged)
            _execute_match(
                session,
                expected=plan,
                posted_id=merged.id,
                score=core_matching.score(e_input, p_input).score,
                variance=p_input.amount - e_input.amount,
                token=token,
                auto=token is None,
                claimed=claimed,
            )
    suggestions_service.on_transfer_pair_merged(
        session,
        outgoing_id=outgoing.id,
        incoming_id=incoming.id,
        merged_id=merged.id,
        token_id=token.id if token else None,
        accepted=accepts_card,
        reason=card_reason or action,
        via_suggestion=via_suggestion,
    )
    return merged


def _carry_settlements(
    session: Session,
    *,
    held: list[Match],
    merged: Transaction,
    actor_token_id: uuid.UUID | None,
    skip_busy: bool = False,
) -> None:
    """A live match on a merged original follows its bank line into the
    merge (decision 65), so an expected is settled exactly once and never by
    a dead row:

    - **confirmed**, and the expected is a plain transfer between the merge's
      two accounts in the same direction: the match moves to the merge
      (``posted_id`` and the expected's ``superseded_by``) — the settlement
      stands, and the merge is matched, so no second expected can claim it.
      Any other confirmed match stays where it was decided.
    - **proposed**: rescinded (it names a row that no longer exists) and the
      expected is matched again at once through the ordinary matcher, which
      for an instance the merge covers is an auto match on the merge — except
      a pair a person sent back to review (``returned``), which is proposed
      again on the merge as it was (decision 220).

    Each match is changed only under its row's lock, in the state it was
    read in (#824 round 5): a match a person undid or rejected meanwhile is
    left as they left it. ``skip_busy`` (the auto-link pass, which may hold
    the balance watermark) never waits for the row: whoever holds it is
    deciding that match, and it stays where it was decided.
    """
    if not held:
        return
    sides = _transfer_sides(merged)
    assert sides is not None  # _confirm_transfer_pair just wrote a transfer shape
    _, out_leg, in_leg = sides
    rematch: list[Transaction] = []
    returned: list[Match] = []
    carried = False
    for match in held:
        expected = _load_tx(session, match.expected_id)
        try:
            still = _lock_matches(session, [match.id], state=match.state, skip_locked=skip_busy)
        except ledger_service.RowBusy:
            still = []
        if not still:
            continue
        if match.state == "proposed":
            match.state = "rejected"
            match.decided_by = actor_token_id
            session.flush()
            audit.record(
                session,
                actor_token_id=actor_token_id,
                action="match.rescind",
                entity_type="match",
                entity_id=match.id,
                after={
                    "expected_id": str(expected.id),
                    "posted_id": str(match.posted_id),
                    "rescinded_match_ids": [str(match.id)],
                    "reason": "transfer.merge",
                    "merged_id": str(merged.id),
                },
            )
            suggestions_service.on_proposal_closed(
                session,
                match,
                outcome=suggestions_service.STATUS_WITHDRAWN,
                actor_token_id=actor_token_id,
                reason="transfer.merge",
            )
            if match.review_reason == "returned":
                returned.append(match)
            else:
                rematch.append(expected)
            continue
        covered = _transfer_sides(expected)
        if (
            carried
            or covered is None
            or covered[0] is not core.TransferShape.PLAIN
            or (covered[1].account_id, covered[2].account_id)
            != (out_leg.account_id, in_leg.account_id)
        ):
            continue
        before = str(match.posted_id)
        match.posted_id = merged.id
        expected.superseded_by = merged.id
        session.flush()
        carried = True
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="match.carry",
            entity_type="match",
            entity_id=match.id,
            before={"posted_id": before},
            after={"posted_id": str(merged.id), "expected_id": str(expected.id)},
        )
    for match in returned:
        _propose_returned_again(session, match, merged, via="transfer.merge")
    for expected in rematch:
        _match_expected(session, expected)


def _pair_key(a: uuid.UUID, b: uuid.UUID) -> str:
    return f"{min(a, b)}:{max(a, b)}"


def confirm_transfer(
    session: Session,
    *,
    outgoing_id: uuid.UUID,
    incoming_id: uuid.UUID,
    token: ApiToken,
    remainder_category_ref: str | None = None,
) -> Transaction:
    """Explicit human/agent confirm of a transfer merge (write scope); see
    :func:`confirm_transfer_linked`, which also answers about its rule."""
    merged, _ = confirm_transfer_linked(
        session,
        outgoing_id=outgoing_id,
        incoming_id=incoming_id,
        token=token,
        remainder_category_ref=remainder_category_ref,
    )
    return merged


def confirm_transfer_linked(
    session: Session,
    *,
    outgoing_id: uuid.UUID,
    incoming_id: uuid.UUID,
    token: ApiToken,
    remainder_category_ref: str | None = None,
    via_suggestion: uuid.UUID | None = None,
    create_rule: bool = False,
    link_earlier: bool = False,
    confirm_links: int | None = None,
) -> "tuple[Transaction, LinkOutcome]":
    """Explicit human/agent confirm of a transfer merge (write scope), and
    the transfer_link rule it offers (decision 241, ``link_rules.apply``):
    created when ``create_rule`` (going forward from the pair's date, or with
    ``link_earlier`` and ``confirm_links`` over all history), otherwise
    whether the pattern repeats.

    ``via_suggestion`` is the transfer_pair card being accepted (#386): the
    merge leaves that card to ``suggestions.decide``, which records the merge
    as what it produced.

    With ``remainder_category_ref`` the pair is a split loan payment (DESIGN
    §3.3, decision 62): the unequal bank legs stay exact and the difference
    books to that interest/fee category. A blank ref means "none" — clients
    (and agents) send ``""`` for an omitted optional string. No rule links
    that shape."""
    from purser import link_rules

    if not security.can_write(token.scopes):
        raise LedgerError("confirming a transfer requires write scope")
    link_rules.check_flags(create_rule=create_rule, link_earlier=link_earlier)
    # A row the categorize pass (or an edit) corrected since the caller read
    # it lives on in its replacement, a pending the bank posted in its posted
    # successor: the same bank line, so the confirm acts on that (#386
    # review) — merging the original would count it twice. The one forward
    # walk a reject and a card's decision follow too.
    heads = bank_lineage.current_rows(session, (outgoing_id, incoming_id))
    outgoing = _load_tx(session, heads[outgoing_id])
    incoming = _load_tx(session, heads[incoming_id])
    remainder_category = (remainder_category_ref or "").strip() or None
    # Drafted before the link: the rows are voided into it after.
    draft = (
        link_rules.draft(session, [outgoing.id, incoming.id])
        if remainder_category is None
        else None
    )
    merged: Transaction | None = None
    if remainder_category is None:
        # One of the two is a transfer waiting for its other side: the bank
        # row joins it (decision 196), whatever the dates.
        from purser import transfers  # function-local: transfers imports this module

        merged = transfers.join_waiting_side(
            session, a=outgoing, b=incoming, token=token, via_suggestion=via_suggestion
        )
        # Two bank rows that are an entered transfer's two sides join it,
        # as the auto-link pass joins them under When certain (decision 404).
        entered = (
            transfers.entered_pair_transfer(session, outgoing, incoming) if merged is None else None
        )
        if entered is not None:
            merged = transfers.join_pair_to_entry(
                session,
                transfer=entered,
                rows=(outgoing, incoming),
                token=token,
                via_suggestion=via_suggestion,
            )
    if merged is None:
        merged = _confirm_transfer_pair(
            session,
            outgoing=outgoing,
            incoming=incoming,
            token=token,
            remainder_category_ref=remainder_category,
            via_suggestion=via_suggestion,
            accepts_card=True,
        )
    outcome = link_rules.apply(
        session,
        draft,
        linked={"transaction_id": str(merged.id)},
        token=token,
        create_rule=create_rule,
        link_earlier=link_earlier,
        confirm_links=confirm_links,
    )
    return merged, outcome


def _split_fields(tx: Transaction) -> dict[str, str]:
    """``remainder`` / ``remainder_category`` of a split loan payment (decision
    62); empty for every other row, so ordinary payloads keep their shape."""
    from purser import transfers

    leg = transfers.split_remainder(tx)
    if leg is None:
        return {}
    return {"remainder": str(Decimal(leg.amount)), "remainder_category": leg.account.path}


def transfer_confirmation(
    session: Session, merged: Transaction, outcome: "LinkOutcome | None" = None
) -> dict[str, Any]:
    """What a confirm returns, on REST and MCP alike: the merged id, plus —
    for a split loan payment only — the remainder and the category it booked
    to, so the caller sees exactly what was recorded without a second read;
    plus what the link answers about its rule (decision 241): ``rule_id``
    and ``linked_by_rule`` when one was made, ``repeats`` and the drafted
    ``rule`` when the pattern repeats, ``covered_by`` when a rule already
    covers the pair."""
    out: dict[str, Any] = {"merged_transaction_id": str(merged.id), **_split_fields(merged)}
    if outcome is not None:
        out.update(outcome.fields(session))
    return out


def run_matching_job() -> None:
    """Scheduled daily matching pass (worker/serve job).

    Runs right after the morning feed sync so freshly imported rows are
    matched against expecteds before late-bill aging and forecasts read them.
    Never raises: failures are rolled back and logged for the scheduler.
    """
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        try:
            # A row that is exactly and only the other side of a split's
            # unbacked line is attached first (decision 180), so a
            # contribution is never offered to a bill before its split line.
            from purser import split_backing

            attached = split_backing.settle_arrivals(session)
            deferred: set[uuid.UUID] = set()
            stats = run_matching(session, actor_token_id=None, deferred_entry_ids=deferred)
            stats["split_backing_attached"] = attached
            # Sweep for transfers whose counterpart arrived through another
            # source (manual entry, other connection) since the last import.
            from purser import transfers

            stats.update(transfers.auto_link_pass(session))
            # What the sweep left unlinked: the inbox's transfer_pair cards
            # and the transfer.candidate events (#386).
            stats.update(transfers.sync_candidate_suggestions(session))
            from purser import splits

            stats.update(splits.sync_split_suggestions(session))
            stats.update(split_backing.sync_cards(session))
            session.commit()
            due_entries.run_job(deferred=deferred)
            log.info("scheduled matching complete", **stats)
        except Exception:
            session.rollback()
            log.exception("scheduled matching failed")
