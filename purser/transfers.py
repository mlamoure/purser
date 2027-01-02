"""Deterministic transfer auto-linking (DESIGN §5).

Two phases, run after every import and in the daily matching sweep:

1. **Absorb** — a newly imported one-sided row that matches an existing
   transfer's *unbacked* leg (same account, same amount, inside the date
   window, and carrying a transfer-style name signal) is voided into that
   transfer. This is how the far side of a manually converted transfer is
   claimed when the bank finally reports it, instead of duplicating.
2. **Pair-link** — opposite-amount pairs on different accounts inside the
   window that carry a signal — their text names the transfer (keyword
   token or counterparty account name), an active ``transfer_link`` rule
   declares the pair, or a transfer schedule's instance covers it (decision
   65) — are merged automatically with a system actor. Pairs matching on
   amount+date alone stay confirm-first candidates. A bank leg the matcher
   already holds for an expected transfer still pairs with that transfer's
   other side, and the settlement follows it into the merge.

An active ``transfer_link`` rule stands in for the name signal on the account
pair it declares, and may give that pair its own date window (decision 66).
``plan_auto_links`` is the selection; ``auto_link_pass`` executes it and the
rule activation confirm counts it.

Never unlogged: every merge/absorb writes an audit row and emits an event,
the register shows the link, and unlink resurrects the originals. Pairs a
human explicitly unlinked or rejected ("not a transfer", #386) are
suppressed from the AUTO paths only — an explicit confirm or convert can
always link them. A bank row joins a transfer's waiting side by exact amount
and date alone (decision 196), and a pair or a join is made on its own only
when it is the only fit of both its sides (decisions 196, 205). Under the
household option "Recommend" (``appsettings.auto_match``, decision 186) the
pass links and absorbs nothing: every pair and every join is a card.

What the pass leaves unlinked are the confirm-first candidates.
``sync_candidate_suggestions`` runs after every pass (the SimpleFIN and
QIF/CSV imports, the daily job): a candidate whose newer leg is recent gets a ``transfer_pair``
card in the suggestions inbox and its one ``transfer.candidate`` event, and
a card whose pair stopped being a candidate is withdrawn.
"""

import contextlib
import re
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date as date_type
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, Numeric, any_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session, aliased, object_session, selectinload

from purser import appsettings, audit, balances, clock, events, hand_entries, locks, matching, voids
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser import suggestions as suggestions_service
from purser.admin import security
from purser.core import ledger as core
from purser.core import matching as core_matching
from purser.core.nearest import NearestByDay
from purser.core.numkey import number_key
from purser.db import id_in
from purser.ledger import LedgerError
from purser.logging import get_logger
from purser.models import (
    Account,
    ApiToken,
    AuditLog,
    Event,
    Match,
    Posting,
    RawFetch,
    Schedule,
    Suggestion,
    Transaction,
)

if TYPE_CHECKING:
    from purser.rules import DeclaredPair

log = get_logger(__name__)


def _window() -> timedelta:
    """The household's transfer window (decision 195). A transfer_link rule
    may set its own for the pair it declares (decision 66); everything else —
    including explicit conversions — pairs within this one."""
    return timedelta(days=appsettings.transfer_window_days())


def _signal_text(tx: Transaction) -> str:
    payee = tx.payee.name if tx.payee else ""
    return f"{payee} {tx.description or ''}"


def _unlinked_pairs(session: Session) -> set[tuple[uuid.UUID, uuid.UUID]]:
    """The rows a person separated by undoing a merge or a join."""
    # pair_key moved to the plaintext dedup_key column (#137): the payload is
    # now encrypted, so a JSONB projection can't read it.
    rows = session.execute(
        select(Event.dedup_key).where(Event.type == "transfer.unlinked")
    ).scalars()
    pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for key in rows:
        if key:
            low, high = key.split(":")
            pairs.add((uuid.UUID(low), uuid.UUID(high)))
    # A join a person undid: the transfer and the row it gave back.
    for transfer_id, key in _unlinked_absorbs(session):
        with contextlib.suppress(ValueError):  # a content hash names no row
            pairs.add((uuid.UUID(transfer_id), uuid.UUID(key)))
    return pairs


def _suppressed_pairs(session: Session) -> matching.LineagePairs:
    """The pairs no AUTO path may link (#386): the ones a human unlinked,
    and the ones a human rejected as "not a transfer" (a transfer_pair
    suggestion) — by bank line, so a correction of either row (the
    categorize pass corrects most posted rows) or a pending posting since
    leaves the pair suppressed (#386 review). Used by both stages of
    ``plan_auto_links`` — so a transfer_link rule's projected count, decision
    66, still equals what the pass links — by an automatic conversion's
    counterpart and absorb target (``_counterpart_in``,
    ``_absorb_target_for_convert``) and by the candidate list. Explicit
    confirm and convert ignore it: a person can always link a pair."""
    stored: dict[tuple[uuid.UUID, uuid.UUID], uuid.UUID | None] = dict.fromkeys(
        _unlinked_pairs(session)
    )
    stored.update(suggestions_service.rejected_transfer_pair_rows(session))
    return matching.lineage_pairs(session, stored)


class SuppressedPairs:
    """``_suppressed_pairs`` kept across one pass (#386 review): the
    categorize pass and a rule's apply-history hand one of these to every
    machine answer they check and apply, instead of re-reading the memory per
    row. Read on first use: a pass that never meets an '[account]' answer
    never reads it.

    Nothing a pass does rejects or unlinks a pair, but a correction does mint
    a replacement row, which the read did not map to its lineage: a rejected
    pair seen through that row would match no key and could be linked. So
    every write that mints a row (``categorize._apply_category``) calls
    ``forget`` with the row it replaced, and when that row is one the memory
    holds, the next check reads the memory again (#497 review). Any other
    row's replacement can match no remembered pair, so the read stands."""

    def __init__(self) -> None:
        self._pairs: matching.LineagePairs | None = None

    def get(self, session: Session) -> matching.LineagePairs:
        if self._pairs is None:
            self._pairs = _suppressed_pairs(session)
        return self._pairs

    def forget(self, replaced: uuid.UUID) -> None:
        if self._pairs is not None and replaced in self._pairs.root_of:
            self._pairs = None


def _unlinked_absorbs(session: Session) -> set[tuple[str, str]]:
    """(transfer_id, bank line) pairs a human explicitly unlinked: the line
    as the clone's content hash, and as the clone's id — a clone of a
    replacement has no hash (#386 review). ``_absorb_unlinked`` reads it."""
    suppressed: set[tuple[str, str]] = set()
    rows = session.execute(select(Event.payload).where(Event.type == "transfer.unlinked")).scalars()
    for payload in rows:
        transfer_id = payload.get("transfer_id")
        if not transfer_id:
            continue
        for resurrected in payload.get("resurrected", []):
            for key in (resurrected.get("content_hash"), resurrected.get("id")):
                if key:
                    suppressed.add((transfer_id, key))
    return suppressed


def _absorb_unlinked(
    suppressed: set[tuple[str, str]], transfer: Transaction, row: Transaction
) -> bool:
    """A human unlinked ``row``'s bank line from ``transfer``."""
    return any(
        (str(transfer.id), key) in suppressed for key in (row.content_hash, str(row.id)) if key
    )


def _conversion_sources(
    session: Session, transfer_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """The bank rows each transfer stands for, beside itself. A posted row
    converted to ``[account]`` can be corrected again after conversion. Walk
    back through complete correction pairs to keep the original bank row
    (a pending row converts in place and keeps its id). Thus an
    absorb into that transfer links the original with the absorbed row: a
    pair a human rejected or unlinked must block it (#386 review)."""
    ids = list(transfer_ids)
    sources: dict[uuid.UUID, set[uuid.UUID]] = {tid: {tid} for tid in ids}
    if not ids:
        return sources
    reversal = aliased(Transaction)
    chain = (
        select(Transaction.id.label("transfer_id"), reversal.reverses_id.label("source_id"))
        .join(reversal, reversal.id == Transaction.reverses_id)
        .where(id_in(Transaction.id, ids), reversal.reverses_id.is_not(None))
        .cte("conversion_sources", recursive=True)
    )
    chain = chain.union(
        select(chain.c.transfer_id, reversal.reverses_id)
        .join(Transaction, Transaction.id == chain.c.source_id)
        .join(reversal, reversal.id == Transaction.reverses_id)
        .where(reversal.reverses_id.is_not(None))
    )
    for transfer_id, source_id in session.execute(select(chain)):
        sources[transfer_id].add(source_id)
    return sources


def _pair_suppressed(
    row_id: uuid.UUID,
    transfer_id: uuid.UUID,
    sources: dict[uuid.UUID, set[uuid.UUID]],
    suppressed_pairs: matching.LineagePairs,
) -> bool:
    """Absorbing ``row_id`` into ``transfer_id`` would link a suppressed pair."""
    return any(
        (source, row_id) in suppressed_pairs for source in sources.get(transfer_id, {transfer_id})
    )


class SameFileImport:
    """Whether a row and a transfer were created by ONE file import (#848).

    A file import (QIF, CSV, a Quicken data file) books the transfers its
    file pairs and the rows it does not, and the file's own balance counts
    every one of them: a row of that import beside a transfer of the same
    import is another register row, never the bank's copy of the transfer.
    Absorbing it voided money the file holds. The rows one import creates
    share their ``created_at``: one import is one database transaction, and
    ``created_at`` defaults to ``now()``, its start. Each side is read at its
    lineage root, so a correction since (the categorize pass corrects most
    posted rows) changes nothing: the transfer through its correction chain,
    the row through its bank line's lineage. Only rows whose root is a file
    import's (origin ``import`` without a source fetch: never a feed row)
    qualify. Rows of another import, a feed's and a person's are absorbed as
    before. Lookups are lazy and cached: only rows that have a candidate
    open leg are ever asked about."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._stamp: dict[uuid.UUID, datetime | None] = {}

    def _load(self, ids: dict[uuid.UUID, uuid.UUID]) -> None:
        """``ids`` maps each row to its root; caches the root's import stamp."""
        if not ids:
            return
        roots = {
            root_id: (origin, fetch_id, created_at)
            for root_id, origin, fetch_id, created_at in self._session.execute(
                select(
                    Transaction.id,
                    Transaction.origin,
                    Transaction.source_fetch_id,
                    Transaction.created_at,
                ).where(Transaction.id.in_(set(ids.values())))
            ).all()
        }
        for row_id, root_id in ids.items():
            origin, fetch_id, created_at = roots.get(root_id, (None, None, None))
            self._stamp[row_id] = (
                created_at if origin == core.Origin.IMPORT.value and fetch_id is None else None
            )

    def __call__(self, row: Transaction, transfer: Transaction) -> bool:
        if row.id not in self._stamp:
            self._load(bank_lineage.lineage_roots(self._session, [row.id]))
        if transfer.id not in self._stamp:
            self._load(bank_lineage.correction_roots(self._session, [transfer.id]))
        stamp = self._stamp[row.id]
        return stamp is not None and stamp == self._stamp[transfer.id]


@dataclass
class _OpenLeg:
    """An unbacked side of a live transfer — absorb phase target."""

    transfer: Transaction
    account_id: uuid.UUID
    amount: Decimal
    counterparty_account_id: uuid.UUID
    counterparty_name: str
    entry_window: int | None = None
    # Whether a row was already merged or absorbed into this side, a bank
    # row or a hand row (decision 242): a hand row fits only a side with
    # none, so one side never takes two of them; a bank row still fits a
    # side that only a hand row filled (decision 196).
    has_original: bool = False
    first_entry_receipt: bool = False


_Sides = tuple[_OpenLeg, _OpenLeg]  # one transfer's outgoing and incoming side
_LegIndex = dict[tuple[uuid.UUID, Decimal | date_type], list[_OpenLeg]]


def _index_waiting_sides(legs: list[_OpenLeg]) -> _LegIndex:
    indexed: _LegIndex = {}
    for leg in legs:
        terms = leg.transfer.entry_terms
        if leg.first_entry_receipt and terms is not None:
            early = int(terms.get("timing_early_days", terms["match_days"]))
            late = int(terms.get("timing_late_days", terms["match_days"]))
            for gap in range(-early, late + 1):
                day = leg.transfer.date + timedelta(days=gap)
                indexed.setdefault((leg.account_id, day), []).append(leg)
        else:
            indexed.setdefault((leg.account_id, leg.amount), []).append(leg)
    return indexed


def _indexed_legs(index: _LegIndex, row: Transaction, real: Posting) -> list[_OpenLeg]:
    return [
        *index.get((real.account_id, Decimal(real.amount)), []),
        *index.get((real.account_id, row.date), []),
    ]


def _feed_receipt(session: Session, row: Transaction) -> bool:
    if row.source_fetch_id is not None:
        return True
    root_id = bank_lineage.correction_roots(session, [row.id])[row.id]
    return (
        root_id != row.id
        and session.scalar(select(Transaction.source_fetch_id).where(Transaction.id == root_id))
        is not None
    )


def _entry_receipt_fits(
    session: Session,
    transfer: Transaction,
    row: Transaction,
    account_id: uuid.UUID,
    *,
    paired_with: Transaction | None = None,
) -> bool:
    """Whether a one-sided bank row meets every criterion of a scheduled
    transfer on ``account_id``. With ``paired_with``, the row the transfer's
    other account sent, the two are judged as the transfer they will be."""
    wanted = matching._wanted(session, transfer, account_id)
    if wanted is None:
        return False
    scored = matching._judge(session, wanted, row, linked_with=paired_with)
    return scored is not None and scored.tier is core_matching.Tier.AUTO


def _takes_first_receipt(transfer: Transaction, *, backed: bool) -> bool:
    terms = transfer.entry_terms
    return (
        terms is not None
        and transfer.status == "pending"
        and not backed
        and not terms["amount_adopted"]
    )


def _waiting_fit(
    session: Session,
    leg: _OpenLeg,
    row: Transaction,
    real: Posting,
    hand: Collection[uuid.UUID],
) -> bool:
    if not _side_takes(leg, row, hand) or real.account_id != leg.account_id:
        return False
    if leg.transfer.entry_terms is not None:
        if not _feed_receipt(session, row):
            return False
        if leg.first_entry_receipt:
            return _entry_receipt_fits(session, leg.transfer, row, leg.account_id)
    return Decimal(real.amount) == leg.amount


def _waiting_pair(
    session: Session, outgoing: Transaction, incoming: Transaction, legs: list[_OpenLeg]
) -> bool:
    """Opposite receipts can be two sides of the same entered transfer."""
    out = matching._real_leg(outgoing)
    inc = matching._real_leg(incoming)
    if out is None or inc is None or out.amount != -inc.amount:
        return False
    by_account = {(leg.transfer.id, leg.account_id) for leg in legs}
    for row, real, other, far in ((outgoing, out, incoming, inc), (incoming, inc, outgoing, out)):
        for leg in legs:
            if (
                leg.first_entry_receipt
                and leg.account_id == real.account_id
                and leg.counterparty_account_id == far.account_id
                and (leg.transfer.id, far.account_id) in by_account
                and _waiting_fit(session, leg, row, real, ())
                and abs((leg.transfer.date - other.date).days) <= appsettings.transfer_window_days()
                and _feed_receipt(session, other)
            ):
                return True
    return False


def _manual_sides(legs: list[_OpenLeg]) -> dict[tuple[uuid.UUID, uuid.UUID, Decimal], list[_Sides]]:
    """The manual transfers still waiting for both their bank rows, as their
    (outgoing, incoming) sides, by the two accounts and the amount."""
    by_transfer: dict[uuid.UUID, list[_OpenLeg]] = {}
    for leg in legs:
        if hand_entries.entered_by_hand(leg.transfer):
            by_transfer.setdefault(leg.transfer.id, []).append(leg)
    found: dict[tuple[uuid.UUID, uuid.UUID, Decimal], list[_Sides]] = {}
    for sides in by_transfer.values():
        if len(sides) == 2:
            out, inc = sorted(sides, key=lambda leg: leg.amount)
            found.setdefault((out.account_id, inc.account_id, inc.amount), []).append((out, inc))
    return found


def _joins_an_entered_pair(
    session: Session, outgoing: Transaction, incoming: Transaction, legs: list[_OpenLeg]
) -> bool:
    """Whether a candidate joins a bank row to an entered transfer alone
    while the transfer's other account holds the bank row that, with it, is
    that transfer's two sides (``_waiting_pair``, decision 404)."""
    transfer, row = (outgoing, incoming) if is_transfer_shaped(outgoing) else (incoming, outgoing)
    real = matching._real_leg(row)
    if transfer.entry_terms is None or real is None or is_transfer_shaped(row):
        return False
    far = next((p for p in matching._real_legs(transfer) if p.account_id != real.account_id), None)
    if far is None:
        return False
    others = matching._candidates_for(
        session,
        far.account_id,
        transfer.date,
        ledger_service.trade_cash_lineage_set(session),
        days=appsettings.transfer_window_days(),
    )
    own = [leg for leg in legs if leg.transfer.id == transfer.id]
    for other in others:
        if len(matching._real_legs(other)) != 1:
            continue
        pair = (row, other) if Decimal(real.amount) < 0 else (other, row)
        if _waiting_pair(session, *pair, own):
            return True
    return False


def entered_pair_transfer(
    session: Session, outgoing: Transaction, incoming: Transaction
) -> Transaction | None:
    """The entered scheduled transfer whose two waiting sides the bank pair
    fits (``_waiting_pair``), or None (decision 404). Under When certain
    the auto-link pass joins such a pair into it on its own; a person's
    confirm of the pair joins it the same way (``join_pair_to_entry``)."""
    out = matching._real_leg(outgoing)
    inc = matching._real_leg(incoming)
    if out is None or inc is None:
        return None
    legs = [
        leg
        for account_id in (out.account_id, inc.account_id)
        for leg in _open_transfer_legs(session, account_id=account_id)
        if leg.transfer.entry_terms is not None
    ]
    # The earlier occurrence first, whatever order the database returns
    # (decision 214): a payment settles the oldest due occurrence first.
    transfers = sorted(
        {leg.transfer.id: leg.transfer for leg in legs}.values(),
        key=lambda t: (t.date, str(t.id)),
    )
    for transfer in transfers:
        own = [leg for leg in legs if leg.transfer.id == transfer.id]
        if _waiting_pair(session, outgoing, incoming, own):
            return transfer
    return None


def join_pair_to_entry(
    session: Session,
    *,
    transfer: Transaction,
    rows: tuple[Transaction, Transaction],
    token: ApiToken,
    via_suggestion: uuid.UUID | None = None,
) -> Transaction:
    """A person's or an agent's confirm of a bank pair that fits an entered
    transfer's two waiting sides (decision 404): each row joins its side
    (``join_waiting_side``), the first receipt first, as the auto-link pass
    joins them under When certain, so the occurrence is settled once, at
    the bank's amount, by both bank rows. Refused, writing nothing, when the
    first row fits neither side."""
    # ``join_waiting_side`` answers None only when neither row is a
    # transfer; ``transfer`` is one, so each join returns it (or raises).
    first, second = rows
    try:
        join_waiting_side(session, a=transfer, b=first, token=token, via_suggestion=via_suggestion)
    except LedgerError:
        first, second = second, first
        join_waiting_side(session, a=transfer, b=first, token=token, via_suggestion=via_suggestion)
    session.flush()
    join_waiting_side(session, a=transfer, b=second, token=token, via_suggestion=via_suggestion)
    return transfer


def plan_for_bank_pair(
    session: Session, outgoing: Transaction, incoming: Transaction, *, skip_locked: bool
) -> Transaction | None:
    """Lock a uniquely eligible plan before its two bank rows merge."""
    from purser import due_entries

    out = matching._real_leg(outgoing)
    inc = matching._real_leg(incoming)
    if (
        out is None
        or inc is None
        or out.amount != -inc.amount
        or outgoing.status != "posted"
        or incoming.status != "posted"
    ):
        return None
    accounts = (out.account_id, inc.account_id)
    window = timedelta(days=core_matching.DATE_WINDOW_DAYS)
    candidates = session.scalars(
        select(Transaction)
        .join(Schedule, Schedule.id == Transaction.schedule_id)
        .options(selectinload(Transaction.postings).selectinload(Posting.account))
        .where(
            Schedule.account_id.in_(accounts),
            Schedule.counterparty_account_id.in_(accounts),
            Schedule.status == "active",
            Transaction.status == "expected",
            Transaction.superseded_by.is_(None),
            Transaction.date.between(
                min(outgoing.date, incoming.date) - window,
                max(outgoing.date, incoming.date) + window,
            ),
        )
    ).all()

    def fits(plan: Transaction) -> bool:
        return (
            is_transfer_shaped(plan)
            and (
                _entry_receipt_fits(session, plan, outgoing, out.account_id, paired_with=incoming)
                or _entry_receipt_fits(
                    session, plan, incoming, inc.account_id, paired_with=outgoing
                )
            )
            and not {outgoing.id, incoming.id} & matching._rejected_rows(session, plan)
            and session.scalar(
                select(Match.id).where(
                    Match.expected_id == plan.id,
                    Match.state == "proposed",
                    Match.review_reason == "returned",
                )
            )
            is None
        )

    eligible = [plan for plan in candidates if fits(plan)]
    if len(eligible) != 1:
        return None
    plan = eligible[0]
    assert plan.schedule_id is not None
    owner = due_entries.lock_schedule(session, plan.schedule_id, skip_locked=skip_locked)
    if owner is None:
        raise ledger_service.RowBusy("the transfer schedule is held by another writer")
    plan = ledger_service.lock_transaction(session, plan.id, skip_locked=skip_locked)
    if not due_entries.is_plan(plan) or owner.status != "active" or not fits(plan):
        raise ledger_service.RowChanged("the transfer plan changed before it matched")
    return plan


def lock_transfer_accounts(
    session: Session,
    rows: Collection[Transaction],
    *,
    also: Collection[uuid.UUID] = (),
    skip_locked: bool = False,
) -> None:
    ids = {*also, *(p.account_id for tx in rows for p in tx.postings if not p.account.is_virtual)}
    if len(locks.lock_accounts(session, ids, skip_locked=skip_locked)) != len(ids):
        raise ledger_service.RowBusy("a transfer account is held by another writer")


def _plain_shape_clause() -> ColumnElement[bool]:
    """SQL test of what ``is_transfer_shaped`` needs before it looks at the
    accounts: not a split, exactly two postings, neither on a virtual account,
    and amounts that cancel. Never rejects a row the exact check accepts.
    Correlated with the enclosing query's ``transactions``."""
    own = Posting.transaction_id == Transaction.id
    count = select(func.count()).where(own).correlate(Transaction).scalar_subquery()
    total = select(func.sum(Posting.amount)).where(own).correlate(Transaction).scalar_subquery()
    virtual = (
        select(Posting.id)
        .join(Account, Account.id == Posting.account_id)
        .where(own, Account.is_virtual.is_(True))
        .correlate(Transaction)
        .exists()
    )
    return (Transaction.split_account_id.is_(None)) & (count == 2) & (total == 0) & ~virtual


def _open_transfer_legs(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    among: Collection[uuid.UUID] | None = None,
    entered_only: bool = False,
) -> list[_OpenLeg]:
    """Legs of live chain-head transfers that no voided import backs yet —
    of every transfer, or only of those with a leg on ``account_id`` (one
    conversion's absorb target, #386 review: not the whole ledger's), or
    only of the transfers ``among`` names (a narrowed plan's), or only of
    the entered transfers (``entry_terms``) when ``entered_only``.

    Loads the live chain-head transactions the PLAIN transfer shape can fit
    (``_plain_shape_clause``, a superset test in SQL: a ledger is mostly
    one-sided rows) and filters to the exact shape in Python, which keeps it
    to two queries for the whole phase. A split loan payment is never an
    absorb target: its unequal legs were both claimed from bank rows when it
    was confirmed.
    """
    rows = list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                # A prefix rule reads the waiting transfer's payee name.
                selectinload(Transaction.payee),
            )
            .where(
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                bank_lineage.chain_head_clause(),
                ~matching.trade_cash_clause(),
                _plain_shape_clause(),
                *((Transaction.entry_terms.is_not(None),) if entered_only else ()),
                *(
                    ()
                    if account_id is None
                    else (
                        Transaction.id.in_(
                            select(Posting.transaction_id).where(Posting.account_id == account_id)
                        ),
                    )
                ),
                *(() if among is None else (id_in(Transaction.id, among),)),
            )
        ).scalars()
    )
    transfers = [t for t in rows if is_transfer_shaped(t)]
    if not transfers:
        return []
    backed: set[tuple[uuid.UUID, uuid.UUID]] = set()  # (transfer_id, account_id)
    # Backing means "this bank line is accounted for": a child still merged
    # into the transfer (an unlinked one points at its clone instead, #386
    # review) that IS a bank line — a row still holding its content hash, or
    # a hashless row whose lineage holds an import row (a replacement: the
    # hash stays on the corrected original; a clone of one). An import row
    # without its hash was unlinked before unlink re-pointed originals: it
    # backs nothing, as before. Voided manual originals never back (the
    # bank's own rows for that transfer should still be absorbed), and an
    # expected the transfer settles is no original at all.
    children = list(
        session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(
                Transaction.superseded_by.in_([t.id for t in transfers]),
                Transaction.status == "void",
                linked_original_clause(),
            )
        ).scalars()
    )
    lines = matching.bank_line_ids(
        session, [c for c in children if c.content_hash is None and c.origin != "import"]
    )
    for child in (c for c in children if c.content_hash is not None or c.id in lines):
        for p in child.postings:
            if not p.account.is_virtual and child.superseded_by is not None:
                backed.add((child.superseded_by, p.account_id))
    backed |= _converted_bank_lines(session, transfers)
    filled = {
        (child.superseded_by, p.account_id)
        for child in children
        for p in child.postings
        if not p.account.is_virtual and child.superseded_by is not None
    }
    entry_days = appsettings.entry_match_days()
    legs: list[_OpenLeg] = []
    bank_backed = {tx_id for tx_id, _ in backed}
    for t in transfers:
        for leg in t.postings:
            if (t.id, leg.account_id) in backed:
                continue
            if leg.account.closed_at is not None:
                continue  # a closed account leaves the absorb pool (DESIGN §3.4)
            if t.entry_terms is not None and leg.account.connection_id is None:
                continue
            other = next(p for p in t.postings if p is not leg)
            legs.append(
                _OpenLeg(
                    transfer=t,
                    account_id=leg.account_id,
                    amount=Decimal(leg.amount),
                    counterparty_account_id=other.account_id,
                    counterparty_name=other.account.name,
                    entry_window=(
                        entry_days
                        if t.status == "pending"
                        and t.schedule_id is None
                        and t.origin in hand_entries.HAND_ENTRY_ORIGINS
                        and hand_entries.sends_own_rows(leg.account)
                        and not hand_entries.sends_own_rows(other.account)
                        and (t.id, other.account_id) not in backed
                        else None
                    ),
                    has_original=(t.id, leg.account_id) in filled,
                    first_entry_receipt=_takes_first_receipt(t, backed=t.id in bank_backed),
                )
            )
    return legs


def _side_takes(leg: _OpenLeg, row: Transaction, hand: Collection[uuid.UUID]) -> bool:
    """Whether ``row`` may join this waiting side at all (decision 242): a
    bank row any unbacked side; a hand row only a side no row was merged or
    absorbed into yet; an open hand entry none (it moves no money until it
    is linked as a pair)."""
    if row.status == "expected":
        return False
    return row.id not in hand or not leg.has_original


def _emit_converted(
    session: Session,
    *,
    transfer: Transaction,
    own_account_id: uuid.UUID,
    target: Account,
    automated: bool | None = None,
) -> None:
    """``transfer.converted``: a row became a transfer to ``target`` through
    the '[account]' sugar. ``dedup_key`` is the account the row was on, in
    plain text — the durable record of which side a pending row converted in
    place is the bank's own (``_converted_bank_lines``; the audit row is
    pruned, events are not, #386 review)."""
    own = session.get(Account, own_account_id)
    events.emit(
        session,
        type_="transfer.converted",
        entity_type="transaction",
        entity_id=transfer.id,
        payload={
            "transfer_id": str(transfer.id),
            "account": own.path if own is not None else None,
            "counterparty_account": target.path,
            **({"automated": automated} if automated is not None else {}),
        },
        dedup_key=str(own_account_id),
    )


def _converted_bank_lines(
    session: Session, transfers: list[Transaction]
) -> set[tuple[uuid.UUID, uuid.UUID]]:
    """(transfer_id, account_id) legs a converted bank row backs itself (#386
    review): a bank row converted to '[account]' IS that account's bank line,
    so its own side was never open — reading it open voided the next real
    same-amount row on that account into the transfer, and that row was gone
    from the ledger. A manual row converted the same way backs nothing: the
    bank's own row for it should still be absorbed.

    - Posted, the conversion is a reversal + a transfer-shaped replacement;
      the reversal names the converted row (``_conversion_sources``).
    - Pending, the row is converted in place: the transfer is the bank row
      itself, and its own side is the account it was on (``_own_sides``).
      A QIF/CSV transfer, imported whole, backs nothing here: its legs are
      backed by what is absorbed into them."""
    if not transfers:
        return set()
    sides = {t.id: {p.account_id for p in t.postings} for t in transfers}
    backed: set[tuple[uuid.UUID, uuid.UUID]] = set()
    sources = _conversion_sources(session, list(sides))
    originals = {source for t_id, ids in sources.items() for source in ids if source != t_id}
    in_place = [t for t in transfers if t.origin == "import"]
    if originals:
        rows = list(
            session.execute(
                select(Transaction)
                .options(selectinload(Transaction.postings).selectinload(Posting.account))
                .where(Transaction.id.in_(originals))
            ).scalars()
        )
        bank_lines = matching.bank_line_ids(session, rows)
        account_of = {
            tx.id: leg.account_id
            for tx in rows
            if tx.id in bank_lines and (leg := matching._real_leg(tx)) is not None
        }
        for t_id, ids in sources.items():
            for source in ids - {t_id}:
                account = account_of.get(source)
                if account is not None and account in sides[t_id]:
                    backed.add((t_id, account))
        # A pending conversion edits the import itself. After a rename its
        # conversion event still names that earlier, two-sided row.
        in_place.extend(t for t in rows if t.origin == "import" and is_transfer_shaped(t))
    if in_place:
        own = _own_sides(
            session, in_place, {t.id: {p.account_id for p in t.postings} for t in in_place}
        )
        for t_id, ids in sources.items():
            for source in ids & own.keys():
                backed |= {(t_id, account) for account in own[source] & sides[t_id]}
    return backed


def _own_sides(
    session: Session, in_place: list[Transaction], sides: dict[uuid.UUID, set[uuid.UUID]]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """The account each import-origin transfer was on before a conversion
    made it one, by what records it (#386 review): its newest
    ``transfer.converted`` event (durable); for a conversion older than that
    event, its newest ``transfer.convert`` audit row (the account before and
    after) while the audit retention keeps it; failing both, the one leg on
    an account of the connection its feed row came from. A transfer none of
    these names — a QIF/CSV transfer imported whole, or an old conversion
    whose two accounts share a connection — backs nothing."""
    ids = [t.id for t in in_place]
    own: dict[uuid.UUID, set[uuid.UUID]] = {}
    for entity_id, account in session.execute(
        select(Event.entity_id, Event.dedup_key)
        .where(Event.type == "transfer.converted", Event.entity_id.in_(ids))
        .order_by(Event.at.desc(), Event.id.desc())
    ).all():
        if entity_id is not None and account and entity_id not in own:
            own[entity_id] = {uuid.UUID(account)}

    def accounts(shape: dict[str, Any] | None) -> set[uuid.UUID]:
        """The accounts an audit row's transaction shape posts to."""
        return {uuid.UUID(p["account_id"]) for p in (shape or {}).get("postings", [])}

    rest = [i for i in ids if i not in own]
    if rest:
        for entity_id, before_after in session.execute(
            select(AuditLog.entity_id, AuditLog.before_after)
            .where(
                AuditLog.action == "transfer.convert",
                AuditLog.entity_type == "transaction",
                AuditLog.entity_id.in_(rest),
            )
            .order_by(AuditLog.at.desc(), AuditLog.id.desc())
        ).all():
            if entity_id is None or entity_id in own or not before_after:
                continue
            own[entity_id] = accounts(before_after.get("before")) & accounts(
                before_after.get("after")
            )
    fed = [t for t in in_place if t.id not in own and t.source_fetch_id is not None]
    if fed:
        connection_of = dict(
            session.execute(
                select(RawFetch.id, RawFetch.connection_id).where(
                    RawFetch.id.in_({t.source_fetch_id for t in fed})
                )
            ).all()
        )
        on_connection: dict[uuid.UUID, uuid.UUID | None] = dict(
            session.execute(
                select(Account.id, Account.connection_id).where(
                    Account.id.in_({a for t in fed for a in sides[t.id]})
                )
            ).all()
        )
        for t in fed:
            assert t.source_fetch_id is not None  # ``fed`` holds feed rows only
            connection = connection_of.get(t.source_fetch_id)
            mine = {
                a
                for a in sides[t.id]
                if connection is not None and on_connection.get(a) == connection
            }
            if len(mine) == 1:
                own[t.id] = mine
    return own


@dataclass(frozen=True)
class _Instance:
    """An instance of an active transfer schedule, reduced to what it says
    about a bank pair (decision 65): from where, to where, how much, when."""

    expected_id: uuid.UUID
    schedule_id: uuid.UUID
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    amount: Decimal  # the transfer amount, positive
    date: date_type
    payee_rule: core_matching.PayeeRule | None
    estimated: bool
    option: core_matching.AmountMatch


def _transfer_schedules(session: Session) -> dict[uuid.UUID, Schedule]:
    """Active schedules with a counterparty: the only ones that vouch."""
    return {
        schedule.id: schedule
        for schedule in session.scalars(
            select(Schedule).where(
                Schedule.status == "active", Schedule.counterparty_account_id.is_not(None)
            )
        )
    }


def _as_instance(tx: Transaction, active: Mapping[uuid.UUID, Schedule]) -> _Instance | None:
    if tx.schedule_id is None or tx.schedule_id not in active:
        return None
    if transfer_shape(tx) is not core.TransferShape.PLAIN:
        return None
    outgoing, incoming = sorted(tx.postings, key=lambda p: Decimal(p.amount))
    schedule = active[tx.schedule_id]
    option = matching.amount_match_rule(schedule)
    assert option is not None  # it has a schedule
    return _Instance(
        expected_id=tx.id,
        schedule_id=tx.schedule_id,
        from_account_id=outgoing.account_id,
        to_account_id=incoming.account_id,
        amount=Decimal(incoming.amount),
        date=tx.date,
        estimated=schedule.amount_type == "estimated",
        payee_rule=matching.schedule_payee_rule(schedule),
        option=option,
    )


def _open_instances(session: Session, active: Mapping[uuid.UUID, Schedule]) -> list[_Instance]:
    """Unsettled instances of active transfer schedules, oldest first. A
    live *proposal* leaves an instance open; a confirmed match settles it."""
    if not active:
        return []
    rows = session.execute(
        select(Transaction)
        .options(selectinload(Transaction.postings).selectinload(Posting.account))
        .where(
            Transaction.status == "expected",
            Transaction.superseded_by.is_(None),
            Transaction.schedule_id.in_(active),
        )
        .order_by(Transaction.date, Transaction.created_at, Transaction.id)
    ).scalars()
    return [instance for tx in rows if (instance := _as_instance(tx, active)) is not None]


def _held_instances(
    holds: dict[uuid.UUID, matching.TransferHold],
    rows: tuple[Transaction, Transaction],
    active: Mapping[uuid.UUID, Schedule],
) -> list[_Instance]:
    """The instances the pair's own legs are held for (proposed or settled)."""
    out: list[_Instance] = []
    for row in rows:
        hold = holds.get(row.id)
        instance = _as_instance(hold.expected, active) if hold is not None else None
        if instance is not None:
            out.append(instance)
    return out


def _vouching_instance(
    instances: list[_Instance],
    *,
    out_leg: Posting,
    in_leg: Posting,
    outgoing: Transaction,
    incoming: Transaction,
    days: int,
) -> _Instance | None:
    """The first instance that covers this pair, or None: the same two
    accounts in the same direction, the instance's amount (for an estimated
    one, any its amount option accepts), and both legs inside the transfer
    window (``days``) of the instance's date.

    Like a transfer_link rule it replaces only the name-signal test (the
    pool, posted-only and unlink suppression still apply); unlike one it
    needs no activation confirm, because it cannot sweep history: an
    instance vouches only while it is open — materialized ahead, or overdue
    — or for a pair holding the very row that settles it, and the merge it
    vouches for settles it, so it vouches once."""
    amount = -Decimal(out_leg.amount)
    window = timedelta(days=days)
    for instance in instances:
        if (
            instance.from_account_id == out_leg.account_id
            and instance.to_account_id == in_leg.account_id
            and (
                instance.amount == amount
                or (
                    instance.estimated
                    and core_matching.within_tolerance(
                        instance.option, instance.amount, amount - instance.amount
                    )
                )
            )
            and abs(instance.date - outgoing.date) <= window
            and abs(instance.date - incoming.date) <= window
            and (
                instance.payee_rule is None
                or matching.passes_payee_rule(instance.payee_rule, outgoing)
                or matching.passes_payee_rule(instance.payee_rule, incoming)
            )
        ):
            return instance
    return None


def _absorb(session: Session, *, row: Transaction, leg: _OpenLeg, signal: str) -> None:
    _absorb_row(
        session,
        row=row,
        transfer=leg.transfer,
        account_id=leg.account_id,
        amount=leg.amount,
        signal=signal,
        actor_token_id=None,
        recheck_selection=True,
    )


def _absorb_row(
    session: Session,
    *,
    row: Transaction,
    transfer: Transaction,
    account_id: uuid.UUID,
    amount: Decimal,
    signal: str,
    actor_token_id: uuid.UUID | None,
    recheck_selection: bool = False,
    replacing_receipt: bool = False,
) -> None:
    """Void the one-sided bank ``row`` into ``transfer`` — the auto-link
    pass's absorb and an explicit conversion's share this. A posted row
    posts a pending transfer: the bank posting one side is authoritative for
    the whole transfer.

    That flip, and the row's move under the transfer, can move a schedule
    estimate (a confirmed match's lineage head turning posted), so the change
    is bracketed with the probe ``transition_status`` uses (#330, #343)."""
    if transfer.entry_terms is not None:
        lock_transfer_accounts(session, [row, transfer], skip_locked=recheck_selection)
    # Locked and reloaded before anything changes: a concurrent correction or
    # merge of the row, or of the transfer, is seen (#386 review).
    ledger_service.lock_rows(session, (row, transfer), skip_locked=recheck_selection)
    if (
        row.status not in matching.MATCHABLE_STATUSES
        or row.superseded_by is not None
        or transfer.status not in matching.MATCHABLE_STATUSES
        or transfer.superseded_by is not None
    ):
        raise ledger_service.RowChanged(f"transaction {row.id} can no longer be absorbed")
    ledger_service.refuse_corrected(session, row)
    ledger_service.refuse_corrected(session, transfer)
    resized = None
    adopted = False
    if transfer.entry_terms is not None:
        from purser.ledger.accounts import _assert_accounts_open

        real = matching._real_leg(row)
        own = next((p for p in transfer.postings if p.account_id == account_id), None)
        backed = backed_sides(session, [transfer])
        if (
            real is None
            or own is None
            or real.account_id != account_id
            or own.account.connection_id is None
            or (transfer.id, account_id) in backed
            or not _feed_receipt(session, row)
        ):
            raise ledger_service.RowChanged("the waiting side changed after selection")
        current = Decimal(own.amount)
        amount = Decimal(real.amount)
        first = _takes_first_receipt(transfer, backed=bool(backed)) and not replacing_receipt
        if (first and not _entry_receipt_fits(session, transfer, row, account_id)) or (
            not first and amount != current
        ):
            raise ledger_service.RowChanged("the bank transaction no longer fits the waiting side")
        if amount != current:
            _assert_accounts_open(session, {p.account_id for p in transfer.postings})
            resized = own
        adopted = first
    if recheck_selection:
        suppressed = _suppressed_pairs(session)
        other_account_id = next(
            p.account_id for p in transfer.postings if p.account_id != account_id
        )
        if (
            matching.holds_a_match(session, row)
            or _account_answer_conflicts(
                _account_answers(session, [row]).get(row.id), other_account_id
            )
            or (transfer.id, account_id) in backed_sides(session, [transfer])
            or _absorb_unlinked(_unlinked_absorbs(session), transfer, row)
            or (
                suppressed
                and _pair_suppressed(
                    row.id, transfer.id, _conversion_sources(session, [transfer.id]), suppressed
                )
            )
        ):
            raise ledger_service.RowChanged("the waiting side changed after selection")
    if matching._pending_transfer(transfer):
        matching.rescind_expected_proposals(
            session,
            transfer.id,
            actor_token_id=actor_token_id,
            reason="expected_bank_side_joined",
            pending_transfer=True,
        )
    if resized is not None:
        other = next(p for p in transfer.postings if p is not resized)
        resized.amount = amount
        other.amount = -amount
        session.flush()
        balances.mark_dirty(session, transfer.date)
    if adopted:
        assert transfer.entry_terms is not None
        transfer.entry_terms = {**transfer.entry_terms, "amount_adopted": True}
    probes = matching.estimate_probes_on(session, transfer, row)
    prior_status = row.status
    # A bank row converted in place awaits *its own* posting even after its
    # other bank has reported the transfer. The pending sweep must still see it.
    if row.status == "posted" and transfer.status == "pending" and transfer.source_fetch_id is None:
        transfer.status = "posted"
    row.status = "void"
    row.superseded_by = transfer.id
    session.flush()
    from purser import clearing, memos, tags

    for kept in (memos, tags):
        kept.carry(
            session,
            source=row,
            survivor=transfer,
            token_id=actor_token_id,
            reason={"transfer_id": str(transfer.stable_id)},
        )
    clearing.carry_marks(session, source=row, survivor=transfer, token_id=actor_token_id)
    # Absorb removes a countable row; the transfer's pending->posted flip is
    # membership-neutral (decision 38).
    balances.mark_dirty(session, row.date)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="transfer.absorb",
        entity_type="transaction",
        entity_id=transfer.id,
        after={
            "absorbed_id": str(row.id),
            "account_id": str(account_id),
            "amount": str(amount),
            "signal": signal,
        },
    )
    events.emit(
        session,
        type_="transfer.absorbed",
        entity_type="transaction",
        entity_id=transfer.id,
        payload={
            "transfer_id": str(transfer.id),
            "absorbed_id": str(row.id),
            "absorbed_status": prior_status,
            "content_hash": row.content_hash,
            "signal": signal,
        },
    )
    matching.emit_estimate_changes(session, probes)


@dataclass(frozen=True)
class PlannedAbsorb:
    """A posted bank row the pass would void into an existing transfer."""

    row: Transaction
    leg: _OpenLeg
    rule_id: uuid.UUID | None  # the declaring transfer_link rule, if one covers it
    gap_days: int
    # Recorded on the audit row and the event: ``rule:<id>``, ``name`` (the
    # text names a transfer) or ``amount`` (amount and date alone, decision
    # 196), the first that applies.
    signal: str


@dataclass(frozen=True)
class PlannedMerge:
    """Two one-sided posted rows the pass would merge into one transfer."""

    outgoing: Transaction
    incoming: Transaction
    rule_id: uuid.UUID | None  # the declaring transfer_link rule; None = name/schedule
    gap_days: int
    # Why it links, recorded on the event: ``rule:<id>``, ``name`` or
    # ``schedule:<id>`` (decision 65), first applicable in that order.
    signal: str
    # The open transfer-schedule instance this merge covers: settled by it as
    # soon as it is made (decision 65).
    settles: uuid.UUID | None = None


@dataclass(frozen=True)
class LinkPlan:
    absorbs: list[PlannedAbsorb]
    merges: list[PlannedMerge]


@dataclass(frozen=True)
class _AccountAnswer:
    account_id: uuid.UUID
    signal: str


def _account_answers(session: Session, rows: list[Transaction]) -> dict[uuid.UUID, _AccountAnswer]:
    from purser import categorize, rules

    answers: dict[uuid.UUID, _AccountAnswer] = {}
    rows = [
        row
        for row in rows
        if any(p.account.path in categorize.UNCATEGORIZED_PATHS for p in row.postings)
    ]
    active = rules.load_active(session)
    if any(rule.category_is_account for rule in active):
        for row in rows:
            candidate = rules._candidate_of(row)
            rule = (
                rules.first_match(active, rules.TYPE_CATEGORIZE, candidate) if candidate else None
            )
            if rule is not None and rule.category_is_account and rule.category_id is not None:
                answers[row.id] = _AccountAnswer(rule.category_id, f"categorize_rule:{rule.id}")
    accounts = {answer.account_id for answer in answers.values()}
    synced = (
        {
            a.id
            for a in session.scalars(select(Account).where(Account.id.in_(accounts)))
            if synced_account(a)
        }
        if accounts
        else set()
    )
    return {row_id: answer for row_id, answer in answers.items() if answer.account_id in synced}


def _account_answer_conflicts(answer: _AccountAnswer | None, account_id: uuid.UUID) -> bool:
    return answer is not None and answer.account_id != account_id


def plan_auto_links(
    session: Session,
    declared: "list[DeclaredPair]",
    *,
    named: Mapping[uuid.UUID, uuid.UUID] | None = None,
    only: Collection[uuid.UUID] | None = None,
) -> LinkPlan:
    """Every absorb and merge the auto-link pass would make, without making
    any. ``declared`` is ``rules.declared_pairs(...)`` — the active set, or for
    a projection the active set plus the rule being previewed.

    THE one place the pass's selection lives: ``auto_link_pass`` executes the
    plan, and the transfer_link activation confirm counts it
    (``rules.project_links``) — so the number a user confirms is the number
    the next pass links (decision 66), absorbs included.

    Two stages, the first finished before the second starts, so a rule's
    widened window can never change what the standard window decides:

    1. **Standard** — absorb, then pair, within the household's transfer
       window (decision 195) exactly as the pass ran before rules had
       windows: a link needs a name signal, or a transfer_link rule that
       declares the account pair *and* whose own window covers the gap (so a
       rule may narrow its pair below it), or —
       pairs only — a transfer schedule's instance that covers the pair
       (decision 65).
    2. **Widened** — only when some rule's ``window_days`` exceeds the global
       window: absorb, then pair, that rule's declared accounts farther apart,
       over the rows stage 1 left alone — not absorbed, and not in any pair it
       found, linked or left as a confirm-first candidate — and into the open
       legs it left unclaimed.

    Both pair phases draw on ``matching.transfer_pool``: a bank leg the
    matcher holds for an expected transfer pairs too, only with that
    expected's other side, and the merge carries its match (decision 65).
    Absorbs never take a held leg. The pool is sorted (date, created_at, id)
    so equal-date ties resolve the same way in the projection and in the
    pass.

    ``named`` (#985) maps rows a file import just booked as one-leg rows of
    a transfer the file links to an account (its other side left to the
    feed) to that account. Before stage 1's pairing, each pairs with the
    opposite row on that account (``_plan_named_merges``): the file's link
    is the signal a payee may not carry.

    ``only`` narrows the pool to the rows named (``matching.transfer_pool``),
    and the waiting sides to the transfers named: a projection that names
    every row and transfer of the amounts it is about plans those rows
    exactly as the whole household would (``rules.project_draft``).
    """
    from purser import rules as rules_service

    # The household's transfer window, read once so both stages, the plan
    # and its projection agree for the whole pass (decision 195).
    days = appsettings.transfer_window_days()
    # AUTO paths act on POSTED rows only. A bank-pending row can come back
    # posted under a different description (new content hash — the known
    # pending->posted rehash edge); consuming it in a merge first would turn
    # that rehash into a duplicated leg. Pending pairs stay confirm-first
    # candidates until they post.
    #
    # The transfer pool (decision 65): unmatched one-sided rows, plus the bank
    # legs the matcher holds for an expected transfer. A held leg pairs only
    # with that expected's other side, and is never absorbed — the absorb
    # paths do not carry matches.
    # The automatic pool: a row a person or an agent categorized is offered
    # (a card), never linked by this pass (#798).
    # The candidate pool (any category, pending rows too) decides whether a
    # pair is the only fit both ways (decision 205): a second candidate a
    # card would offer makes a pair uncertain. Only posted rows of the
    # automatic pool are linked.
    everyone, holds = matching.transfer_pool(session, only=only)
    everyone = _one_per_bank_line(session, everyone)
    everyone.sort(key=lambda t: (t.date, t.created_at, t.id))
    # Hand rows (decision 242) are offered, never linked on their own —
    # except a posted one in a pair an active transfer rule covers
    # (``ruled``): the rule is the person's decision.
    hand = matching.hand_rows(session, everyone)
    linkable = matching.automatic_heads(
        session, [r for r in everyone if r.status == "posted" and r.id not in hand]
    )
    ruled = {r.id for r in everyone if r.status == "posted" and r.id in hand}
    answers = _account_answers(
        session,
        [r for r in everyone if r.status == "posted" and r.id not in hand and r.id not in holds],
    )
    pool = [r for r in everyone if r.id in linkable]
    # Open legs are taken from this one map by both stages, so a leg claimed
    # by the standard stage is gone before the widened one looks.
    transfer_legs = _open_transfer_legs(session, among=only)
    open_legs = _index_waiting_sides(transfer_legs)
    suppressed_absorbs = _unlinked_absorbs(session) if open_legs else set()
    # Unlinked or rejected ("not a transfer", #386): both stages skip them,
    # as pairs and as absorbs into a transfer converted from one side.
    suppressed_pairs = _suppressed_pairs(session)
    sources = (
        _conversion_sources(session, {leg.transfer.id for leg in transfer_legs})
        if open_legs and suppressed_pairs
        else {}
    )
    # Open instances of active transfer schedules, taken from this one list by
    # both stages: each covers one merge at most.
    active = _transfer_schedules(session)
    instances = _open_instances(session, active)

    def rest(taken: set[uuid.UUID]) -> list[Transaction]:
        return [r for r in pool if r.id not in taken]

    def rest_of_everyone(taken: set[uuid.UUID]) -> list[Transaction]:
        return [r for r in everyone if r.id not in taken]

    def unheld(rows: list[Transaction]) -> list[Transaction]:
        return [r for r in rows if r.id not in holds]

    # A row is never absorbed into a transfer its own file import booked
    # (#848): both are rows of that file, which counts both.
    same_import = SameFileImport(session)

    manual = _manual_sides(transfer_legs)

    def one_manual_transfer(outgoing: Transaction, incoming: Transaction) -> bool:
        """Whether two bank rows are the two sides of one manual transfer
        (#1803): each fits its side by amount and date, so the pair is that
        transfer, not a second candidate for either row."""
        out, inc = matching._real_leg(outgoing), matching._real_leg(incoming)
        if (
            out is None
            or inc is None
            or any(r.id in hand or r.id in holds for r in (outgoing, incoming))
        ):
            return False
        return any(
            all(
                abs((row.date - leg.transfer.date).days)
                <= (days if leg.entry_window is None else leg.entry_window)
                and not _absorb_unlinked(suppressed_absorbs, leg.transfer, row)
                and not _pair_suppressed(row.id, leg.transfer.id, sources, suppressed_pairs)
                for row, leg in zip((outgoing, incoming), sides, strict=True)
            )
            for sides in manual.get((out.account_id, inc.account_id, Decimal(inc.amount)), ())
        )

    def pair_counts(
        rows: list[Transaction], window: core_matching.PairWindow | int
    ) -> Counter[uuid.UUID]:
        fits, _ = matching.detect_transfer_pairs_for(
            session,
            rows,
            stages=[core_matching.EveryFit(window)],
            holds=holds,
            suppressed=suppressed_pairs,
        )
        entered = [leg for leg in transfer_legs if leg.transfer.entry_terms is not None]
        row_of = {row.id: row for row in rows}
        return Counter(
            row_id
            for fit in fits
            if not (
                entered
                and _waiting_pair(
                    session, row_of[fit.outgoing_id], row_of[fit.incoming_id], entered
                )
            )
            and not one_manual_transfer(row_of[fit.outgoing_id], row_of[fit.incoming_id])
            for row_id in (fit.outgoing_id, fit.incoming_id)
        )

    # Each stage lists every fit of both kinds first, a row's fits to
    # one-sided bank rows and to waiting sides, and acts only on the only
    # fit of both its sides (decisions 196, 205).
    pair_rivals = pair_counts(everyone, days)
    absorbs, joins = _plan_absorbs(
        session,
        unheld(everyone),
        open_legs,
        declared,
        suppressed_absorbs,
        days=days,
        widened=False,
        linkable=linkable,
        others=pair_rivals,
        suppressed_pairs=suppressed_pairs,
        sources=sources,
        same_import=same_import,
        hand=hand,
    )

    def respects_answer(absorb: PlannedAbsorb) -> bool:
        answer = answers.get(absorb.row.id)
        return answer is None or answer.account_id == absorb.leg.counterparty_account_id

    absorbs = [absorb for absorb in absorbs if respects_answer(absorb)]
    taken = {a.row.id for a in absorbs}
    for absorb in list(absorbs):
        if not absorb.leg.first_entry_receipt:
            continue
        transfer = absorb.leg.transfer
        side = next(
            (
                leg
                for leg in transfer_legs
                if leg.transfer is transfer and leg.account_id == absorb.leg.counterparty_account_id
            ),
            None,
        )
        if side is None:
            continue
        first = matching._real_leg(absorb.row)
        assert first is not None
        followers = [
            row
            for row in pool
            if row.id not in taken
            and row.id not in holds
            and not pair_rivals[row.id]
            and not joins[row.id]
            and (real := matching._real_leg(row)) is not None
            and real.account_id == side.account_id
            and real.amount == -first.amount
            and abs((row.date - transfer.date).days) <= days
            and _feed_receipt(session, row)
            and not _absorb_unlinked(suppressed_absorbs, transfer, row)
            and not _pair_suppressed(row.id, transfer.id, sources, suppressed_pairs)
            and not _account_answer_conflicts(answers.get(row.id), side.counterparty_account_id)
        ]
        if len(followers) == 1:
            row = followers[0]
            gap = abs((row.date - transfer.date).days)
            absorbs.append(
                PlannedAbsorb(row=row, leg=side, rule_id=None, gap_days=gap, signal="amount")
            )
            taken.add(row.id)
            joins[row.id] += 1
    merges: list[PlannedMerge] = []
    if named:
        merges, paired = _plan_named_merges(
            rest(set(joins) | taken), named, suppressed_pairs, holds=holds, days=days
        )
        taken |= paired
    more, paired = _plan_merges(
        session,
        rest_of_everyone(taken),
        declared,
        suppressed_pairs,
        holds=holds,
        instances=instances,
        active=active,
        days=days,
        linkable=linkable,
        others=joins,
        ruled=ruled,
        answers=answers,
    )
    merges += more
    taken |= paired | set(joins)

    widened = [p for p in declared if p.window_days > days]
    if widened:
        reachable = {a for p in widened for a in p.accounts}
        far_rows = [
            r
            for r in rest_of_everyone(taken)
            if (real := matching._real_leg(r)) is not None and real.account_id in reachable
        ]
        row_of = {r.id: r for r in far_rows}

        def window(out: core_matching.MatchInput, inc: core_matching.MatchInput) -> int | None:
            assert out.account_id is not None and inc.account_id is not None
            far = rules_service.declared_window(
                widened,
                out.account_id,
                inc.account_id,
                out.amount,
                out.date,
                legs=(row_of.get(out.id), row_of.get(inc.id)),
            )
            return far if far is not None and far > days else None

        far_absorbs, far_joins = _plan_absorbs(
            session,
            unheld(far_rows),
            open_legs,
            declared,
            suppressed_absorbs,
            days=days,
            widened=True,
            linkable=linkable,
            others=pair_counts(far_rows, window),
            suppressed_pairs=suppressed_pairs,
            sources=sources,
            same_import=same_import,
            hand=hand,
        )
        far_absorbs = [absorb for absorb in far_absorbs if respects_answer(absorb)]
        far_absorbed = {a.row.id for a in far_absorbs}
        far_merges, _ = _plan_merges(
            session,
            [r for r in far_rows if r.id not in far_absorbed],
            declared,
            suppressed_pairs,
            holds=holds,
            instances=instances,
            active=active,
            days=days,
            linkable=linkable,
            others=far_joins,
            window=window,
            ruled=ruled,
            answers=answers,
        )
        absorbs += far_absorbs
        merges += far_merges
    return LinkPlan(absorbs=absorbs, merges=merges)


def _plan_absorbs(
    session: Session,
    rows: list[Transaction],
    open_legs: _LegIndex,
    declared: "list[DeclaredPair]",
    suppressed: set[tuple[str, str]],
    *,
    days: int,
    widened: bool,
    linkable: Collection[uuid.UUID],
    others: Mapping[uuid.UUID, int],
    suppressed_pairs: matching.LineagePairs = matching.NO_PAIRS,
    sources: dict[uuid.UUID, set[uuid.UUID]] | None = None,
    same_import: "SameFileImport | None" = None,
    hand: Collection[uuid.UUID] = frozenset(),
) -> tuple[list[PlannedAbsorb], Counter[uuid.UUID]]:
    """Rows to void into a transfer's waiting side (an unbacked side), and
    every row with a fit. A row **fits** a waiting side on its account with
    exactly that side's amount (decision 196): standard, dated within the
    household window ``days`` of the transfer, whatever its text; widened,
    farther apart, on a declaration whose window covers the gap. Only a fit
    that is the only one of its row and of its side is planned (the result
    is a function of the rows present, not of their order), counting the
    row's fits to one-sided bank rows too (``others``: a row with a waiting
    side and a bank row inside the window has two candidates), and only for
    a ``linkable`` row (posted, automatic pool); every other fit is a card.
    Returns the plan and each row's number of waiting-side fits.
    ``rows`` is the candidate pool, so a pending or a hand-categorized second
    row makes a fit uncertain too. Every side with a fit leaves
    ``open_legs``. A row never fits a transfer converted from the other side
    of a pair a human rejected or unlinked (``suppressed_pairs``, ``sources``
    = ``_conversion_sources``; #386 review), nor a transfer the same file
    import booked (``same_import``, #848). A hand row (``hand``) fits only a
    side no row filled yet, and is never linkable (decision 242)."""
    from purser import rules as rules_service

    if not open_legs:
        return [], Counter()
    fits: list[tuple[Transaction, _OpenLeg, uuid.UUID | None, int]] = []
    for row in rows:
        real = matching._real_leg(row)
        if real is None:
            continue
        amount = Decimal(real.amount)
        for leg in _indexed_legs(open_legs, row, real):
            if leg.transfer.id == row.id or not _waiting_fit(session, leg, row, real, hand):
                continue
            if _absorb_unlinked(suppressed, leg.transfer, row):
                continue
            if suppressed_pairs and _pair_suppressed(
                row.id, leg.transfer.id, sources or {}, suppressed_pairs
            ):
                continue
            gap = abs((row.date - leg.transfer.date).days)
            rule_id = rules_service.pair_declared(
                declared,
                real.account_id,
                leg.counterparty_account_id,
                amount,
                row.date,
                gap_days=gap,
                legs=(row, leg.transfer),
            )
            if leg.first_entry_receipt:
                eligible = not widened
            elif leg.entry_window is not None:
                eligible = not widened and gap <= leg.entry_window
            else:
                eligible = (gap > days and rule_id is not None) if widened else gap <= days
            if eligible and (same_import is None or not same_import(row, leg.transfer)):
                fits.append((row, leg, rule_id, gap))
    sole = core_matching.sole_pairs([(row.id, id(leg)) for row, leg, _, _ in fits])
    planned = [
        PlannedAbsorb(
            row=row,
            leg=leg,
            rule_id=rule_id,
            gap_days=gap,
            signal=(
                f"rule:{rule_id}"
                if rule_id is not None
                else "name"
                if core_matching.has_transfer_signal(
                    text=_signal_text(row), counterparty_name=leg.counterparty_name
                )
                else "amount"
            ),
        )
        for row, leg, rule_id, gap in fits
        if (row.id, id(leg)) in sole and row.id in linkable and not others.get(row.id)
    ]
    fitted = {id(leg) for _, leg, _, _ in fits}
    for key, legs in open_legs.items():
        open_legs[key] = [leg for leg in legs if id(leg) not in fitted]
    return planned, Counter(row.id for row, _, _, _ in fits)


def _plan_named_merges(
    pool: list[Transaction],
    named: Mapping[uuid.UUID, uuid.UUID],
    suppressed: matching.LineagePairs,
    *,
    holds: dict[uuid.UUID, matching.TransferHold],
    days: int,
) -> tuple[list[PlannedMerge], set[uuid.UUID]]:
    """The one-leg rows a file import booked for transfers its file links to
    an account whose side the feed brings (#985), each with the opposite row
    on that account: the exact opposite amount in the same currency, posted,
    within the household window ``days``, never a pair a person unlinked or rejected
    and never a row a match holds. Nearest date first, then the earlier
    row; each row pairs once. Signal ``import``: the file named the account,
    which a payee such as "Online transfer", or none, does not."""
    legs: dict[uuid.UUID, Posting] = {}
    for row in pool:
        leg = matching._real_leg(row)
        if leg is None or row.id in holds:
            continue
        legs[row.id] = leg
    # By (account, amount, currency) and day, each day's rows earlier
    # created first (#1006): scanning the named account's whole pool for
    # each one-leg row cost those rows times the pool.
    indexed = sorted(
        (row for row in pool if row.id in legs), key=lambda o: (o.date, o.created_at, o.id)
    )
    index = NearestByDay(
        (
            (
                (
                    legs[o.id].account_id,
                    number_key(Decimal(legs[o.id].amount)),
                    legs[o.id].currency.strip(),
                ),
                o.date,
                o,
            )
            for o in indexed
        ),
        ident=lambda o: o.id,
    )
    planned: list[PlannedMerge] = []
    taken: set[uuid.UUID] = set()
    for row in pool:
        account_id = named.get(row.id)
        leg = legs.get(row.id)
        if account_id is None or leg is None or row.id in taken:
            continue
        amount = Decimal(leg.amount)

        def excluded(other: Transaction, row_id: uuid.UUID = row.id) -> bool:
            return other.id == row_id or (row_id, other.id) in suppressed

        found = index.nearest(
            (account_id, number_key(-amount), leg.currency.strip()),
            row.date,
            days,
            skip=excluded,
        )
        if found is None:
            continue
        best = found.item
        found.take()
        index.discard(row.id)
        outgoing, incoming = (row, best) if amount < 0 else (best, row)
        planned.append(
            PlannedMerge(
                outgoing=outgoing,
                incoming=incoming,
                rule_id=None,
                gap_days=abs((best.date - row.date).days),
                signal="import",
            )
        )
        taken |= {row.id, best.id}
    return planned, taken


def _plan_merges(
    session: Session,
    pool: list[Transaction],
    declared: "list[DeclaredPair]",
    suppressed: matching.LineagePairs,
    *,
    holds: dict[uuid.UUID, matching.TransferHold],
    instances: list[_Instance],
    active: Mapping[uuid.UUID, Schedule],
    days: int,
    linkable: Collection[uuid.UUID],
    others: Mapping[uuid.UUID, int],
    window: core_matching.PairWindow | None = None,
    ruled: Collection[uuid.UUID] = frozenset(),
    answers: Mapping[uuid.UUID, _AccountAnswer],
) -> tuple[list[PlannedMerge], set[uuid.UUID]]:
    """Opposite pairs to merge into one transfer, plus the id of every row
    with a fit — linked or not. ``pool`` is the candidate pool; only a pair
    of ``linkable`` rows (posted, automatic pool) that is the only fit of
    both its rows links (decision 205), a fit to a transfer's waiting side
    counting as another (``others``, decision 196). ``window=None`` is the
    standard stage
    (a covering declaration, a name signal, or a transfer schedule's instance
    covering the pair links it — decision 65); a window function is the
    widened stage, which admits declared pairs only. A row in ``holds`` pairs
    only with its expected's other side. The instance a planned merge covers
    is recorded for settlement and leaves ``instances``, so it covers one.
    A ``ruled`` row (a posted hand row, decision 242) links only in a pair an
    active transfer rule covers, never on a name signal or a schedule."""
    from purser import rules as rules_service

    # A suppressed pair (unlinked or rejected) is ruled out inside the
    # pairing, so it never consumes its rows: they stay free to pair with
    # their real counterparts, in this stage or the widened one (#386 review).
    fits, tx_of = matching.detect_transfer_pairs_for(
        session,
        pool,
        stages=[core_matching.EveryFit(days if window is None else window)],
        holds=holds,
        suppressed=suppressed,
    )
    paired = {row_id for fit in fits for row_id in (fit.outgoing_id, fit.incoming_id)}
    planned: list[PlannedMerge] = []
    # Only the only fit both ways links (decision 205): a row with a second
    # exact candidate in the window, a rule's declared pair included (the
    # rule declares the accounts, not which row), is offered as a card.
    sole = core_matching.sole_fits(fits)
    if any(instance.estimated for instance in instances):
        exact_amounts = {instance.amount for instance in instances}
        sole.sort(key=lambda pair: pair.amount not in exact_amounts)
    covered: set[uuid.UUID] = set()
    for pair in sole:
        sides = (pair.outgoing_id, pair.incoming_id)
        if any(side not in linkable and side not in ruled for side in sides):
            continue
        if others.get(pair.outgoing_id) or others.get(pair.incoming_id):
            continue
        outgoing, incoming = tx_of[pair.outgoing_id], tx_of[pair.incoming_id]
        out_leg, in_leg = matching._real_leg(outgoing), matching._real_leg(incoming)
        assert out_leg is not None and in_leg is not None  # the pool guarantees it
        out_answer, in_answer = answers.get(outgoing.id), answers.get(incoming.id)
        if _account_answer_conflicts(out_answer, in_leg.account_id) or _account_answer_conflicts(
            in_answer, out_leg.account_id
        ):
            continue
        answer = out_answer or in_answer
        rule_id = rules_service.pair_declared(
            declared,
            out_leg.account_id,
            in_leg.account_id,
            Decimal(out_leg.amount),
            outgoing.date,
            gap_days=pair.date_gap_days,
            legs=(outgoing, incoming),
        )
        # The instance a leg's match holds speaks first; then any open
        # instance of an active transfer schedule.
        covering = _vouching_instance(
            [
                instance
                for instance in _held_instances(holds, (outgoing, incoming), active) + instances
                if instance.expected_id not in covered
            ],
            out_leg=out_leg,
            in_leg=in_leg,
            outgoing=outgoing,
            incoming=incoming,
            days=days,
        )
        if rule_id is not None:
            signal = f"rule:{rule_id}"
        elif any(side in ruled for side in sides):
            continue  # a hand row links on a rule only (decision 242)
        elif window is not None:
            continue  # the widened stage links declared pairs only
        elif answer is not None:
            signal = answer.signal
        elif core_matching.has_transfer_signal(
            text=_signal_text(outgoing), counterparty_name=in_leg.account.name
        ) or core_matching.has_transfer_signal(
            text=_signal_text(incoming), counterparty_name=out_leg.account.name
        ):
            signal = "name"
        elif covering is not None:
            signal = f"schedule:{covering.schedule_id}"
        else:
            continue  # stays a confirm-first candidate
        if covering is not None:
            covered.add(covering.expected_id)
            instances[:] = [i for i in instances if i.expected_id != covering.expected_id]
        planned.append(
            PlannedMerge(
                outgoing=outgoing,
                incoming=incoming,
                rule_id=rule_id,
                gap_days=pair.date_gap_days,
                signal=signal,
                settles=covering.expected_id if covering is not None else None,
            )
        )
    return planned, paired


def auto_link_pass(
    session: Session, *, named: Mapping[uuid.UUID, uuid.UUID] | None = None
) -> dict[str, int]:
    """Absorb + pair-link over the current one-sided import pool.

    Under the household option "Recommend" (decisions 186, 196) it makes
    nothing: every pair and every join into a waiting side is a card. The
    caller owns the commit.
    Selection is ``plan_auto_links``; this executes it. ``named`` is a file
    import's: its one-leg rows and the account the file names for each
    (#985).
    """
    # Declared transfer pairs (#174, decision 46; windows, decision 66). A
    # transfer_link rule replaces the name-signal test for its pair and sets
    # that pair's date window — the amount, posted-only, cross-account and
    # unlink-suppression conditions all still apply, so a declared pair is a
    # narrower claim than it looks. Loaded once per pass, like the rest of
    # the active set.
    from purser import rules as rules_service

    declared = rules_service.declared_pairs(rules_service.load_active(session))
    plan = plan_auto_links(session, declared, named=named)
    if not appsettings.matches_on_its_own():
        return {"transfers_absorbed": 0, "transfers_auto_linked": 0}
    stats = execute_link_plan(session, plan)
    if stats["transfers_absorbed"] or stats["transfers_auto_linked"]:
        log.info("transfer auto-link pass", **stats)
    return stats


def link_key(op: "PlannedAbsorb | PlannedMerge") -> tuple[str, uuid.UUID, uuid.UUID]:
    """A planned link's identity across two plans: the row absorbed and its
    transfer, or the two rows merged (decision 241: what an edit adds)."""
    if isinstance(op, PlannedAbsorb):
        return ("absorb", op.row.id, op.leg.transfer.id)
    return ("merge", op.outgoing.id, op.incoming.id)


def execute_link_plan(
    session: Session,
    plan: LinkPlan,
    *,
    rule_id: uuid.UUID | None = None,
    only: Collection[tuple[str, uuid.UUID, uuid.UUID]] | None = None,
) -> dict[str, int]:
    """Make the absorbs and merges of ``plan`` (``auto_link_pass``'s, or with
    ``rule_id`` only that rule's, and with ``only`` only those links (by
    :func:`link_key`): the links a person confirmed the count of,
    decision 241). Whatever the household option says; the caller decides
    that. The caller owns the commit."""
    from purser import rules as rules_service

    stats = {"transfers_absorbed": 0, "transfers_auto_linked": 0}
    # The trade-cash lineage (decision 103), read once for the pass: its
    # merges and re-matches neither make nor move a trade's cash (the pool
    # leaves trade cash out through matching.trade_cash_clause).
    claimed = ledger_service.trade_cash_lineage_set(session)

    # A link a declaration made is one application of that rule (#314), the
    # way a categorize or rename rule counts each row it shapes: the rule the
    # link's signal names, once per link, in both stages and both phases.
    # Counted here, where links are made, so the activation confirm's
    # projection (the same plan) applies nothing; unlink takes nothing back.
    # A row a concurrent correction or merge changed after the plan read it
    # is refused before anything is written (RowChanged, under the row lock):
    # the pass leaves it and goes on, and the next pass sees it as it is.
    for absorb in plan.absorbs:
        if rule_id is not None and absorb.rule_id != rule_id:
            continue
        if only is not None and link_key(absorb) not in only:
            continue
        signal = absorb.signal
        try:
            # Never wait on a row another writer holds (a sale linking it):
            # this pass may hold the balance watermark that writer needs.
            if absorb.leg.transfer.entry_terms is None:
                ledger_service.lock_transaction(session, absorb.row.id, skip_locked=True)
            _absorb(session, row=absorb.row, leg=absorb.leg, signal=signal)
        except (ledger_service.RowChanged, ledger_service.RowBusy) as exc:
            # Changed since the plan (corrected, merged, voided) or held by
            # another writer: left as it is, the next pass sees it anew.
            log.info("transfer absorb skipped", row_id=str(absorb.row.id), reason=str(exc))
            continue
        stats["transfers_absorbed"] += 1
        if absorb.rule_id is not None:
            rules_service.mark_applied(session, [absorb.rule_id])

    for merge in plan.merges:
        if rule_id is not None and merge.rule_id != rule_id:
            continue
        if only is not None and link_key(merge) not in only:
            continue
        # The merge carries any match on its rows (decision 65); a covered
        # instance still open is then settled by the merge at once, so the
        # forecast never counts it beside the posted legs.
        try:
            with session.begin_nested():
                matching._confirm_transfer_pair(
                    session,
                    outgoing=merge.outgoing,
                    incoming=merge.incoming,
                    token=None,
                    origin=core.Origin.SYSTEM,
                    action="transfer.auto_link",
                    event_type="transfer.auto_linked",
                    signal=merge.signal,
                    claimed=claimed,
                    skip_busy=True,
                    recheck_selection=True,
                    plan_id=merge.settles,
                )
        except (ledger_service.RowChanged, ledger_service.RowBusy) as exc:
            # A changed or held row: the next pass pairs it on what commits.
            log.info("transfer auto-link skipped", reason=str(exc))
            continue
        stats["transfers_auto_linked"] += 1
        if merge.rule_id is not None:
            rules_service.mark_applied(session, [merge.rule_id])
        elif merge.signal.startswith("categorize_rule:"):
            rules_service.mark_applied(session, [uuid.UUID(merge.signal.split(":", 1)[1])])
        if merge.settles is not None:
            instance = matching._load_tx(session, merge.settles)
            if instance.status == "expected":
                matching._match_expected(session, instance, claimed=claimed)
    return stats


# ---------------------------------------------------------------------------
# Confirm-first candidates and their inbox cards (#386, decision 102)
# ---------------------------------------------------------------------------


_INCOME_CREDIT = re.compile(
    r"\b(?:cash\s?back|(?:cash\s+)?rewards?\s+credit|cash\s+rewards?|refund|dividends?|"
    r"interest\s+(?:credit|paid|earned))\b",
    re.IGNORECASE,
)


def _income_credit(tx: Transaction) -> bool:
    legs = [p for p in tx.postings if not p.account.is_virtual]
    return (
        len(legs) == 1
        and Decimal(legs[0].amount) > 0
        and bool(_INCOME_CREDIT.search(_signal_text(tx)))
    )


class _WaitingSides:
    """The waiting sides the candidate list offers rows to (decision 196),
    read once: unlinked and rejected joins, and rows of the transfer's own
    file import, are left out, as in the plan."""

    def __init__(
        self,
        session: Session,
        suppressed_pairs: matching.LineagePairs,
        among: Collection[uuid.UUID] | None = None,
    ) -> None:
        self.session = session
        legs = _open_transfer_legs(session, among=among)
        self.by_side = _index_waiting_sides(legs)
        self.unlinked = _unlinked_absorbs(session) if self.by_side else set()
        self.suppressed_pairs = suppressed_pairs
        self.sources = (
            _conversion_sources(session, {leg.transfer.id for leg in legs})
            if self.by_side and suppressed_pairs
            else {}
        )
        self.same_import = SameFileImport(session)

    def fits(
        self,
        rows: list[Transaction],
        *,
        above: int,
        reach: Callable[[Transaction, _OpenLeg], int],
    ) -> list[tuple[core_matching.TransferCandidate, Transaction, Transaction]]:
        """Every fit of ``rows`` to a waiting side farther than ``above``
        days from the transfer and at most ``reach`` days, as ``(pair,
        outgoing, incoming)`` with the transfer as the other side."""
        found: list[tuple[core_matching.TransferCandidate, Transaction, Transaction]] = []
        if not self.by_side:
            return found
        hand = matching.hand_rows(self.session, rows)
        for row in rows:
            real = matching._real_leg(row)
            if real is None:
                continue
            amount = Decimal(real.amount)
            for leg in _indexed_legs(self.by_side, row, real):
                if leg.transfer.id == row.id or _absorb_unlinked(self.unlinked, leg.transfer, row):
                    continue
                if not _waiting_fit(self.session, leg, row, real, hand):
                    continue
                if self.suppressed_pairs and _pair_suppressed(
                    row.id, leg.transfer.id, self.sources, self.suppressed_pairs
                ):
                    continue
                gap = abs((row.date - leg.transfer.date).days)
                # A manual withdrawal has its own configured match window.
                # Later transfer-rule and recommendation stages cannot widen it.
                if leg.first_entry_receipt:
                    inside = above < 0
                elif leg.entry_window is not None:
                    inside = above < 0 and gap <= leg.entry_window
                else:
                    inside = above < gap <= reach(row, leg)
                if not inside or self.same_import(row, leg.transfer):
                    continue
                outgoing, incoming = (leg.transfer, row) if amount > 0 else (row, leg.transfer)
                found.append(
                    (
                        core_matching.TransferCandidate(
                            outgoing_id=outgoing.id,
                            incoming_id=incoming.id,
                            amount=abs(amount),
                            date_gap_days=gap,
                        ),
                        outgoing,
                        incoming,
                    )
                )
        return found


def waiting_side_pair(
    session: Session, a: Transaction, b: Transaction
) -> tuple[core_matching.TransferCandidate, Transaction, Transaction] | None:
    """``a`` and ``b`` as a bank row and a transfer's waiting side it fits
    by exact amount (decision 196), ``(pair, outgoing, incoming)``, at most
    TRANSFER_WINDOW_MAX_DAYS apart: the check before an explicit decision
    about this pair (a card's accept or reject, "not a transfer"), like
    ``matching.live_transfer_pair``. None when they are not one."""
    for transfer, row in ((a, b), (b, a)):
        if not is_transfer_shaped(transfer) or transfer.status not in matching.MATCHABLE_STATUSES:
            continue
        if transfer.superseded_by is not None:
            continue
        pool, holds = matching.transfer_pool(session, only=[row.id])
        if row.id not in {t.id for t in pool} or row.id in holds:
            continue
        real = matching._real_leg(row)
        assert real is not None  # the pool guarantees it
        amount = Decimal(real.amount)
        hand = matching.hand_rows(session, [row])
        side = next(
            (
                leg
                for leg in _open_transfer_legs(session, account_id=real.account_id)
                if leg.transfer.id == transfer.id and _waiting_fit(session, leg, row, real, hand)
            ),
            None,
        )
        if side is None:
            continue
        gap = abs((row.date - transfer.date).days)
        if gap > core_matching.TRANSFER_WINDOW_MAX_DAYS:
            continue
        outgoing, incoming = (transfer, row) if amount > 0 else (row, transfer)
        pair = core_matching.TransferCandidate(
            outgoing_id=outgoing.id, incoming_id=incoming.id, amount=abs(amount), date_gap_days=gap
        )
        return pair, outgoing, incoming
    return None


def join_waiting_side(
    session: Session,
    *,
    a: Transaction,
    b: Transaction,
    token: ApiToken,
    via_suggestion: uuid.UUID | None = None,
) -> Transaction | None:
    """A person's or an agent's join of a bank row into a transfer's waiting
    side (``confirm_transfer`` with a transfer as one of its two rows,
    decision 196), whatever the dates: audited ``transfer.absorb`` with
    signal ``user``; the pair's card is accepted, any other naming the row
    withdrawn. None when neither is a transfer; refused when the row does not
    fit a waiting side of it."""
    if not (is_transfer_shaped(a) or is_transfer_shaped(b)):
        return None
    transfer, row = (a, b) if is_transfer_shaped(a) else (b, a)
    real = matching._real_leg(row)
    if real is None or is_transfer_shaped(row):
        raise LedgerError("a transfer joins one bank transaction with a single real-account leg")
    amount = Decimal(real.amount)
    pool, holds = matching.transfer_pool(session, only=[row.id])
    hand = matching.hand_rows(session, [row])
    side = next(
        (
            leg
            for leg in _open_transfer_legs(session, account_id=real.account_id)
            if leg.transfer.id == transfer.id and _waiting_fit(session, leg, row, real, hand)
        ),
        None,
    )
    if side is None or row.id not in {t.id for t in pool} or row.id in holds:
        raise LedgerError(
            "this row does not fit a waiting side of that transfer: it needs a live one-sided "
            "row on the transfer's unbacked account with exactly that side's amount (a row "
            "entered by hand only a side no row filled yet)"
        )
    _absorb_row(
        session,
        row=row,
        transfer=transfer,
        account_id=real.account_id,
        amount=amount,
        signal="user",
        actor_token_id=token.id,
    )
    outgoing, incoming = (transfer, row) if amount > 0 else (row, transfer)
    suggestions_service.on_transfer_pair_merged(
        session,
        outgoing_id=outgoing.id,
        incoming_id=incoming.id,
        merged_id=transfer.id,
        token_id=token.id,
        accepted=True,
        reason="transfer.confirm",
        via_suggestion=via_suggestion,
    )
    return transfer


def _one_per_bank_line(session: Session, rows: list[Transaction]) -> list[Transaction]:
    """``rows`` less an open pending whose posted row is among them as its
    successor in waiting (a gap-window import, #407): the two are one bank
    line until the reconcile step links them, so the pending is no second
    candidate for that line's partner (decision 205)."""
    pendings = [r.id for r in rows if r.status == "pending"]
    if not pendings:
        return rows
    waiting = bank_lineage.open_pending_successors(session, pendings)
    present = {r.id for r in rows}
    return [r for r in rows if waiting.get(r.id) not in present]


def _declared_reach(
    session: Session, rows: list[Transaction], days: int
) -> core_matching.PairWindow | None:
    """The wider window of an active transfer_link rule declaring a pair,
    when it is wider than the household's ``days`` (decision 66), or None
    when no rule widens anything: the candidate list's second stage
    (decision 195), so a pair a rule declares is offered, under Recommend,
    before the band can give its row to an undeclared pair."""
    from purser import rules as rules_service

    declared = [
        p
        for p in rules_service.declared_pairs(rules_service.load_active(session))
        if p.window_days > days
    ]
    if not declared:
        return None
    row_of = {r.id: r for r in rows}

    def reach(out: core_matching.MatchInput, inc: core_matching.MatchInput) -> int | None:
        if out.account_id is None or inc.account_id is None:
            return None
        far = rules_service.declared_window(
            declared,
            out.account_id,
            inc.account_id,
            out.amount,
            out.date,
            legs=(row_of.get(out.id), row_of.get(inc.id)),
        )
        return far if far is not None and far > days else None

    return reach


# The statuses of the rows a candidate can name: bank lines, hand rows and
# transfers (pending, posted) and open hand entries (expected, decision 242).
_CANDIDATE_STATUSES = (*matching.MATCHABLE_STATUSES, "expected")


def _live_real_postings(*columns: Any) -> Any:
    """``columns`` of every real-account posting of a live row a candidate
    can name: the narrowing's reads (#1431)."""
    return (
        select(*columns)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Transaction.status.in_(_CANDIDATE_STATUSES),
            Transaction.superseded_by.is_(None),
            Account.is_virtual.is_(False),
        )
    )


def _first_receipt_entries(session: Session) -> list[Transaction]:
    """The live entered transfers whose side can still take its first
    receipt (``_takes_first_receipt``, as a superset: pending, with entry
    terms). Such a side takes a row by score and date, not by exact amount,
    so a narrowed candidate list reads them whatever the amounts."""
    return [
        t
        for t in session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(
                Transaction.status == "pending",
                Transaction.superseded_by.is_(None),
                Transaction.entry_terms.is_not(None),
            )
        ).scalars()
        if is_transfer_shaped(t)
    ]


def candidate_amounts(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    since: date_type | None = None,
    transaction_id: uuid.UUID | None = None,
) -> set[Decimal]:
    """The amounts (absolute values) the transfer candidates with a row on
    ``account_id``, a row dated ``since`` or later and, with
    ``transaction_id``, that row as a side can have, each filter omitted
    meaning any (#1431; the row's own amounts, #1491). A superset: ``candidate_pairs(amounts=...)``
    then pairs the whole history of those amounts only, which yields their
    pairs exactly, and the caller keeps the pairs that meet its filters.

    Two rows pair only at exactly opposite amounts, and a waiting side takes
    a row of exactly its own amount, the transfer carrying both signs; so an
    amount pairs only where live rows carry it both ways, and one that does
    not is left out (most spending). The exception is an estimated entry's
    first receipt (``_first_receipt_entries``), which takes a row of another
    amount near its date: the amounts of every row within reach of one are
    in, whatever the filters."""
    amount = func.abs(Posting.amount)
    stmt = (
        _live_real_postings(amount)
        .group_by(amount)
        .having(func.min(Posting.amount) < 0, func.max(Posting.amount) > 0)
    )
    if account_id is not None:
        stmt = stmt.having(func.bool_or(Posting.account_id == account_id))
    if transaction_id is not None:
        own = select(func.abs(Posting.amount)).where(Posting.transaction_id == transaction_id)
        stmt = stmt.where(amount.in_(own)).having(
            func.bool_or(Posting.transaction_id == transaction_id)
        )
    if since is not None:
        stmt = stmt.having(func.max(Transaction.date) >= since)
    found = {Decimal(a) for a in session.execute(stmt).scalars()}
    for entry in _first_receipt_entries(session):
        assert entry.entry_terms is not None  # the query's own filter
        terms = entry.entry_terms
        early = timedelta(days=int(terms.get("timing_early_days", terms["match_days"])))
        late = timedelta(days=int(terms.get("timing_late_days", terms["match_days"])))
        found |= {
            Decimal(a)
            for a in session.execute(
                _live_real_postings(amount)
                .where(
                    Posting.account_id.in_([p.account_id for p in entry.postings]),
                    Transaction.date.between(entry.date - early, entry.date + late),
                )
                .distinct()
            ).scalars()
        }
    return found


def _rows_of_amounts(
    session: Session, amounts: Collection[Decimal]
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """The live rows with a real-account leg of one of ``amounts``, either
    sign — every row of the pool those amounts can pair — and those of them
    with two such legs, among which are the transfers whose waiting sides
    those amounts can join (both legs of a transfer carry its amount)."""
    signed = [value for a in amounts for value in (a, -a)]
    legs = session.execute(
        _live_real_postings(Posting.transaction_id, func.count())
        .where(Posting.amount == any_(literal(signed, ARRAY(Numeric(20, 4)))))
        .group_by(Posting.transaction_id)
    ).all()
    return {row_id for row_id, _ in legs}, {row_id for row_id, count in legs if count >= 2}


def candidate_pairs(
    session: Session,
    *,
    extra: "list[Transaction] | None" = None,
    automatic: bool = False,
    amounts: Collection[Decimal] | None = None,
    band: bool = True,
) -> list[tuple[core_matching.TransferCandidate, Transaction, Transaction]]:
    """Every transfer candidate over the whole history, as ``(pair,
    outgoing, incoming)``, in stages each over what the stages before left
    (``core.matching.pair_in_stages``): every fit inside the household's
    transfer window, so a row with two exactly opposite candidates is in both
    pairs (decision 205); every fit an active transfer_link rule declares
    within its own wider window; then one partner per row, nearest date
    first, in the recommendation band up to TRANSFER_RECOMMEND_DAYS (decision
    195). The pool is ``matching.transfer_pool`` (held legs pair with their
    expected's other side, decision 65). A pair a human unlinked or rejected
    is never formed — ruled out inside the pairing, as in the plan, so its
    rows can still pair with their real counterparts.

    In the band posted rows pair first; pending rows then pair only from
    what is left, for the register's list, so a pending row arriving never
    takes a posted pair's counterpart there (#386). Pairs are found in
    (date, created_at, id) order, the plan's order, so the same ledger always
    yields the same pairs and a card keeps its pair; they come back in the
    outgoing row's order, each row's stage by stage, nearest first, on a
    full key (never a query's row order, #1431). The pool takes every bank
    row whatever its
    category (#798); ``automatic`` (an automatic caller's own reading, the
    split-entry step) leaves out a row a person or an agent categorized, as
    the auto-link plan does, and the later stages, which only a person or an
    agent decides. ``band=False`` leaves out the recommendation band alone,
    which gives a row one partner of several. ``amounts`` (absolute values)
    narrows the pool to the rows of those amounts, either sign, and yields exactly the whole
    history's pairs of those amounts (#1431): the stages pair only exactly
    opposite amounts and a waiting side takes only its own amount, so one
    amount's pairs never depend on another's rows; an estimated entry's
    first receipt, matched by score instead, is read whatever the amounts
    (``_first_receipt_entries``), so a row of a narrowed amount joins it
    exactly as it does in the whole history (and leaves the later stages)."""
    only: set[uuid.UUID] | None = None
    among: set[uuid.UUID] | None = None
    if amounts is not None:
        if not amounts:
            return []
        only, two_legged = _rows_of_amounts(session, amounts)
        among = two_legged | {t.id for t in _first_receipt_entries(session)}
    rows, holds = matching.transfer_pool(session, automatic=automatic, only=only)
    days = appsettings.transfer_window_days()
    # ``extra``: rows read as if they were standalone bank rows in the pool
    # (the split attach's re-check asks whether a merged row would pair, with
    # this very pairing, so it never disagrees with the candidate list; #627).
    # An extra row is read as posted: only a posted row is attached on its own.
    extra_ids = {r.id for r in extra or []}
    if extra:
        present = {r.id for r in rows}
        rows = [*rows, *(r for r in extra if r.id not in present)]

    # A hand row is nothing the bank re-posts (decision 242): it pairs as a
    # posted row does, never from what bank-pending rows leave.
    hand = matching.hand_rows(session, rows)

    def is_posted(row: Transaction) -> bool:
        return row.status == "posted" or row.id in extra_ids or row.id in hand

    # Positive merchant refunds and earned credits are not evidence of an
    # own-account transfer. Filter before pairing so a coincidental amount
    # cannot steal the actual counterpart. Explicit linking remains available.
    rows = [r for r in rows if not _income_credit(r)]
    rows = _one_per_bank_line(session, rows)
    rows.sort(key=lambda t: (t.date, t.created_at, t.id))
    suppressed = _suppressed_pairs(session)
    # In stages, each over the rows the stages before left (decisions 195,
    # 196, 205): every fit inside the household window, of both kinds (a
    # bank row's fits to one-sided rows and to waiting sides), so a row with
    # two candidates offers both; then, for a person or an agent only, every
    # fit within a transfer_link rule's own wider window; then the 7-day
    # band: joins, then one partner per row for pairs, posted rows first and
    # pending rows from what is left (#386).
    # Narrowed, the waiting sides are those of the transfers of ``amounts``
    # and of every entry that can still take its first receipt.
    sides = _WaitingSides(session, suppressed, among=among)
    wait = {r.id for r in rows if not is_posted(r)}
    order = {row.id: index for index, row in enumerate(rows)}
    found: list[tuple[core_matching.TransferCandidate, Transaction, Transaction]] = []
    # Where each pair was found: (stage step, 0 for a join to a waiting side
    # or 1 for a pair of rows), for the answer's order below.
    found_at: dict[tuple[uuid.UUID, uuid.UUID], tuple[int, int]] = {}
    step = 0

    def take(
        joins: list[tuple[core_matching.TransferCandidate, Transaction, Transaction]],
        stage: core_matching.Stage | None,
    ) -> None:
        """Offer ``joins`` and the stage's pairs; their rows leave. A stage
        that lists every fit sees the joined rows too, so a row with a
        waiting side and a bank row offers both (decision 196)."""
        nonlocal rows, step
        used = {r.id for _, outgoing, incoming in joins for r in (outgoing, incoming)}
        found.extend(joins)
        found_at.update(((p.outgoing_id, p.incoming_id), (step, 0)) for p, _, _ in joins)
        if stage is not None:
            every = isinstance(stage, core_matching.EveryFit)
            pairs, tx_of = matching.detect_transfer_pairs_for(
                session,
                rows if every else [r for r in rows if r.id not in used],
                stages=[stage],
                holds=holds,
                suppressed=suppressed,
                wait=wait,
            )
            found.extend((p, tx_of[p.outgoing_id], tx_of[p.incoming_id]) for p in pairs)
            found_at.update(((p.outgoing_id, p.incoming_id), (step, 1)) for p in pairs)
            used |= {i for p in pairs for i in (p.outgoing_id, p.incoming_id)}
        rows = [r for r in rows if r.id not in used]
        step += 1

    def unheld() -> list[Transaction]:
        return [r for r in rows if r.id not in holds]

    take(sides.fits(unheld(), above=-1, reach=lambda row, leg: days), core_matching.EveryFit(days))
    if not automatic:
        from purser import rules as rules_service

        declared_pairs = rules_service.declared_pairs(rules_service.load_active(session))

        def rule_reach(row: Transaction, leg: _OpenLeg) -> int:
            real = matching._real_leg(row)
            assert real is not None  # the pool guarantees it
            far = rules_service.declared_window(
                declared_pairs,
                real.account_id,
                leg.counterparty_account_id,
                Decimal(real.amount),
                row.date,
                legs=(row, leg.transfer),
            )
            return far if far is not None else -1

        declared = _declared_reach(session, rows, days)
        take(
            sides.fits(unheld(), above=days, reach=rule_reach),
            core_matching.EveryFit(declared) if declared is not None else None,
        )
        if band:
            take(
                sides.fits(
                    unheld(),
                    above=days,
                    reach=lambda row, leg: core_matching.TRANSFER_RECOMMEND_DAYS,
                ),
                core_matching.TRANSFER_RECOMMEND_DAYS,
            )

    # In the bank row's pool order: the outgoing row's, or for a join whose
    # outgoing side is the transfer, its row's; then each row's candidates
    # stage by stage, its joins to waiting sides before its pairs, nearest
    # first, then by the other side's (date, created_at, id). A full key, so
    # the order never rests on the order a query returned rows in: one row's
    # joins to two waiting sides used to follow the plan's row order, which
    # differs between the whole read and a narrowed one (#1431). For pairs
    # of rows it is the order the stages give (nearest first, then pool
    # order).
    def placed(
        item: tuple[core_matching.TransferCandidate, Transaction, Transaction],
    ) -> tuple[Any, ...]:
        pair, outgoing, incoming = item
        anchored = pair.outgoing_id in order
        other = incoming if anchored else outgoing
        at_step, kind = found_at[(pair.outgoing_id, pair.incoming_id)]
        return (
            order[pair.outgoing_id] if anchored else order.get(pair.incoming_id, -1),
            at_step,
            kind,
            pair.date_gap_days,
            other.date,
            other.created_at,
            other.id,
        )

    found.sort(key=placed)
    return found


# The most transfer candidates a save answers with (decision 242): nearest
# first, a few, so the person (or the agent) sees the likely one at once.
SAVE_CANDIDATES_LIMIT = 3


@dataclass(frozen=True)
class SaveCandidate:
    """One row the saved row may be the other side of a transfer with: the
    pair as ``confirm_transfer`` takes it, and the other row's account (a
    waiting side's: the transfer's other account) and date."""

    outgoing_id: uuid.UUID
    incoming_id: uuid.UUID
    other: Transaction
    account: Account
    days_apart: int


def save_candidates(
    session: Session, row: Transaction, *, limit: int = SAVE_CANDIDATES_LIMIT
) -> list[SaveCandidate]:
    """The transfer candidates of ``row`` (decision 242), for the answer to
    the save that made or changed it: the whole-history candidate list's
    pairs that name it (``candidate_pairs``), nearest first, at most
    ``limit``. The pool is narrowed to the rows of exactly its amount
    either way (``amounts``), which yields those pairs exactly. A row not in
    the pool (a transfer, a split, a schedule's occurrence) has none."""
    real = matching._real_leg(row)
    if real is None or row.split_account_id is not None:
        return []
    mine = [
        (pair, incoming if outgoing.id == row.id else outgoing)
        for pair, outgoing, incoming in candidate_pairs(
            session, amounts={abs(Decimal(real.amount))}
        )
        if row.id in (outgoing.id, incoming.id)
    ]
    mine.sort(key=lambda m: (m[0].date_gap_days, m[1].date, m[1].created_at, m[1].id))
    out: list[SaveCandidate] = []
    for pair, other in mine[:limit]:
        account = next(
            (p.account for p in matching._real_legs(other) if p.account_id != real.account_id),
            None,
        )
        if account is None:
            continue
        out.append(
            SaveCandidate(
                outgoing_id=pair.outgoing_id,
                incoming_id=pair.incoming_id,
                other=other,
                account=account,
                days_apart=pair.date_gap_days,
            )
        )
    return out


# The category sources that file a row on purpose (decision 401): a rule, or
# a person's or an agent's choice. Payee memory and the AI only guess.
_FILING_SOURCES = (*hand_entries.PERSON_SOURCES, "rule")


def filed(session: Session, row: Transaction) -> bool:
    """A rule, a person or an agent gave ``row`` a category (decision 401).
    The Uncategorized check only spares the audit read: an uncategorized row
    has no recorded source either."""
    from purser.feed.importer import UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME

    if not any(
        p.account.is_virtual
        and str(p.account.path) not in (UNCATEGORIZED_EXPENSE, UNCATEGORIZED_INCOME)
        for p in row.postings
    ):
        return False
    return hand_entries.category_source(session, row) in _FILING_SOURCES


class _TransferSignals:
    """Whether a pair carries evidence of a transfer beyond its amount and
    dates (decision 401): what ``plan_auto_links`` links on — a transfer
    word or the other account's name in either row's text, a transfer_link
    rule declaring the account pair, an active transfer schedule between the
    two accounts. The rules and schedules are read on first use."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._declared: list[DeclaredPair] | None = None
        self._scheduled: set[frozenset[uuid.UUID]] | None = None

    def vouch(self, outgoing: Transaction, incoming: Transaction) -> bool:
        out_leg, in_leg = matching._real_leg(outgoing), matching._real_leg(incoming)
        if out_leg is None or in_leg is None:
            return True  # not two one-sided rows: leave the card alone
        if core_matching.has_transfer_signal(
            text=_signal_text(outgoing), counterparty_name=in_leg.account.name
        ) or core_matching.has_transfer_signal(
            text=_signal_text(incoming), counterparty_name=out_leg.account.name
        ):
            return True
        from purser import rules as rules_service

        if self._declared is None:
            self._declared = rules_service.declared_pairs(rules_service.load_active(self._session))
        # Any declared window: the rule names the pair as a transfer.
        if (
            rules_service.pair_declared(
                self._declared,
                out_leg.account_id,
                in_leg.account_id,
                Decimal(out_leg.amount),
                outgoing.date,
                gap_days=0,
                legs=(outgoing, incoming),
            )
            is not None
        ):
            return True
        if self._scheduled is None:
            self._scheduled = {
                frozenset((schedule.account_id, schedule.counterparty_account_id))
                for schedule in _transfer_schedules(self._session).values()
                if schedule.counterparty_account_id is not None
            }
        return frozenset((out_leg.account_id, in_leg.account_id)) in self._scheduled


def _sync_amounts(session: Session, since: date_type) -> set[Decimal]:
    """The absolute amounts ``sync_candidate_suggestions`` needs the pairs
    of: ``candidate_amounts`` of the pairs whose newer leg is dated ``since``
    or later (as the register's lookback reads them), plus those of every row
    of an open card's correction chains, so a card that aged past the window
    is still read as a candidate and not withdrawn. ``candidate_pairs(
    amounts=...)`` yields exactly the whole history's pairs of those amounts
    (#1431). A date bound on the pool would not: the pairing is greedy, so an
    older row can take a newer row's partner."""
    amounts = candidate_amounts(session, since=since)
    # A card is known by its fingerprint, the roots of its two rows' chains:
    # read from it, the stored draft is never opened here.
    ids = {
        row_id
        for fingerprint in suggestions_service.open_transfer_pair_cards(session)
        for row_id in suggestions_service._pair_ids(fingerprint)
    }
    if ids:
        chain = ids.union(*bank_lineage.correction_chains(session, ids).values())
        amounts |= {
            Decimal(a)
            for a in session.scalars(
                _live_real_postings(func.abs(Posting.amount))
                .where(Posting.transaction_id.in_(chain))
                .distinct()
            )
        }
    return amounts


def sync_candidate_suggestions(
    session: Session, *, actor_token_id: uuid.UUID | None = None
) -> dict[str, int]:
    """The inbox side of the candidate list, run after every auto-link pass
    (the SimpleFIN and QIF/CSV imports, the daily job). The caller owns the
    commit.

    - A candidate whose rows are both POSTED and whose newer leg is at most
      ``suggestions.TRANSFER_PAIR_LOOKBACK_DAYS`` old gets its
      ``transfer.candidate`` event (once per pair, ever) and a
      ``transfer_pair`` card — created, re-opened if it was withdrawn, or
      refreshed. Older pairs stay in the register's whole-history list. A
      pair with a BANK pending row waits, as the auto paths do (§5): the
      bank posts a pending row as a new row, so its card would only churn —
      replaced, or withdrawn when the posted pair auto-links (#386 review).
      A transfer a person or an agent made that no bank row backs
      (``hand_made_unbacked``) is not such a row, whatever its status:
      nothing re-posts it, so a posted bank row's join to its waiting side
      is carded while the transfer is still pending (decision 223). Nor is a
      hand row, or a pending transfer whose side on a fed account waits for
      its bank row (``waiting_fed_sides``, decision 242).
    - An open card whose pair is no longer card-worthy at all (a row linked,
      absorbed, matched to a bill, corrected or voided; the pair unlinked; a
      closer row paired instead) is withdrawn. A card that merely aged past
      the window stays until it is decided: the window bounds what lands in
      the inbox, not how long a person may take.
    - Rejected pairs are suppressed, so they get neither.
    - A pair with no transfer signal (``_TransferSignals``) both of whose
      rows a rule, a person or an agent filed under a category gets no
      card, and an open one is withdrawn (#1459, decision 401): two
      deliberate filings and nothing else say it is not a transfer. One filed row
      still gets its card (#798): a merchant's rule also files the payment
      to that merchant's card. The register's candidate list is unchanged."""
    stats = {"transfer_pair_cards_created": 0, "transfer_pair_cards_withdrawn": 0}
    cutoff = clock.ledger_today() - timedelta(days=suggestions_service.TRANSFER_PAIR_LOOKBACK_DAYS)
    candidates = candidate_pairs(
        session,
        amounts=_sync_amounts(session, cutoff),
    )
    # A hand-made transfer no bank row backs waits for nothing the bank will
    # re-send: it is as settled a side as a posted row (decision 223).
    unposted = [
        row
        for _pair, outgoing, incoming in candidates
        for row in (outgoing, incoming)
        if row.status != "posted"
    ]
    made = [row for row in unposted if is_transfer_shaped(row)]
    # Nor does a hand row, or a transfer whose side on a fed account still
    # waits for its bank row (a merge of a pending or expected hand row,
    # decisions 225 and 242): only a bank pending row is re-sent.
    hand_made = (
        hand_made_unbacked(session, made)
        | set(waiting_fed_sides(session, rows=made))
        | matching.hand_rows(session, unposted)
    )

    def stays(row: Transaction) -> bool:
        return row.status == "posted" or row.id in hand_made

    posted = [
        (pair, outgoing, incoming)
        for pair, outgoing, incoming in candidates
        # a card waits until both of its bank rows post
        if stays(outgoing) and stays(incoming)
    ]
    # Two bank rows that are an entered transfer's two sides are one card,
    # the pair's (decision 404): its accept joins both. A card joining one
    # of them alone would leave the other counted beside the transfer, so
    # it is left out whenever the other row is there, the pair carded or
    # rejected (a rejection answers both rows).
    entered_legs = _open_transfer_legs(session, entered_only=True)
    if entered_legs:
        posted = [
            (pair, outgoing, incoming)
            for pair, outgoing, incoming in posted
            if not _joins_an_entered_pair(session, outgoing, incoming, entered_legs)
        ]
    keys = matching.card_keys(session, [(p.outgoing_id, p.incoming_id) for p, _, _ in posted])
    signals = _TransferSignals(session)
    live: set[str] = set()
    for pair, outgoing, incoming in posted:
        fingerprint = suggestions_service.transfer_pair_fingerprint(
            keys[(pair.outgoing_id, pair.incoming_id)]
        )
        if max(outgoing.date, incoming.date) < cutoff:
            live.add(fingerprint)
            continue
        if (
            filed(session, outgoing)
            and filed(session, incoming)
            and not signals.vouch(outgoing, incoming)
        ):
            continue  # not live: an open card for the pair is withdrawn (decision 401)
        live.add(fingerprint)
        matching._emit_transfer_candidate_once(session, pair)
        _, created = suggestions_service.upsert_transfer_pair_suggestion(
            session,
            outgoing=outgoing,
            incoming=incoming,
            amount=pair.amount,
            gap_days=pair.date_gap_days,
            actor_token_id=actor_token_id,
        )
        if created:
            stats["transfer_pair_cards_created"] += 1
    stale = [
        row
        for fingerprint, row_id in suggestions_service.open_transfer_pair_cards(session).items()
        if fingerprint not in live and (row := session.get(Suggestion, row_id)) is not None
    ]
    for row in stale:
        # False when a person decided the card since it was read (#497 review).
        if suggestions_service.withdraw_transfer_pair(
            session, row, actor_token_id=actor_token_id, reason="no_longer_candidate"
        ):
            stats["transfer_pair_cards_withdrawn"] += 1
    if stats["transfer_pair_cards_created"] or stats["transfer_pair_cards_withdrawn"]:
        log.info("transfer candidate cards", **stats)
    return stats


# ---------------------------------------------------------------------------
# Bracket conversion + unlink (DESIGN §3.3/§4/§5)
# ---------------------------------------------------------------------------


def transfer_shape(tx: Transaction) -> core.TransferShape | None:
    """The transfer shape ``tx``'s postings form, or None (DESIGN §3.3,
    decision 62). The ONE classifier behind every "is this a transfer?"
    question — the flat view, the MCP rows, unlink, conversions, the account
    purge — so a multi-posting row that merely touches two real accounts
    (#245) is never shown or handled as a transfer."""
    from purser import due_entries

    if tx.split_account_id is not None:
        # A split is never a transfer, whatever its shape (decision 118).
        return None
    if any(p.account is None for p in tx.postings):
        return None
    legs = [core.Leg(p.account_id, Decimal(p.amount), p.account.is_virtual) for p in tx.postings]
    if due_entries.is_plan(tx) and core.is_unsized_transfer(legs):
        return core.TransferShape.PLAIN
    return core.transfer_shape(legs)


def split_lines(tx: Transaction) -> int:
    """How many lines ``tx`` has when it is a split transaction — the rows
    carrying the split marker (DESIGN §3.3, decisions 87 and 118), category
    and ``[Account]`` lines alike — and 0 for every other row. A split is
    edited only through ``splits.split_transaction``: the categorize pass, a
    categorize rule's apply-history, the AI classifier and the transfer pool
    leave it alone."""
    if tx.split_account_id is None or any(p.account is None for p in tx.postings):
        return 0
    return core.split_line_count(
        [core.Leg(p.account_id, Decimal(p.amount), p.account.is_virtual) for p in tx.postings],
        tx.split_account_id,
    )


def outgoing_leg(tx: Transaction) -> Posting:
    """The side a transfer's money leaves. With no amount yet (a planned
    payment) it is the schedule's own account, which pays."""
    real = [p for p in tx.postings if not p.account.is_virtual]
    if not any(p.amount for p in real) and (session := object_session(tx)) is not None:
        schedule = session.get(Schedule, tx.schedule_id)
        real.sort(key=lambda p: schedule is None or p.account_id != schedule.account_id)
    return min(real, key=lambda p: Decimal(p.amount))


def is_transfer_shaped(tx: Transaction) -> bool:
    """A PLAIN transfer: two real legs that cancel. The shape bracket
    conversion re-points and absorption claims; a split loan payment is
    neither (its legs are both bank-backed and deliberately unequal)."""
    return transfer_shape(tx) is core.TransferShape.PLAIN


def is_transfer(tx: Transaction) -> bool:
    """Any transfer Purser creates: PLAIN, or a SPLIT loan payment."""
    return transfer_shape(tx) is not None


def split_remainder(tx: Transaction) -> Posting | None:
    """The interest/fee posting of a split loan payment; None for any other
    row, including a multi-posting row that is not Purser's split shape."""
    if transfer_shape(tx) is not core.TransferShape.SPLIT:
        return None
    return next(p for p in tx.postings if p.account.is_virtual)


def linked_original_clause(row: Any = Transaction) -> ColumnElement[bool]:
    """SQL test that a void row superseded by another row is one of its
    linked ORIGINALS (a merged or absorbed row), not an expected it settles:
    a match supersedes its expected as well, but that is a settlement — unlink
    releases it instead of resurrecting it (decision 65). Correlated with the
    enclosing query's ``transactions``."""
    return ~(
        select(Match.id)
        .where(
            Match.expected_id == row.id,
            Match.posted_id == row.superseded_by,
        )
        .correlate(row)
        .exists()
    )


def has_linked_originals(session: Session, tx_id: uuid.UUID) -> bool:
    return (
        session.execute(
            select(Transaction.id)
            .where(
                Transaction.superseded_by == tx_id,
                Transaction.status == "void",
                linked_original_clause(),
            )
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def backed_sides(
    session: Session, transfers: list[Transaction]
) -> set[tuple[uuid.UUID, uuid.UUID]]:
    """(transfer id, account id) of each side of these transfers that a bank
    line backs: ``_open_transfer_legs``'s test, for the rows a caller chose
    (a register page, the Unmatched view) instead of every live transfer. A
    side is backed by a bank row merged or absorbed into the transfer (a row
    holding its content hash, or one whose lineage holds an import row), or
    by the transfer itself when it is a bank row converted to ``[account]``
    (``_converted_bank_lines``). ``transfers`` are loaded with their
    postings and accounts."""
    if not transfers:
        return set()
    children = list(
        session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(
                Transaction.superseded_by.in_([t.id for t in transfers]),
                Transaction.status == "void",
                linked_original_clause(),
            )
        ).scalars()
    )
    lines = matching.bank_line_ids(
        session, [c for c in children if c.content_hash is None and c.origin != "import"]
    )
    backed: set[tuple[uuid.UUID, uuid.UUID]] = set()
    for child in (c for c in children if c.content_hash is not None or c.id in lines):
        for p in child.postings:
            if not p.account.is_virtual and child.superseded_by is not None:
                backed.add((child.superseded_by, p.account_id))
    return backed | _converted_bank_lines(session, transfers)


def posted_backed_sides(session: Session, transfer: Transaction) -> set[uuid.UUID]:
    """Accounts whose own bank line has posted on this transfer's lineage."""
    from purser import clearing

    if transfer.status != "posted" or not is_transfer_shaped(transfer):
        return set()
    return {
        account_id
        for (_, account_id), mark in clearing.bank_marks(session, [transfer]).items()
        if mark.status == "cleared"
    }


def entered_bank_offsets(
    session: Session, account_id: uuid.UUID, *, through: date_type | None = None
) -> tuple[Decimal, Decimal]:
    """Bank evidence less ledger postings for each entered transfer's side.

    The bank reads its own receipt date. The register reads the transfer's
    transaction date and includes any side still waiting for a receipt. A
    side a person marked cleared is in the bank's balance on the transfer's
    date.
    """
    from purser import clearing

    rows = (
        session.scalars(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(
                Posting.account_id == account_id,
                Transaction.entry_terms.is_not(None),
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Transaction.split_account_id.is_(None),
                bank_lineage.chain_head_clause(),
            )
        )
        .unique()
        .all()
    )
    entered = [row for row in rows if is_transfer_shaped(row)]
    dates = {row.id: row.date for row in entered}
    marks = {
        side: clearing.ClearingMark("cleared", dates[side[0]], marked=True)
        for side in clearing.marked_sides(session, dates)
    } | clearing.bank_marks(session, entered)
    posted = included = Decimal(0)
    for row in entered:
        amount = next(p.amount for p in row.postings if p.account_id == account_id)
        if through is None or row.date <= through:
            included -= amount
            if row.status == "posted":
                posted -= amount
        mark = marks.get((row.id, account_id))
        if mark is not None and (
            through is None or (mark.date is not None and mark.date <= through)
        ):
            included += amount
            if mark.status == "cleared":
                posted += amount
    return posted, included


def hand_made_unbacked(session: Session, rows: list[Transaction]) -> set[uuid.UUID]:
    """The ids of the ``rows`` that are entered transfers no bank row backs
    (decision 230): live (expected, pending or posted, the current row of its
    correction chain), made by a person or an agent or entered from a
    schedule (``entry_terms`` set), PLAIN (two real legs, no
    split), with no linked original and no converted bank line behind either
    side. Such a transfer is edited from either account and both legs move
    together: in place while expected or pending (``set_amount_in_place``),
    through the reviewed correction once posted (``historical_edits``). One
    answer for a register page, in a fixed number of queries, none when the
    page holds no such transfer. ``rows`` are loaded with their postings
    and accounts."""
    live = (core.Status.EXPECTED.value, core.Status.PENDING.value, core.Status.POSTED.value)
    made = [
        t
        for t in rows
        if (t.origin in hand_entries.HAND_ENTRY_ORIGINS or t.entry_terms is not None)
        and t.status in live
        and t.superseded_by is None
        and is_transfer_shaped(t)
    ]
    if not made:
        return set()
    ids = [t.id for t in made]
    out = set(ids)
    # A linked original (a merged or absorbed row, whoever made it): the
    # transfer is unlinked first, as before.
    out -= set(
        session.execute(
            select(Transaction.superseded_by)
            .where(
                Transaction.superseded_by.in_(ids),
                Transaction.status == "void",
                linked_original_clause(),
            )
            .distinct()
        ).scalars()
    )
    # A corrected original: its replacement is the row to edit.
    out -= set(
        session.execute(
            select(Transaction.reverses_id).where(Transaction.reverses_id.in_(ids))
        ).scalars()
    )
    out -= {
        transfer_id
        for transfer_id, _account in _converted_bank_lines(
            session, [t for t in made if t.id in out]
        )
    }
    return out


def waiting_fed_sides(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    rows: list[Transaction] | None = None,
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """``{transfer id: the accounts whose side of it waits for the bank's
    row}`` (decision 225, the register's Unmatched view): pending PLAIN
    transfers a person or an agent made, with a side on an open account that
    has a bank feed and that no bank line backs yet (``backed_sides``). With
    ``account_id`` only a side on that account counts.

    Read for ``rows`` (a register page, loaded with postings and accounts)
    or, without them, from the ledger: narrowed in SQL to pending rows of
    origin human or agent with a leg on a fed account before any backing is
    read, so the cost follows the handful of such rows, never the account's
    history."""
    if rows is None:
        from purser.assets import VALUE_CHANGE_TYPES

        fed = select(Posting.transaction_id).join(Account, Account.id == Posting.account_id)
        fed = fed.where(
            Account.is_virtual.is_(False),
            Account.connection_id.is_not(None),
            # A loan's or property's side never waits (decision 406,
            # ``hand_entries.sends_own_rows``), as ``waits`` says below.
            Account.type.not_in(VALUE_CHANGE_TYPES),
            Account.closed_at.is_(None),
        )
        if account_id is not None:
            fed = fed.where(Posting.account_id == account_id)
        rows = list(
            session.execute(
                select(Transaction)
                .options(selectinload(Transaction.postings).selectinload(Posting.account))
                .where(
                    or_(
                        (Transaction.status == core.Status.PENDING.value)
                        & Transaction.origin.in_(hand_entries.HAND_ENTRY_ORIGINS),
                        Transaction.entry_terms.is_not(None)
                        & Transaction.status.in_(matching.MATCHABLE_STATUSES),
                    ),
                    Transaction.split_account_id.is_(None),
                    Transaction.superseded_by.is_(None),
                    Transaction.id.in_(fed),
                )
            ).scalars()
        )

    def waits(leg: Posting) -> bool:
        return (
            hand_entries.sends_own_rows(leg.account)
            and leg.account.closed_at is None
            and (account_id is None or leg.account_id == account_id)
        )

    made = [
        t
        for t in rows
        if (
            (t.status == core.Status.PENDING.value and t.origin in hand_entries.HAND_ENTRY_ORIGINS)
            or (t.entry_terms is not None and t.status in matching.MATCHABLE_STATUSES)
        )
        and t.superseded_by is None
        and is_transfer_shaped(t)
        and any(waits(leg) for leg in t.postings)
    ]
    if not made:
        return {}
    backed = backed_sides(session, made)
    out: dict[uuid.UUID, set[uuid.UUID]] = {}
    for t in made:
        sides = {
            leg.account_id
            for leg in t.postings
            if waits(leg) and (t.id, leg.account_id) not in backed
        }
        if sides:
            out[t.id] = sides
    return out


def _perspective_leg(session: Session, tx: Transaction, account_ref: str | None) -> Posting:
    """The leg an amount edit of a PLAIN transfer is read from: the side
    ``account_ref`` names, else a schedule instance's schedule account, else
    none — an amount means nothing without a side (decision 56)."""
    legs = {p.account_id: p for p in tx.postings}
    if account_ref is not None:
        account = ledger_service.resolve_account(session, account_ref)
        if account.id not in legs:
            raise LedgerError(f"{account.path} is not a side of this transfer")
        return legs[account.id]
    if tx.schedule_id is not None and tx.entry_terms is None:
        schedule = session.get(Schedule, tx.schedule_id)
        if schedule is not None and schedule.account_id in legs:
            return legs[schedule.account_id]
    sides = " or ".join(sorted(str(p.account.path) for p in tx.postings))
    raise LedgerError(f"name the side whose leg amount is (account={sides})")


def set_amount_in_place(
    session: Session, *, tx: Transaction, amount: Decimal, account_ref: str | None
) -> None:
    """The amount edit of an expected or pending transfer (DESIGN §3.3/§4,
    decision 78): ``amount`` is the leg of the side ``account_ref`` names (a
    schedule instance defaults to its schedule account), that leg takes it and
    the other leg its negation — zero-sum by construction, the direction
    fixed. Everything is validated before a posting changes; the caller
    (``ledger.update_transaction``) keeps pin, review mark, balance mark and
    the ``transaction.update`` audit.

    Refused: a split loan payment (its legs are its bank rows, deliberately
    unequal) and any transfer carrying linked bank rows — the bank amounts
    are the truth there, so the correction is an unlink."""
    if tx.status not in (core.Status.EXPECTED.value, core.Status.PENDING.value):
        raise LedgerError(f"a {tx.status} transfer is not edited in place")
    shape = transfer_shape(tx)
    if shape is core.TransferShape.SPLIT:
        raise LedgerError(
            "a split loan payment's amounts are its bank transactions; unlink it and confirm again"
        )
    if shape is not core.TransferShape.PLAIN:
        raise LedgerError("only a transfer's two legs can be edited this way")
    if has_linked_originals(session, tx.id):
        raise LedgerError(
            "this transfer carries linked bank transactions; unlink it first to change its amount"
        )
    leg = _perspective_leg(session, tx, account_ref)
    other = next(p for p in tx.postings if p is not leg)
    new_amount = core.quantize(amount)
    if new_amount == 0:
        raise LedgerError("amount must be nonzero")
    current = Decimal(leg.amount)
    if current:
        money_out = current < 0
    else:  # a planned payment with no amount yet leaves the schedule's account
        schedule = session.get(Schedule, tx.schedule_id)
        money_out = schedule is not None and leg.account_id == schedule.account_id
    if (new_amount < 0) != money_out:
        raise LedgerError(
            f"amount {new_amount} would reverse this transfer: its {leg.account.path} leg "
            f"is {current}; keep that sign, or name the other side in account"
        )
    leg.amount = new_amount
    other.amount = -new_amount


def posted_edit_refusal(session: Session, tx: Transaction) -> str:
    """Why a posted transfer cannot be edited in place, and what corrects it:
    a posted transfer is never re-booked in place (DESIGN §3.3/§4). One with
    bank rows is unlinked; a hand-made one no bank row backs is corrected by
    the reviewed edit, both legs together (decision 230); a bank row that was
    converted to a transfer is converted back."""
    if has_linked_originals(session, tx.id):
        return (
            "a posted transfer is corrected by unlinking it: its bank transactions come back "
            "as separate transactions to correct and link again"
        )
    if tx.id in hand_made_unbacked(session, [tx]):
        return (
            "a posted transfer is corrected by a reviewed edit: preview it with "
            f"POST /transactions/{tx.id}/edit-preview (account names the side an amount "
            "is for), then confirm with edit-apply; both legs are corrected together"
        )
    return (
        "a posted transfer cannot be edited; convert it back to a category "
        "(category plus account) and correct that row"
    )


def _require_commit(token: ApiToken | None, what: str) -> None:
    """``token=None`` is the system actor — the scheduled categorize pass and
    the rule engine run that way, and the caller gates scope upstream (the
    same convention as ``reverse_and_replace_with_specs`` and
    ``matching._confirm_transfer_pair``)."""
    if token is not None and not security.can_write(token.scopes):
        raise LedgerError(f"{what} requires write scope")


def _audit_convert(
    session: Session, *, tx: Transaction, token: ApiToken | None, before: dict[str, Any]
) -> None:
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="transfer.convert",
        entity_type="transaction",
        entity_id=tx.id,
        before=before,
        after=ledger_service._tx_audit_shape(tx, ledger_service._specs_of(tx)),
    )


class MachineAnswerRefused(LedgerError):
    """An automatic '[account]' answer that would make a transfer of a pair a
    person rejected or unlinked (#386 review): no answer, never a conversion."""


@dataclass(frozen=True)
class _Pick:
    """What a conversion pairs with — the transfer to absorb into, or the
    counterpart to merge with — and whether the machine path left a
    candidate out only because a person rejected or unlinked that pair, or
    because two candidates fit and which one is the person's to say
    (decision 205)."""

    chosen: Transaction | None
    refused: bool = False


def _absorb_target_for_convert(
    session: Session,
    *,
    row: Transaction,
    real: Posting,
    target_account_id: uuid.UUID,
    auto_pairing: bool = False,
    pairs: SuppressedPairs | None = None,
) -> _Pick:
    """An existing live transfer connecting exactly (row's account <-> target)
    whose row-side leg is unbacked and matches amount + window. Explicit user
    intent: no name signal, no unlink suppression.

    ``auto_pairing`` is the rule path (DESIGN §5): the rule names the account,
    so the pairing must follow ``auto_link_pass``'s rules
    instead — posted rows only, and a pair a human unlinked or rejected stays
    unlinked, including through a transfer converted from its other side
    (#386 review).
    """
    window = _window()
    hand = matching.hand_rows(session, [row])
    in_reach = [
        leg
        for leg in _open_transfer_legs(session, account_id=real.account_id)
        if _waiting_fit(session, leg, row, real, hand)
        and leg.counterparty_account_id == target_account_id
        and (leg.first_entry_receipt or abs(row.date - leg.transfer.date) <= window)
        and leg.transfer.id != row.id
    ]
    candidates, refused = in_reach, False
    if auto_pairing and in_reach:
        suppressed = _unlinked_absorbs(session)
        suppressed_pairs = (pairs or SuppressedPairs()).get(session)
        sources = (
            _conversion_sources(session, {leg.transfer.id for leg in in_reach})
            if suppressed_pairs
            else {}
        )
        rejected = {
            leg.transfer.id
            for leg in in_reach
            if suppressed_pairs
            and _pair_suppressed(row.id, leg.transfer.id, sources, suppressed_pairs)
        }
        refused = bool(rejected)
        candidates = [
            leg
            for leg in in_reach
            if row.status == "posted"
            and (leg.transfer.status == "posted" or leg.transfer.entry_terms is not None)
            and not _absorb_unlinked(suppressed, leg.transfer, row)
            and leg.transfer.id not in rejected
        ]
        if len(candidates) > 1 or (
            candidates
            and _other_fits(
                session,
                row=row,
                real=real,
                waiting_side=candidates[0],
            )
        ):
            # The row fits two waiting sides, or a bank row besides this one,
            # or another row fits this waiting side (decisions 196, 205):
            # which pair it is, is the person's to say, so the machine's
            # answer waits as cards.
            return _Pick(None, refused=True)
    if not candidates:
        return _Pick(None, refused=refused)
    best = min(
        candidates,
        key=lambda leg: (
            abs((row.date - leg.transfer.date).days),
            leg.transfer.created_at,
            leg.transfer.id,
        ),
    )
    return _Pick(best.transfer, refused=refused)


def _other_fits(
    session: Session,
    *,
    row: Transaction,
    real: Posting,
    counterpart: Transaction | None = None,
    waiting_side: _OpenLeg | None = None,
) -> bool:
    """Whether a machine conversion's pair is not the only fit of both its
    sides (decisions 196, 205): ``row`` (its bank leg ``real``) has a fit
    besides ``counterpart`` (a one-sided bank row) or ``waiting_side``, or
    that partner has a fit besides ``row``. Judged with the auto-link pass's
    own fit rules over the rows around the pair: the candidate pool, pair
    fits through ``matching.detect_transfer_pairs_for`` (currency, holds,
    pairs a person rejected or unlinked) and joins through ``_WaitingSides``
    (unlinked or rejected joins, the transfer's own file import), inside the
    household window."""
    days = appsettings.transfer_window_days()
    window = timedelta(days=days)
    amount = Decimal(real.amount)
    dates = [row.date]
    if counterpart is not None:
        dates.append(counterpart.date)
    if waiting_side is not None:
        dates.append(waiting_side.transfer.date)
    nearby = set(
        session.execute(
            select(Transaction.id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                # An open hand entry is a fit too, as in the plan (decision 242).
                Transaction.status.in_([*matching.MATCHABLE_STATUSES, "expected"]),
                Transaction.superseded_by.is_(None),
                Posting.amount.in_((amount, -amount)),
                Transaction.date >= min(dates) - window,
                Transaction.date <= max(dates) + window,
            )
        ).scalars()
    ) | {row.id}
    pool, holds = matching.transfer_pool(session, only=nearby)
    pool = _one_per_bank_line(session, pool)
    suppressed = _suppressed_pairs(session)
    fits, _ = matching.detect_transfer_pairs_for(
        session,
        pool,
        stages=[core_matching.EveryFit(days)],
        holds=holds,
        suppressed=suppressed,
    )
    joins = _WaitingSides(session, suppressed).fits(
        [r for r in pool if r.id not in holds], above=-1, reach=lambda r, leg: days
    )
    degree = Counter(i for f in fits for i in (f.outgoing_id, f.incoming_id))
    rows_in_pool = {r.id for r in pool}
    degree.update(r.id for _, out, inc in joins for r in (out, inc) if r.id in rows_in_pool)
    if degree[row.id] > 1:
        return True
    if counterpart is not None:
        return degree[counterpart.id] > 1
    if waiting_side is not None:
        transfer_id = waiting_side.transfer.id
        return sum(1 for _, out, inc in joins if transfer_id in (out.id, inc.id)) > 1
    return False


def _counterpart_in(
    session: Session,
    *,
    account_id: uuid.UUID,
    amount: Decimal,
    row: Transaction,
    auto_pairing: bool = False,
    pairs: SuppressedPairs | None = None,
) -> _Pick:
    """A live one-sided row in the target account with the opposite amount
    inside the window — the merge case of an explicit conversion.

    ``auto_pairing`` narrows the pool to what ``auto_link_pass`` would accept
    (DESIGN §11 rule 5): rows of the transfer pool only (``matching.
    transfer_pool(automatic=True)`` — never a manual row, nor a replacement in
    which a person or an agent set a category: merging it would discard that
    decision, #386 review; a card may still offer the pair, #798),
    **posted rows only** — a bank-pending row can come back posted under a
    different description, and consuming it in a merge first turns that
    rehash into a duplicated leg — and pairs a human unlinked or rejected
    stay unlinked (#386).

    A counterpart the matcher holds for an expected transfer to ``row``'s
    account is still a counterpart (decision 65, the auto-link pool's rule):
    without it, converting the late side made a second copy of the held
    leg. ``row`` must not hold a match itself — one merge carries one.
    """
    window = _window()
    rows = session.execute(
        select(Transaction)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            # An open hand entry is a counterpart too (decision 242).
            or_(
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                hand_entries.hand_entry_clause(),
            ),
            Transaction.superseded_by.is_(None),
            bank_lineage.chain_head_clause(),
            ~matching.trade_cash_clause(),
            ~voids.voided_clause(),
            Transaction.id != row.id,
            Posting.account_id == account_id,
            Posting.amount == amount,
            Transaction.date >= row.date - window,
            Transaction.date <= row.date + window,
        )
        .distinct()
    ).scalars()
    one_sided = [
        t
        for t in rows
        if matching._real_leg(t) is not None and matching._real_leg(t).account_id == account_id  # type: ignore[union-attr]
    ]
    # Matched — or held — through the correction chain, as the pool reads it
    # (#386 review): a match stays on the corrected original, so a
    # replacement whose original settles a bill is that bill's bank row, and
    # a held one comes back below with its hold.
    matched = matching._live_matches_on_lineage(session, [*one_sided, row])
    one_sided = [t for t in one_sided if t.id not in matched]
    row_leg = matching._real_leg(row)
    row_is_held = row.id in matched
    if row_leg is not None and not row_is_held:
        held = [
            hold.row
            for hold in matching._transfer_holds(session, account_id=account_id).values()
            if hold.pair_account_id == row_leg.account_id
            and hold.row.id != row.id
            and abs(hold.row.date - row.date) <= window
            and (leg := matching._real_leg(hold.row)) is not None
            and leg.account_id == account_id
            and Decimal(leg.amount) == amount
        ]
        # _transfer_holds holds chain heads only, so a corrected row never
        # reaches here.
        one_sided += held
    refused = False
    if auto_pairing:
        pool, _ = matching.transfer_pool(session, only=[t.id for t in one_sided], automatic=True)
        in_pool = {t.id for t in pool}
        suppressed = (pairs or SuppressedPairs()).get(session)
        eligible = [t for t in one_sided if t.id in in_pool]
        # A row entered by hand there is the person's side, which the
        # machine never takes (decision 242): converting in place would put a
        # second copy beside it, so the answer waits as the pair's card.
        refused = any((row.id, t.id) in suppressed for t in eligible) or bool(
            matching._hand_rows(session, only=[t.id for t in one_sided])
        )
        one_sided = [
            t
            for t in eligible
            if row.status == "posted" and t.status == "posted" and (row.id, t.id) not in suppressed
        ]
        row_leg_now = matching._real_leg(row)
        if len(one_sided) > 1 or (
            one_sided
            and row_leg_now is not None
            and _other_fits(session, row=row, real=row_leg_now, counterpart=one_sided[0])
        ):
            # Two exact counterparts, or this counterpart or the row has
            # another fit of either kind (decisions 196, 205): which pair it
            # is, is the person's to say, so the machine's answer waits as
            # cards.
            return _Pick(None, refused=True)
    if not one_sided:
        return _Pick(None, refused=refused)
    chosen = min(one_sided, key=lambda t: (abs((row.date - t.date).days), t.created_at, t.id))
    if auto_pairing and row_leg is not None and chosen.id not in matched:
        answer = _account_answers(session, [chosen]).get(chosen.id)
        if _account_answer_conflicts(answer, row_leg.account_id):
            return _Pick(None, refused=True)
    return _Pick(chosen, refused=refused)


# The most rows a person is offered to link by hand (decision 195): nearest
# first, so a monthly amount's few nearest months.
PARTNERS_LIMIT = 5


def transfer_partners(
    session: Session, *, row: Transaction, account_id: uuid.UUID
) -> list[Transaction]:
    """The rows ``row`` may be linked with by hand as a transfer to
    ``account_id`` whatever their dates (#798, decision 195): that account's
    live one-sided rows of exactly the opposite amount in the same currency
    (the transfer pool: bank rows of any category, a held leg included, and
    rows entered by hand, decision 242), nearest date first, then the
    earlier created, at most PARTNERS_LIMIT. A pure read: the person picks
    one, and ``confirm_transfer`` links it."""
    if is_transfer_shaped(row):
        return waiting_side_partners(session, row, account_id)
    real = matching._real_leg(row)
    held, _ = matching.transfer_pool(session, only=[row.id])
    if real is None or row.id not in {t.id for t in held}:
        # Only a row the transfer pool holds: a live one-sided row, never a
        # split (decision 118), a merged or a voided one.
        raise LedgerError("only a live one-sided row can be linked as a transfer")
    if real.account_id == account_id:
        raise LedgerError("transfer accounts must differ")
    amount = -Decimal(real.amount)
    ids = (
        session.execute(
            select(Transaction.id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                or_(
                    Transaction.status.in_(matching.MATCHABLE_STATUSES),
                    hand_entries.hand_entry_clause(),
                ),
                Transaction.superseded_by.is_(None),
                Transaction.id != row.id,
                Posting.account_id == account_id,
                Posting.amount == amount,
            )
            .distinct()
        )
        .scalars()
        .all()
    )
    if not ids:
        return []
    pool, _ = matching.transfer_pool(session, only=ids)
    currency = real.currency.strip()
    open_entries = matching.hand_rows(session, [row, *pool])
    found = [
        t
        for t in pool
        if (leg := matching._real_leg(t)) is not None
        and leg.account_id == account_id
        and leg.currency.strip() == currency
        # Two open hand entries are never a pair (decision 242).
        and not (
            row.id in open_entries
            and t.id in open_entries
            and hand_entries.is_hand_entry(row)
            and hand_entries.is_hand_entry(t)
        )
    ]
    found.sort(key=lambda t: (abs((t.date - row.date).days), t.created_at, t.id))
    return found[:PARTNERS_LIMIT]


def waiting_side_partners(
    session: Session, transfer: Transaction, account_id: uuid.UUID
) -> list[Transaction]:
    side = next(
        iter(_open_transfer_legs(session, account_id=account_id, among=[transfer.id])), None
    )
    if side is None:
        return []
    candidates = set(
        session.scalars(
            select(Posting.transaction_id)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.account_id == account_id,
                Posting.amount == side.amount,
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.split_account_id.is_(None),
                Transaction.superseded_by.is_(None),
            )
        )
    )
    if not candidates:
        return []
    pool, held = matching.transfer_pool(session, only=candidates)
    hand = matching.hand_rows(session, pool)
    found = [
        row
        for row in pool
        if row.id not in held
        and (leg := matching._real_leg(row)) is not None
        and _waiting_fit(session, side, row, leg, hand)
    ]
    found.sort(key=lambda row: (abs((row.date - transfer.date).days), row.created_at, row.id))
    return found[:PARTNERS_LIMIT]


def synced_account(account: Account) -> bool:
    from purser.feed import drift

    return (
        account.closed_at is None
        and account.connection_id is not None
        and drift.checked_type(account.type, feed_balance_is_cash=account.feed_balance_is_cash)
    )


def machine_answer_refusal(
    session: Session,
    tx: Transaction,
    target_id: uuid.UUID,
    *,
    pairs: SuppressedPairs | None = None,
) -> str | None:
    """Why an automated bracket answer cannot be applied now, if anything.

    An eligible pair takes the household matching option. Rejected and
    contested pairs stay separate. A synced target needs its own bank row
    before a bracket answer can record a side there.
    """
    target = session.get(Account, target_id)
    real = matching._real_leg(tx)
    if (
        target is None
        or target.is_virtual
        or real is None
        or real.account_id == target.id
        or tx.status not in matching.MATCHABLE_STATUSES
    ):
        return None
    absorb = _absorb_target_for_convert(
        session, row=tx, real=real, target_account_id=target.id, auto_pairing=True, pairs=pairs
    )
    if absorb.chosen is not None:
        # Joining a waiting side waits for approval under "Recommend" too
        # (decision 196: the card shows it).
        return None if appsettings.matches_on_its_own() else "recommend"
    counterpart = _counterpart_in(
        session,
        account_id=target.id,
        amount=-Decimal(real.amount),
        row=tx,
        auto_pairing=True,
        pairs=pairs,
    )
    from purser import merges  # function-local, as merges imports this module

    if counterpart.chosen is not None:
        return None if appsettings.matches_on_its_own() else "recommend"
    if absorb.refused or counterpart.refused:
        return "not_a_transfer"
    if synced_account(target):
        return "waiting_for_bank"
    if not appsettings.matches_on_its_own() and merges.feed_connected(target):
        return "recommend"
    return None


def convert_to_transfer(
    session: Session,
    *,
    tx: Transaction,
    target_ref: str,
    token: ApiToken | None,
    auto_pairing: bool = False,
    pairs: SuppressedPairs | None = None,
) -> Transaction:
    """Category '[target]' semantics: make ``tx`` a transfer to ``target``.

    Resolution order: absorb into an existing transfer connecting the two
    accounts, else merge with a live one-sided counterpart in the target
    account, else convert in place (pending re-points the category leg;
    posted becomes a reversal + transfer-shaped replacement).

    ``token=None`` is the system actor (scope gated upstream).
    ``auto_pairing=True`` is the rule path. The rule names the account, and
    ``auto_link_pass`` sets the criteria for which rows can absorb or merge:
    rows of the transfer pool, posted rows
    only, unlinked and rejected pairs left alone. When those were its only
    candidates, the answer is refused (``MachineAnswerRefused``, asked first
    by ``machine_answer_refusal``) instead of converting in place: "not a
    transfer" means automation never makes either row a transfer to the
    other's account (#386 review). A corrected original is refused before
    any of it.
    """
    target = ledger_service.resolve_account(session, target_ref)
    if target.is_virtual:
        raise LedgerError(f"{target.path} is a category — transfers connect two real accounts")
    lock_transfer_accounts(session, [tx], also=[target.id], skip_locked=auto_pairing)
    # Before anything that absorbs or merges the row (#386 review): a
    # corrected original absorbed or merged would leave its replacement live
    # beside the transfer, the money counted twice. Locked first, so a
    # concurrent correction or merge of the row is seen. The machine path
    # never waits on a row another writer holds (a sale linking it, decision
    # 103): it skips it (RowBusy) for its next pass.
    if auto_pairing:
        ledger_service.lock_transaction(session, tx.id, skip_locked=True)
    ledger_service.lock_rows(session, [tx])
    if tx.status == core.Status.VOID or tx.superseded_by is not None:
        raise ledger_service.RowChanged(f"transaction {tx.id} is {tx.status}")
    ledger_service.refuse_corrected(session, tx)
    # A trade's cash, or the bank row a trade linked, moves only with its
    # trade (decision 103): no absorb, merge or in-place conversion takes it.
    ledger_service.refuse_trade_cash_lineage(session, tx, what="become a transfer")

    if is_transfer(tx):
        return _repoint_transfer(session, tx=tx, target_account=target, token=token)

    real, category_leg = ledger_service._flat_legs(tx)
    if real.account_id == target.id:
        raise LedgerError("transfer accounts must differ")
    if real.currency.strip() != target.currency.strip():
        raise LedgerError("currency mismatch (v1 has no FX)")
    amount = Decimal(real.amount)
    # An expected row with no schedule made a transfer with a bank feed on
    # one side only would lose the other side when the bank row settles it
    # (#824): refused here as at create.
    hand_entries.refuse_one_sided_transfer(
        status=tx.status,
        schedule_id=tx.schedule_id,
        from_account=real.account if amount < 0 else target,
        to_account=target if amount < 0 else real.account,
    )
    signal = "rule" if auto_pairing else "user"

    if tx.status in matching.MATCHABLE_STATUSES:
        absorb = _absorb_target_for_convert(
            session,
            row=tx,
            real=real,
            target_account_id=target.id,
            auto_pairing=auto_pairing,
            pairs=pairs,
        )
        if absorb.chosen is not None:
            _require_commit(token, "absorbing into an existing transfer")
            _absorb_row(
                session,
                row=tx,
                transfer=absorb.chosen,
                account_id=real.account_id,
                amount=amount,
                signal=signal,
                actor_token_id=token.id if token else None,
                recheck_selection=auto_pairing,
            )
            return absorb.chosen

        counterpart = _counterpart_in(
            session,
            account_id=target.id,
            amount=-amount,
            row=tx,
            auto_pairing=auto_pairing,
            pairs=pairs,
        )
        if counterpart.chosen is not None:
            _require_commit(token, "linking a transfer pair")
            outgoing, incoming = (
                (tx, counterpart.chosen) if amount < 0 else (counterpart.chosen, tx)
            )
            return matching._confirm_transfer_pair(
                session,
                outgoing=outgoing,
                incoming=incoming,
                token=token,
                card_reason="transfer.convert",
                skip_busy=auto_pairing,
                recheck_selection=auto_pairing,
            )
        if absorb.refused or counterpart.refused:
            # "Not a transfer" means automation never makes either row a
            # transfer to the other's account (#386 review): converted in
            # place, the row would carry that account a second copy of the
            # money its rejected counterpart already holds there.
            raise MachineAnswerRefused(
                f"{target.path} holds a counterpart this row is not linked with on its own: a"
                " pair a person said is not a transfer, or two that fit"
            )

    if auto_pairing and synced_account(target):
        raise MachineAnswerRefused(f"{target.path} has a bank feed: wait for its bank transaction")

    if tx.status == core.Status.POSTED:
        _require_commit(token, "converting a posted transaction")
        return convert_posted_leg(session, tx=tx, real=real, target=target, token=token)

    before = ledger_service._tx_audit_shape(tx, ledger_service._specs_of(tx))
    # Assign the relationship (not just the FK): the session keeps objects
    # live across commit (expire_on_commit=False), so serializers reading
    # posting.account must see the new account immediately.
    category_leg.account = target
    session.flush()
    # The category leg just became a REAL leg: ``target`` gains this row.
    balances.mark_dirty(session, tx.date)
    _audit_convert(session, tx=tx, token=token, before=before)
    _emit_converted(
        session,
        transfer=tx,
        own_account_id=real.account_id,
        target=target,
        automated=auto_pairing,
    )
    return tx


def convert_posted_leg(
    session: Session,
    *,
    tx: Transaction,
    real: Posting,
    target: Account,
    token: ApiToken | None,
    carried: dict[str, Any] | None = None,
) -> Transaction:
    """Give this bank row its transfer leg, keeping its posted date and bank lineage.

    ``carried`` is the record of a match's conversion of the pending this
    row posted from (``replacement.carried_conversion``, #1299): written on
    this conversion, so undoing that match finds it here."""
    amount = Decimal(real.amount)
    specs = core.expand_transfer(
        from_account_id=real.account_id if amount < 0 else target.id,
        to_account_id=target.id if amount < 0 else real.account_id,
        amount=abs(amount),
        currency=real.currency.strip(),
    )
    replacement = ledger_service.reverse_and_replace_with_specs(
        session,
        tx=tx,
        token=token,
        replacement_specs=specs,
        action="transfer.convert" if carried is None else "transaction.categorize",
        audit_extra=None if carried is None else {**carried, "category": f"[{target.path}]"},
    )
    _emit_converted(session, transfer=replacement, own_account_id=real.account_id, target=target)
    return replacement


def pending_bank_side_waits(session: Session, pending: Transaction, target: Account) -> bool:
    """Whether the pending transfer's automated category can no longer post the far side."""
    if not synced_account(target) or (pending.id, target.id) in backed_sides(session, [pending]):
        return False
    conversion = session.scalars(
        select(Event)
        .where(Event.entity_id == pending.id, Event.type == "transfer.converted")
        .order_by(Event.at.desc(), Event.id.desc())
        .limit(1)
    ).first()
    if conversion is None:
        return False
    if "automated" in conversion.payload:
        return bool(conversion.payload["automated"])
    for entry in session.scalars(
        select(AuditLog)
        .where(
            AuditLog.entity_id == pending.id,
            AuditLog.at >= conversion.at,
            AuditLog.action.in_(
                ("transaction.categorize", "transaction.update", "transfer.convert")
            ),
        )
        .order_by(*audit.latest_first())
    ):
        after = (entry.before_after or {}).get("after") or {}
        if entry.action == "transaction.categorize":
            return after.get("source") in {"rule", "ai", "deterministic"}
        if after.get("source") == "person":
            return False
        if entry.action == "transfer.convert":
            return entry.actor_token_id is None
    # The old event cannot distinguish a person's transfer once every audit
    # entry describing it has expired. Preserve the existing recorded transfer.
    return False


def posting_for_pending_transfer(
    session: Session, successor: Transaction | None, own: Posting, *, staged: bool = False
) -> tuple[Transaction, Posting] | None:
    """A usable posted bank line. A choice or match on it has authority of its own."""
    if successor is None:
        return None
    head = ledger_service.lock_transaction(
        session, bank_lineage.current_rows(session, [successor.id])[successor.id]
    )
    legs = hand_entries.flat_category(head)
    if (
        legs is None
        or (head.status != "posted" and not (staged and head.id == successor.id))
        or legs[0].account_id != own.account_id
        or legs[0].amount != own.amount
        or legs[0].account.closed_at is not None
        or hand_entries.category_chosen_by_person(session, head)
        or matching.live_match_on(session, head)
    ):
        return None
    return head, legs[0]


def settle_pending_transfer(
    session: Session,
    *,
    pending: Transaction,
    posted: tuple[Transaction, Posting],
    target: Account,
    carried: dict[str, Any] | None = None,
) -> None:
    """Carry the chosen destination and its bank backing onto a verified posted row."""
    head, real = posted
    transfer = convert_posted_leg(
        session, tx=head, real=real, target=target, token=None, carried=carried
    )

    # Only an absorbed row is transferable evidence. Match settlements and
    # earlier sightings have their own lifecycle.
    for child_id, prior_status in _prior_statuses_for(session, pending.id).items():
        child = ledger_service.lock_transaction(session, uuid.UUID(child_id))
        if child.status != "void" or child.superseded_by != pending.id:
            continue
        restored, _ = resurrect_original(
            session, child, status=core.Status(prior_status), token=None
        )
        _absorb_row(
            session,
            row=restored,
            transfer=transfer,
            account_id=target.id,
            amount=-Decimal(real.amount),
            signal="user",
            actor_token_id=None,
        )


def _repoint_transfer(
    session: Session, *, tx: Transaction, target_account: Any, token: ApiToken | None
) -> Transaction:
    """'[C]' on an existing A<->B transfer: keep the perspective side, move
    the other. Linked originals must be unlinked first — re-pointing would
    orphan the far side's import backing."""
    if has_linked_originals(session, tx.id):
        raise LedgerError("unlink this transfer first — it carries linked bank transactions")
    if target_account.id in {p.account_id for p in tx.postings}:
        raise LedgerError("that account is already a side of this transfer")
    raise LedgerError(
        "re-pointing a transfer is not supported yet: convert it back to a "
        "category first, then convert to the new transfer target"
    )


def convert_to_category(
    session: Session,
    *,
    tx: Transaction,
    category_ref: str,
    keep_account_ref: str | None,
    token: ApiToken,
) -> Transaction:
    """A plain category on a transfer-shaped row converts it back to a flat
    transaction. ``keep_account_ref`` names the side that keeps the row."""
    if has_linked_originals(session, tx.id):
        raise LedgerError("unlink this transfer first — it carries linked bank transactions")
    if not is_transfer_shaped(tx):
        # Unreachable through the confirm path (a split always carries its
        # bank rows), kept so no caller can flatten one and drop a bank leg.
        raise LedgerError("a split loan payment cannot be recategorized; unlink it first")
    if keep_account_ref is None:
        raise LedgerError("recategorizing a transfer needs 'account': the side that keeps the row")
    kept_account = ledger_service.resolve_account(session, keep_account_ref)
    legs = {p.account_id: p for p in tx.postings}
    if kept_account.id not in legs:
        raise LedgerError(f"{kept_account.path} is not a side of this transfer")
    category = ledger_service.resolve_account(session, category_ref)
    if not category.is_virtual:
        raise LedgerError(f"{category.path} is not a category")
    ledger_service.refuse_system_account(category)
    kept = legs[kept_account.id]
    ledger_service.check_category_currency(kept.currency, category)
    other = next(p for p in tx.postings if p is not kept)

    if tx.status == core.Status.POSTED:
        _require_commit(token, "recategorizing a posted transfer")
        ledger_service.refuse_corrected(session, tx)
        specs = core.expand_flat(
            account_id=kept.account_id,
            category_id=category.id,
            amount=Decimal(kept.amount),
            currency=kept.currency.strip(),
        )
        return ledger_service.reverse_and_replace_with_specs(
            session, tx=tx, token=token, replacement_specs=specs, action="transfer.convert"
        )

    before = ledger_service._tx_audit_shape(tx, ledger_service._specs_of(tx))
    other.account = category  # relationship, not FK — see convert_to_transfer
    session.flush()
    # The re-pointed leg left a REAL account: that side loses this row.
    balances.mark_dirty(session, tx.date)
    _audit_convert(session, tx=tx, token=token, before=before)
    return tx


def _prior_statuses_for(session: Session, transfer_id: uuid.UUID) -> dict[str, str]:
    """child id -> its status before the merge/absorb, from event payloads."""
    return linked_original_statuses(
        session, bank_lineage.correction_chains(session, [transfer_id])[transfer_id]
    )


def linked_original_statuses(session: Session, owner_ids: Collection[uuid.UUID]) -> dict[str, str]:
    """Statuses of the originals before linking, for the supplied transfer lineage."""
    prior: dict[str, str] = {}
    payloads = session.execute(
        select(Event.payload).where(
            Event.entity_id.in_(owner_ids),
            Event.type.in_(["transfer.confirmed", "transfer.auto_linked", "transfer.absorbed"]),
        )
    ).scalars()
    for payload in payloads:
        if "absorbed_id" in payload:
            if payload.get("absorbed_status"):
                prior[payload["absorbed_id"]] = payload["absorbed_status"]
            continue
        for side in ("outgoing", "incoming"):
            row_id, status = payload.get(f"{side}_id"), payload.get(f"{side}_status")
            if row_id and status:
                prior[row_id] = status
    return prior


def _was_merge_created(session: Session, transfer_id: uuid.UUID) -> bool:
    return (
        session.execute(
            select(Event.id)
            .where(
                Event.entity_id.in_(
                    bank_lineage.correction_chains(session, [transfer_id])[transfer_id]
                ),
                Event.type.in_(["transfer.confirmed", "transfer.auto_linked"]),
            )
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def _release_settlements_of(
    session: Session, tx: Transaction, *, actor_token_id: uuid.UUID | None
) -> None:
    """``tx`` was just voided: a void row settles nothing. A confirmed match
    on it is released (``matching.release_settlement``: rejected, its
    expected re-opened in the same slot); a proposal naming it is rescinded.
    The next matching pass re-decides both."""
    live = matching._live_matches_on_lineage(session, [tx]).get(tx.id, [])
    for match in live:
        # Each under its match row's lock (#824 round 5): a match a person
        # undid or rejected meanwhile is already closed and stays as it is.
        if match.state == "confirmed":
            with contextlib.suppress(matching.MatchDecided):
                matching.release_settlement(
                    session, match=match, actor_token_id=actor_token_id, reason="transfer.unlink"
                )
            continue
        # Its inbox card goes with it (decision 86).
        matching._rescind(session, match, reason="transfer.unlink", actor_token_id=actor_token_id)


def resurrect_original(
    session: Session, child: Transaction, *, status: core.Status, token: ApiToken | None
) -> tuple[Transaction, str | None]:
    """Bring one voided original back as a fresh clone carrying ``status``
    (its status before it was merged): same postings, date, payee, text,
    origin and source fetch, its ``content_hash`` MOVED onto the clone.
    Shared by unlink and un-split (decision 118).
    Returns the clone and the hash it took over."""
    moved_hash = child.content_hash
    child.content_hash = None
    session.flush()  # release the unique index before the clone claims it
    clone = ledger_service._persist_transaction(
        session,
        specs=ledger_service._specs_of(child),
        date=child.date,
        payee_name=child.payee.name if child.payee else None,
        description=child.description,
        requested_status=status,
        origin=core.Origin(child.origin),
        token=token,
        source_fetch_id=child.source_fetch_id,
        entry_terms=child.entry_terms,
        change_note=child.change_note,
        # An occurrence comes back as the one it was (#1604), edited if it
        # was edited (#1664).
        schedule_id=child.schedule_id,
        occurrence_date=child.occurrence_date,
        schedule_pinned_at=child.schedule_pinned_at,
        content_hash=moved_hash,
        stable_id=child.stable_id,
    )
    if status in (core.Status.EXPECTED, core.Status.PENDING) and hand_entries.entered_by_hand(
        child
    ):
        # An open hand entry back from a merge keeps the day it was first
        # entered, which the late rule reads, as an undone match's copy does.
        clone.entered_on = hand_entries.entered_on(child)
    # The clone carries the original's bank line on (#386 review): the
    # original now points at it, as a posted pending points at its
    # successor. So the clone's lineage reaches the original's — it stays a
    # bank line for pairing even without a hash (a replacement never had
    # one) — and the original no longer reads as merged into what it backed.
    child.superseded_by = clone.id
    session.flush()
    return clone, moved_hash


def unlink_transfer(
    session: Session,
    *,
    transfer_id: uuid.UUID,
    token: ApiToken | None,
    released_expecteds: Collection[uuid.UUID] = (),
) -> dict[str, Any]:
    """Undo a merge/absorb: resurrect the voided originals as fresh rows.

    Each original's ``content_hash`` MOVES to its clone (the global unique
    index forbids duplication, and the clone now IS that bank line — import
    idempotency and the pending lifecycle stay exactly right), and the
    original's ``superseded_by`` moves to the clone as well: the clone
    carries its bank line on (``lineage``), and the original is no longer a
    linked original of the transfer, backing nothing. A
    merge-created transfer is voided with lineage to the resurrected
    outgoing side; a conversion-created transfer survives with its side
    back to unbacked. The emitted ``transfer.unlinked`` payload suppresses
    the AUTO relink paths only.

    An expected the transfer settles is NOT an original (decision 65): it is
    never resurrected (that made a phantom posted copy of the instance).
    When the transfer is voided its settlement goes with it — a confirmed
    match is released exactly as ``unmatch`` would, so the instance is due
    again, and a proposal naming it is rescinded; the matcher re-decides.
    A conversion-created transfer survives, and so does what it settles.

    ``token=None`` is a system actor (the admin delete-account remediation
    reuses this to resurrect counterpart bank rows); scope gating applies
    only to token-bearing callers (precedent: reverse_and_replace_with_specs).
    """
    if token is not None:
        _require_commit(token, "unlinking a transfer")
    candidate = matching._load_tx(session, transfer_id)
    if candidate.entry_terms is not None or is_transfer_shaped(candidate):
        lock_transfer_accounts(session, [candidate])
    # The transfer's bank line is locked before it is read (#824 round 5):
    # a match deciding on it, a correction or a merge of it is seen, and the
    # settlement released below is the one that stands.
    matching.lock_bank_line(session, transfer_id)
    tx = ledger_service.lock_transaction(session, transfer_id)
    if not is_transfer(tx):
        raise LedgerError("only transfers can be unlinked")
    if tx.status not in matching.MATCHABLE_STATUSES:
        raise LedgerError(f"transaction is {tx.status}, not a live transfer")
    ledger_service.refuse_corrected(session, tx)
    originals = (
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            Transaction.superseded_by == tx.id,
            Transaction.status == "void",
            linked_original_clause(),
        )
    )
    if released_expecteds:
        # A reviewed historical edit releases its settlements first, to
        # journal their inverses. The old expected still points here after
        # release; only the original bank rows are resurrected by the unlink.
        originals = originals.where(Transaction.id.not_in(released_expecteds))
    children = list(session.scalars(originals))
    if not children:
        raise LedgerError("nothing to unlink: this transfer has no linked originals")

    prior_statuses = _prior_statuses_for(session, tx.id)
    resurrected: list[tuple[Transaction, str | None]] = []
    for child in children:
        resurrected.append(
            resurrect_original(
                session,
                child,
                status=core.Status(prior_statuses.get(str(child.id), tx.status)),
                token=token,
            )
        )

    transfer_voided = False
    if _was_merge_created(session, tx.id):
        outgoing_clone = next(
            (
                clone
                for clone, _ in resurrected
                if (leg := matching._real_leg(clone)) is not None and Decimal(leg.amount) < 0
            ),
            resurrected[0][0],
        )
        tx.status = "void"
        tx.superseded_by = outgoing_clone.id
        session.flush()
        transfer_voided = True
        _release_settlements_of(session, tx, actor_token_id=token.id if token else None)

    # Resurrections re-enter at the children's dates; a merge-created
    # transfer can post-date its children, so take the min over the whole set
    # (the clones' funnel marks already cover their own dates).
    balances.mark_dirty(session, min([tx.date, *(child.date for child in children)]))
    payload: dict[str, Any] = {
        "transfer_id": str(tx.id),
        "transfer_voided": transfer_voided,
        "resurrected": [
            {"id": str(clone.id), "content_hash": moved_hash} for clone, moved_hash in resurrected
        ],
    }
    if len(resurrected) == 2:
        payload["pair_key"] = matching._pair_key(resurrected[0][0].id, resurrected[1][0].id)
    events.emit(
        session,
        type_="transfer.unlinked",
        entity_type="transaction",
        entity_id=tx.id,
        payload=payload,
        dedup_key=payload.get("pair_key"),
    )
    from purser import clearing, memos, tags

    # So does what was marked cleared on a side, before the link or since.
    for clone, _ in resurrected:
        clearing.part_marks(
            session,
            survivor=tx,
            part=clone,
            token_id=token.id if token else None,
            dissolved=transfer_voided,
        )
    # A memo and the tags the link carried over from a side go back with the
    # side (#1487).
    memos.give_back(
        session,
        stable_id=tx.stable_id,
        token_id=token.id if token else None,
        reason={"transfer_id": str(tx.stable_id)},
    )
    tags.give_back(
        session,
        tx=tx,
        token_id=token.id if token else None,
        reason={"transfer_id": str(tx.stable_id)},
    )
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="transfer.unlink",
        entity_type="transaction",
        entity_id=tx.id,
        after=payload,
    )
    return {
        "transfer_id": str(tx.id),
        "transfer_voided": transfer_voided,
        "resurrected_ids": [str(clone.id) for clone, _ in resurrected],
    }
