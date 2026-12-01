"""The removal engine the guarded row purges share (issues #846/#847,
DESIGN §7, decision 171).

``purge-retired-rows`` (an import batch, or hand-entered rows named by id)
and ``withdraw-reconciliation`` (a reconciliation's adjustment) both remove a
set of ledger rows TOGETHER WITH EVERYTHING DERIVED FROM THEM, so the ledger
ends as if those rows had never been written. This module works out what
that is (:func:`plan_removal`), what it would do to every account it touches,
and what it refuses and why; then executes exactly that plan
(:func:`execute_removal`) in the caller's transaction.

**The closure.** From the seed rows, repeatedly:

- every correction of a row in the set joins it (a reversal names the row,
  its replacement names the reversal; further corrections follow), so a
  recategorization, a conversion to a transfer in place (whose replacement
  posts to another real account: that leg goes too) or a split rewrite never
  stands alone;
- a void row of the set names the row that carries it on (``superseded_by``):
  - a transfer MERGED from it (the row is one of the two originals the
    ``transfer.confirmed`` / ``transfer.auto_linked`` event names) joins: it
    exists only because of the merge;
  - a row that carries its bank line on and is no feed row (an unlinked
    original's clone, a posted successor) joins;
  - a transfer it was ABSORBED into (made from other rows; the void row
    backed one of its legs) is REVERTED to the rows it was made from, when
    it has rows of its own to come back (issue #890, decision 176): a merge's
    originals, or the row a conversion replaced, which is live again as it
    was (the conversion's reversal and replacement join the set). That leg
    stood for the void row's bank line; left standing it is a copy of the
    money the better import brings again. A transfer that is itself the
    only record of its other side (entered as a transfer by a person,
    imported whole by another batch, a pending bank row converted in place)
    stays as it was before the absorb, its leg unbacked again, and the plan
    names it (:class:`AbsorbingTransfer`);
  - a split it backs, a feed row that took it over, or a bill a confirmed
    match settled stays: those exist on their own, and the void row going
    changes no balance.

**Outside the set.** A row the closure does not reach, linked to one it
does, has a defined outcome, never a silent loss:

- an outside row merged or absorbed into a transfer of the set, or backing a
  split of the set, is RESTORED: it comes back as a live clone on its own
  account carrying its prior status and content hash
  (``transfers.resurrect_original``, decisions 29/118), so its bank line
  survives and its account's balance does not move; the row a reverted
  conversion replaced is restored IN PLACE (its reversal goes, so it is the
  head of its chain again);
- a bill a confirmed match of the set settled is released (it is expected
  again, ``matching.unmatch``); a proposal is rejected;
- these need ``--unlink``; without it the plan refuses and names them;
- an outside row whose bank line a row of the set carries on (a clone whose
  original is not selected) refuses: removing the set would lose it.

**Always refused:** a row on a closed account, a securities trade's cash or a
row a position event names (decision 103), Purser's own entries that belong
to another feature (a starting balance, a brokerage true-up, an asset value
change, a reconciliation adjustment the caller does not withdraw; any leg on
an ``equity`` account the caller does not allow and no import booked itself),
and a schedule's instance. An import's own opening balance or investment
cash goes with it (issue #923, :func:`_import_entries`).

**The apply** (:func:`lock_and_plan`) shuts every other writer out of the
ledger before its last plan (issue #922), and :func:`execute_removal` refuses
when the delete would remove or unlink anything that plan did not list.

**Corrections** need ``include_corrections``: removing them drops the
choice a person, an agent or a rule made, which the plan lists.

Every row of the set is hard-deleted through the shared guarded delete
(decision 34: a voided row would squat its content hash, so the better data
could never import), whatever its status. The plan's counts are what the
apply must reproduce; the caller compares them with what the operator saw.
"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, exists, func, or_, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, aliased, selectinload

from purser import balances, locks, matching, splits, transfers
from purser import ledger as ledger_service
from purser.admin.account_delete import _POSTED_GUARD_TRIGGERS, delete_preview, guarded_delete
from purser.core import ledger as core
from purser.db import id_in, id_not_in
from purser.models import (
    Account,
    AccountReconciliation,
    AccountStartingBalance,
    AssetValueChange,
    BrokerageTrueUp,
    Event,
    HoldingsSnapshot,
    Match,
    NetWorthDaily,
    Payee,
    PositionEvent,
    Posting,
    Rule,
    Schedule,
    Suggestion,
    Transaction,
    Valuation,
)

# Why a row is in the set.
SEED = "seed"
CORRECTION = "correction"
MERGED_TRANSFER = "merged_transfer"
SUCCESSOR = "successor"
# A transfer outside the selection that absorbed a selected row, reverted to
# the rows it was made from (decision 176), and the reversal of the
# conversion that made it (the converted row is live again without it).
REVERTED_TRANSFER = "reverted_transfer"
CONVERSION_REVERSAL = "conversion_reversal"

COUNTABLE = frozenset({core.Status.PENDING.value, core.Status.POSTED.value})
BASIS_STATUSES = {
    "posted": frozenset({core.Status.POSTED.value}),
    "pending_inclusive": COUNTABLE,
}
PEOPLE = frozenset({core.Origin.HUMAN.value, core.Origin.AGENT.value})
_MERGE_EVENTS = ("transfer.confirmed", "transfer.auto_linked")
_CHUNK = 5000
# The equity accounts an import books on itself (issue #923): an opening
# balance (QIF, the Quicken data file and its investment half, decisions 173
# and 175) and the other side of an investment account's cash and handover
# (decision 170). Such a row of the import goes with it.
IMPORT_EQUITY = frozenset({ledger_service.OPENING_PATH, ledger_service.SECURITIES_PATH})
# How long an apply keeps asking for the ledger while other writers hold it
# before it refuses (issue #922), and the longest pause between two tries.
LOCK_DEADLINE_SECONDS = 30.0
_LOCK_PAUSE_MAX = 1.0
_LOCK_NOT_AVAILABLE = "55P03"
_DEADLOCK_DETECTED = "40P01"


class RemovalRefused(Exception):
    """A structural precondition rejects the removal (-> exit 1)."""


def _chunks(ids: Collection[uuid.UUID]) -> Iterable[list[uuid.UUID]]:
    ordered = sorted(ids)
    for start in range(0, len(ordered), _CHUNK):
        yield ordered[start : start + _CHUNK]


@dataclass
class Row:
    """The stored facts of one transaction the plan reads (no ORM)."""

    id: uuid.UUID
    status: str
    origin: str
    date: date
    created_at: datetime
    superseded_by: uuid.UUID | None
    reverses_id: uuid.UUID | None
    split_account_id: uuid.UUID | None
    schedule_id: uuid.UUID | None
    source_fetch_id: uuid.UUID | None
    payee_id: uuid.UUID | None
    legs: list[tuple[uuid.UUID, Decimal]] = field(default_factory=list)


def load_rows(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Row]:
    rows: dict[uuid.UUID, Row] = {}
    for chunk in _chunks(ids):
        for r in session.execute(
            select(
                Transaction.id,
                Transaction.status,
                Transaction.origin,
                Transaction.date,
                Transaction.created_at,
                Transaction.superseded_by,
                Transaction.reverses_id,
                Transaction.split_account_id,
                Transaction.schedule_id,
                Transaction.source_fetch_id,
                Transaction.payee_id,
            ).where(Transaction.id.in_(chunk))
        ):
            rows[r.id] = Row(
                r.id,
                r.status,
                r.origin,
                r.date,
                r.created_at,
                r.superseded_by,
                r.reverses_id,
                r.split_account_id,
                r.schedule_id,
                r.source_fetch_id,
                r.payee_id,
            )
        for tx_id, account_id, amount in session.execute(
            select(Posting.transaction_id, Posting.account_id, Posting.amount)
            .where(Posting.transaction_id.in_(chunk))
            .order_by(Posting.transaction_id, Posting.id)
        ):
            rows[tx_id].legs.append((account_id, Decimal(amount)))
    return rows


@dataclass(frozen=True)
class AccountFacts:
    id: uuid.UUID
    path: str
    type: str
    is_virtual: bool
    closed: bool
    mapped: bool
    reconciled_through: date | None


def _accounts(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, AccountFacts]:
    out: dict[uuid.UUID, AccountFacts] = {}
    for chunk in _chunks(ids):
        for a in session.execute(select(Account).where(Account.id.in_(chunk))).scalars():
            out[a.id] = AccountFacts(
                a.id,
                a.path,
                a.type,
                a.is_virtual,
                a.closed_at is not None,
                a.connection_id is not None,
                a.reconciled_through,
            )
    return out


def _shape(row: Row, accounts: dict[uuid.UUID, AccountFacts]) -> core.TransferShape | None:
    if row.split_account_id is not None:
        return None
    return core.transfer_shape(
        [core.Leg(acct, amount, accounts[acct].is_virtual) for acct, amount in row.legs]
    )


# --------------------------------------------------------------------------
# The plan
# --------------------------------------------------------------------------


@dataclass
class Restore:
    """An outside row merged, absorbed or backing a row of the set: it comes
    back as a live clone with ``status`` on its own account. ``in_place``:
    the row a reverted conversion replaced; its reversal goes with the set,
    so the row itself is live again (no clone)."""

    row: Row
    holder: uuid.UUID
    status: str
    in_place: bool = False


@dataclass
class AbsorbingTransfer:
    """A transfer outside the selection that absorbed selected rows (each
    backed one of its legs). ``reason`` None: it is reverted to the rows it
    was made from (``made_by`` merge or conversion); otherwise why it stays,
    its leg on ``own`` unbacked again as before the absorb."""

    transfer: Row
    absorbed: list[uuid.UUID]
    own: frozenset[uuid.UUID]  # real accounts the absorbed rows post to
    made_by: str
    reason: str | None
    reversal: Row | None = None
    source: Row | None = None

    def leg(self, account_id: uuid.UUID) -> Decimal:
        return sum((a for acct, a in self.transfer.legs if acct == account_id), Decimal("0"))


@dataclass
class StartingBalanceEffect:
    amount_before: Decimal
    amount_after: Decimal
    date_before: date | None
    date_after: date
    horizon: date


@dataclass
class ReconciliationEffect:
    reconciliation_id: uuid.UUID
    as_of: date
    basis: str
    difference_now: Decimal
    difference_after: Decimal


@dataclass
class AccountEffect:
    """What the removal does to one real account. ``change`` is the change of
    its balance over all dates (ledger sign), the starting balance's reseat
    included; ``feed_era_change`` is the change of every balance on or after
    its starting balance's horizon (equal to ``change`` without one)."""

    account: AccountFacts
    rows: int = 0
    removed: Decimal = Decimal("0")  # sum of the removed live rows' legs
    restored: Decimal = Decimal("0")
    earliest: date | None = None
    starting_balance: StartingBalanceEffect | None = None
    reconciliations: list[ReconciliationEffect] = field(default_factory=list)

    @property
    def change(self) -> Decimal:
        sb = self.starting_balance
        sb_change = sb.amount_after - sb.amount_before if sb is not None else Decimal("0")
        return core.quantize(-self.removed + self.restored + sb_change)


@dataclass
class RemovalPlan:
    seeds: set[uuid.UUID]
    rows: dict[uuid.UUID, Row]
    kinds: dict[uuid.UUID, str]
    roots: dict[uuid.UUID, uuid.UUID]  # row -> the seed it was reached from
    accounts: dict[uuid.UUID, AccountFacts]
    restore: list[Restore] = field(default_factory=list)
    kept_holders: list[tuple[uuid.UUID, uuid.UUID, str]] = field(default_factory=list)
    reverted: list[AbsorbingTransfer] = field(default_factory=list)
    kept_transfers: list[AbsorbingTransfer] = field(default_factory=list)
    matches_reject: list[uuid.UUID] = field(default_factory=list)
    matches_release: list[uuid.UUID] = field(default_factory=list)
    matches_dropped: list[uuid.UUID] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    effects: dict[uuid.UUID, AccountEffect] = field(default_factory=dict)
    suggestions: list[uuid.UUID] = field(default_factory=list)  # open cards derived only
    # The import's own entries on equity the set removes (issue #923).
    import_equity: list[uuid.UUID] = field(default_factory=list)
    # The (row, column) links from rows outside the set to rows of it that
    # the guarded delete will cut once the restores have run: a released
    # bill's void instance names the row that settled it. Anything else the
    # delete would cut was written by someone else meanwhile (issue #922).
    unlinked: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    # The guarded delete's own statements read as counts (issue #924): the
    # dry run binds exactly what the apply will.
    delete_counts: dict[str, int] = field(default_factory=dict)

    def ids(self, kind: str) -> list[uuid.UUID]:
        return sorted(i for i, k in self.kinds.items() if k == kind)

    @property
    def corrections(self) -> list[uuid.UUID]:
        return self.ids(CORRECTION)

    @property
    def corrected_roots(self) -> list[uuid.UUID]:
        return sorted({self.roots[i] for i in self.corrections})

    @property
    def person_corrected(self) -> list[uuid.UUID]:
        """The seeds whose correction chain holds a person's or an agent's
        choice (a rule's or Purser's own is listed in the counts only)."""
        return sorted({self.roots[i] for i in self.corrections if self.rows[i].origin in PEOPLE})

    @property
    def converted_to_transfer(self) -> list[uuid.UUID]:
        """Correction rows that are transfers (a conversion in place)."""
        return sorted(
            i for i in self.corrections if _shape(self.rows[i], self.accounts) is not None
        )

    @property
    def links(self) -> int:
        return (
            len(self.restore)
            + len(self.reverted)
            + len(self.matches_reject)
            + len(self.matches_release)
            + len(self.matches_dropped)
        )

    def counts(self) -> dict[str, int]:
        """The numbers an apply run must reproduce exactly."""
        return {
            "rows_selected": len(self.seeds),
            "transactions_deleted": len(self.rows),
            "correction_rows": len(self.corrections),
            "corrected_rows": len(self.corrected_roots),
            "merged_transfers": len(self.ids(MERGED_TRANSFER)),
            "successors": len(self.ids(SUCCESSOR)),
            "rows_restored": len(self.restore),
            "transfers_reverted": len(self.reverted),
            "matches_rejected": len(self.matches_reject),
            "matches_released": len(self.matches_release),
            "matches_dropped": len(self.matches_dropped),
            "suggestions_deleted": len(self.suggestions),
            "accounts": len(self.effects),
        }

    def refusal(self, *, include_corrections: bool, unlink: bool) -> str | None:
        if self.blocked:
            return "; ".join(self.blocked)
        if self.corrections and not include_corrections:
            people = len(self.person_corrected)
            return (
                f"{len(self.corrected_roots)} selected row(s) were corrected after they were "
                f"written ({len(self.corrections)} correction rows; {people} by a person or an "
                "agent); removing a row alone would leave its correction standing. Re-run with "
                f"--include-corrections to remove each whole correction chain: "
                f"{sample(self.corrected_roots)}"
            )
        if self.links and not unlink:
            return (
                f"{self.links} link(s) reach rows outside the selection ({len(self.restore)} "
                "row(s) to restore on their own account, "
                f"{len(self.reverted)} transfer(s) that absorbed selected rows to revert, "
                f"{len(self.matches_release) + len(self.matches_dropped)} confirmed match(es) "
                f"to release, {len(self.matches_reject)} proposal(s) to reject); re-run with "
                "--unlink to undo them"
            )
        return None


def sample(ids: Sequence[uuid.UUID]) -> str:
    shown = ", ".join(str(i) for i in ids[:5])
    return shown + (f" (+{len(ids) - 5} more)" if len(ids) > 5 else "")


def _merge_originals(session: Session, holders: Collection[uuid.UUID]) -> dict[uuid.UUID, set[str]]:
    out: dict[uuid.UUID, set[str]] = defaultdict(set)
    for chunk in _chunks(holders):
        for entity_id, payload in session.execute(
            select(Event.entity_id, Event.payload).where(
                Event.entity_id.in_(chunk), Event.type.in_(_MERGE_EVENTS)
            )
        ):
            for key in ("outgoing_id", "incoming_id"):
                if payload.get(key):
                    out[entity_id].add(str(payload[key]))
    return out


def _closure(
    session: Session, seeds: set[uuid.UUID]
) -> tuple[
    dict[uuid.UUID, Row],
    dict[uuid.UUID, str],
    dict[uuid.UUID, uuid.UUID],
    list[tuple[uuid.UUID, uuid.UUID, str]],
    dict[uuid.UUID, AccountFacts],
    dict[uuid.UUID, AbsorbingTransfer],
]:
    rows = load_rows(session, seeds)
    kinds = {i: SEED for i in rows}
    roots = {i: i for i in rows}
    kept: list[tuple[uuid.UUID, uuid.UUID, str]] = []
    accounts = _accounts(session, {a for r in rows.values() for a, _ in r.legs})
    # Transfers outside the set that absorbed rows of it: holder -> those rows.
    absorbing: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    judged: dict[uuid.UUID, AbsorbingTransfer] = {}
    frontier = set(rows)
    while frontier:
        found: dict[uuid.UUID, tuple[str, uuid.UUID]] = {}
        # Corrections: the reversal names the row; its replacement names it.
        for chunk in _chunks(frontier):
            for row_id, reverses in session.execute(
                select(Transaction.id, Transaction.reverses_id).where(
                    Transaction.reverses_id.in_(chunk)
                )
            ):
                if row_id not in rows:
                    assert reverses is not None
                    found[row_id] = (CORRECTION, roots[reverses])
        # The rows the void rows of the set name as carrying them on.
        pointing = {
            r.id: r.superseded_by
            for r in (rows[i] for i in frontier)
            if r.status == core.Status.VOID.value
            and r.superseded_by is not None
            and r.superseded_by not in rows
        }
        if pointing:
            holders = load_rows(session, set(pointing.values()))
            accounts.update(
                _accounts(
                    session,
                    {a for h in holders.values() for a, _ in h.legs} - accounts.keys(),
                )
            )
            settled: set[tuple[uuid.UUID, uuid.UUID]] = set()
            for chunk in _chunks(pointing):
                settled.update(
                    (e, p)
                    for e, p in session.execute(
                        select(Match.expected_id, Match.posted_id).where(
                            Match.state == "confirmed", Match.expected_id.in_(chunk)
                        )
                    )
                )
            merged = _merge_originals(session, set(holders))
            candidates: set[uuid.UUID] = set()
            for row_id, holder_id in sorted(pointing.items()):
                holder = holders.get(holder_id)
                if holder is None:  # pragma: no cover - a foreign key holds it
                    continue
                if (row_id, holder_id) in settled:
                    kept.append((row_id, holder_id, "settled"))
                elif holder.split_account_id is not None:
                    kept.append((row_id, holder_id, "split"))
                elif _shape(holder, accounts) is not None:
                    if str(row_id) in merged.get(holder_id, set()):
                        found.setdefault(holder_id, (MERGED_TRANSFER, roots[row_id]))
                    else:
                        absorbing[holder_id].append(row_id)
                        candidates.add(holder_id)
                elif holder.source_fetch_id is not None:
                    kept.append((row_id, holder_id, "feed"))
                else:
                    found.setdefault(holder_id, (SUCCESSOR, roots[row_id]))
            candidates -= found.keys()
            if candidates:
                verdicts = _judge_absorbing(
                    session,
                    {h: holders[h] for h in candidates},
                    absorbing,
                    rows,
                    accounts,
                    merged,
                )
                for holder_id, verdict in sorted(verdicts.items()):
                    judged[holder_id] = verdict
                    if verdict.reason is not None:
                        continue
                    root = roots[verdict.absorbed[0]]
                    found.setdefault(holder_id, (REVERTED_TRANSFER, root))
                    if verdict.reversal is not None:
                        found.setdefault(verdict.reversal.id, (CONVERSION_REVERSAL, root))
        if not found:
            break
        loaded = load_rows(session, set(found))
        accounts.update(
            _accounts(session, {a for r in loaded.values() for a, _ in r.legs} - accounts.keys())
        )
        for row_id, row in loaded.items():
            rows[row_id] = row
            kinds[row_id], roots[row_id] = found[row_id]
        frontier = set(loaded)
    for holder_id, verdict in judged.items():
        if holder_id not in rows:
            kept.extend((row_id, holder_id, "absorbed") for row_id in verdict.absorbed)
    return rows, kinds, roots, kept, accounts, judged


def _made_by(holder: Row, merged: bool, source: Row | None) -> str:
    """How a transfer that absorbed a row came to exist."""
    if merged:
        return "merge"
    if source is not None:
        return "conversion"
    if holder.origin in PEOPLE:
        return "typed"
    if holder.origin == core.Origin.IMPORT.value:
        return "converted_bank_row" if holder.source_fetch_id is not None else "imported"
    return "other"


def _judge_absorbing(
    session: Session,
    holders: dict[uuid.UUID, Row],
    absorbing: dict[uuid.UUID, list[uuid.UUID]],
    rows: dict[uuid.UUID, Row],
    accounts: dict[uuid.UUID, AccountFacts],
    merged: dict[uuid.UUID, set[str]],
) -> dict[uuid.UUID, AbsorbingTransfer]:
    """Decide, for each transfer outside the set that absorbed rows of it,
    whether it is reverted to the rows it was made from (decision 176).

    It is, when it was made from rows that can come back — a merge's
    originals (restored as clones), or the row a conversion replaced
    (restored in place: the conversion's reversal and replacement go) — and
    those rows, with any other row it absorbed, carry each of its legs
    outside the accounts of the absorbed rows exactly, so no other account's
    balance moves. Otherwise it stays as it was before the absorb, and the
    reason says what to do about it."""
    ids = set(holders)
    corrected = _existing(session, Transaction.reverses_id, ids)
    reversals = load_rows(
        session, {h.reverses_id for h in holders.values() if h.reverses_id is not None}
    )
    sources = load_rows(
        session, {r.reverses_id for r in reversals.values() if r.reverses_id is not None}
    )
    child_of: dict[uuid.UUID, uuid.UUID] = {}
    for chunk in _chunks(ids):
        for child_id, holder_id in session.execute(
            select(Transaction.id, Transaction.superseded_by).where(
                Transaction.superseded_by.in_(chunk),
                Transaction.status == core.Status.VOID.value,
                transfers.linked_original_clause(),
            )
        ):
            if child_id not in rows and holder_id is not None:
                child_of[child_id] = holder_id
    children: dict[uuid.UUID, list[Row]] = defaultdict(list)
    for child in load_rows(session, set(child_of)).values():
        children[child_of[child.id]].append(child)
    accounts.update(
        _accounts(
            session,
            {
                a
                for r in [
                    *reversals.values(),
                    *sources.values(),
                    *(c for rows_ in children.values() for c in rows_),
                ]
                for a, _ in r.legs
            }
            - accounts.keys(),
        )
    )
    trade = ledger_service.trade_cash_lineage_set(session)
    out: dict[uuid.UUID, AbsorbingTransfer] = {}
    for holder_id, holder in holders.items():
        own = frozenset(
            a
            for row_id in absorbing[holder_id]
            for a, _ in rows[row_id].legs
            if not accounts[a].is_virtual
        )
        reversal = reversals.get(holder.reverses_id) if holder.reverses_id else None
        source = (
            sources.get(reversal.reverses_id)
            if reversal is not None and reversal.reverses_id is not None
            else None
        )
        if source is not None and source.id in rows:
            source = None  # pragma: no cover - the conversion would be in the set already
        made_by = _made_by(holder, bool(merged.get(holder_id)), source)
        prior = transfers._prior_statuses_for(session, holder_id)
        coming_back = [(c, prior.get(str(c.id), holder.status)) for c in children[holder_id]]
        if source is not None:
            coming_back.append((source, source.status))
        verdict = AbsorbingTransfer(
            transfer=holder,
            absorbed=sorted(absorbing[holder_id]),
            own=own,
            made_by=made_by,
            reason=None,
            reversal=reversal if source is not None else None,
            source=source,
        )
        verdict.reason = _stays(
            verdict, coming_back, accounts, corrected=holder_id in corrected, trade=trade
        )
        out[holder_id] = verdict
    return out


def _stays(
    verdict: AbsorbingTransfer,
    coming_back: list[tuple[Row, str]],
    accounts: dict[uuid.UUID, AccountFacts],
    *,
    corrected: bool,
    trade: set[uuid.UUID],
) -> str | None:
    """Why the transfer stays (None: it is reverted)."""
    holder = verdict.transfer
    if holder.status not in COUNTABLE:
        return "it is void, so its legs count nowhere"
    if corrected:
        return "it was corrected since; its correction carries the transfer on"
    if verdict.made_by == "typed":
        return (
            "a person or an agent entered it as a transfer, so it is its other side's only "
            f"record; remove it with --row {holder.id} if the new import brings this money"
        )
    if verdict.made_by == "imported":
        return (
            f"an import brought it whole (batch {holder.created_at.isoformat()}); name that "
            "batch too to remove it"
        )
    if verdict.made_by == "converted_bank_row":
        return (
            "it is its other side's own bank row, converted to a transfer while pending; "
            f"unlink it (POST /transactions/{holder.id}/unlink-transfer), give it a category, "
            "then run this again"
        )
    if verdict.made_by == "other":
        return "Purser made it with no row of its own to come back; unlink it first"
    if holder.schedule_id is not None:
        return "it is a schedule's instance; skip or reset it in the schedule"
    if holder.id in trade:
        return "it is a securities trade's cash; reverse the trade first"
    touched = {a for a, _ in holder.legs} | {a for r, _ in coming_back for a, _ in r.legs}
    closed = sorted(accounts[a].path for a in touched if accounts[a].closed)
    if closed:
        return f"it touches closed account(s) {', '.join(closed)}; reopen them first"
    if any(accounts[a].type == "equity" for a in touched):
        return "it posts to one of Purser's own accounts"
    for account_id in sorted(touched, key=lambda a: accounts[a].path):
        if account_id in verdict.own or accounts[account_id].is_virtual:
            continue
        back = sum(
            (
                amount
                for r, status in coming_back
                if status in COUNTABLE
                for a, amount in r.legs
                if a == account_id
            ),
            Decimal("0"),
        )
        if core.quantize(back) != core.quantize(verdict.leg(account_id)):
            return (
                f"the rows it was made from do not carry its side on {accounts[account_id].path} "
                f"(they hold {money(back)}, the transfer {money(verdict.leg(account_id))}); "
                f"unlink it first (POST /transactions/{holder.id}/unlink-transfer)"
            )
    return None


def _prior_status(session: Session, holder: Row, child_id: uuid.UUID) -> str:
    if holder.split_account_id is not None:
        prior = splits._prior_statuses(session, holder.id)
        return prior.get(str(child_id), core.Status.POSTED.value)
    prior = transfers._prior_statuses_for(session, holder.id)
    return prior.get(str(child_id), holder.status)


def plan_removal(
    session: Session,
    seeds: Collection[uuid.UUID],
    *,
    allowed_reconciliations: Collection[uuid.UUID] = (),
    allowed_equity: Collection[uuid.UUID] = (),
) -> RemovalPlan:
    """Work out the removal of ``seeds`` with everything derived from them.
    Read only. ``allowed_reconciliations`` are reconciliations the caller
    withdraws (their adjustments may be in the set); ``allowed_equity`` are
    ``equity`` accounts whose legs may be removed (an asset's value change
    posts against ``equity.revaluation``)."""
    rows, kinds, roots, kept, accounts, judged = _closure(session, set(seeds))
    plan = RemovalPlan(
        seeds=set(seeds) & set(rows),
        rows=rows,
        kinds=kinds,
        roots=roots,
        accounts=accounts,
        kept_holders=kept,
        reverted=sorted(
            (v for h, v in judged.items() if h in rows and v.reason is None),
            key=lambda v: (v.transfer.date, v.transfer.id),
        ),
        kept_transfers=sorted(
            (v for h, v in judged.items() if h not in rows),
            key=lambda v: (v.transfer.date, v.transfer.id),
        ),
    )
    # The row each reverted conversion replaced is live again as it was.
    for verdict in plan.reverted:
        if verdict.source is not None and verdict.source.id not in rows:
            plan.restore.append(
                Restore(verdict.source, verdict.transfer.id, verdict.source.status, in_place=True)
            )
    ids = set(rows)
    if not ids:
        return plan

    # Links from outside: matches, and void rows the set carries on.
    released: set[uuid.UUID] = set()
    for chunk in _chunks(ids):
        for match in session.execute(
            select(Match.id, Match.state, Match.expected_id, Match.posted_id).where(
                Match.state.in_(["proposed", "confirmed"]),
                or_(Match.expected_id.in_(chunk), Match.posted_id.in_(chunk)),
            )
        ):
            if match.expected_id in ids and match.posted_id in ids:
                continue  # both sides go: the guarded delete drops the row
            if match.id in plan.matches_reject + plan.matches_release + plan.matches_dropped:
                continue
            if match.state == "proposed":
                plan.matches_reject.append(match.id)
            elif match.posted_id in ids:
                plan.matches_release.append(match.id)  # the bill is expected again
                released.add(match.expected_id)
            else:
                plan.matches_dropped.append(match.id)  # the outside row settles nothing now
    outside: dict[uuid.UUID, uuid.UUID] = {}
    for chunk in _chunks(ids):
        for row_id, holder in session.execute(
            select(Transaction.id, Transaction.superseded_by).where(
                Transaction.superseded_by.in_(chunk), Transaction.status == "void"
            )
        ):
            if row_id not in ids and row_id not in released and holder is not None:
                outside[row_id] = holder
    outside_rows = load_rows(session, set(outside))
    accounts.update(
        _accounts(session, {a for r in outside_rows.values() for a, _ in r.legs} - accounts.keys())
    )
    lost: list[uuid.UUID] = []
    for row_id, holder_id in sorted(outside.items()):
        carrier = rows[holder_id]
        if carrier.split_account_id is not None or _shape(carrier, accounts) is not None:
            plan.restore.append(
                Restore(outside_rows[row_id], holder_id, _prior_status(session, carrier, row_id))
            )
        else:
            lost.append(row_id)
    if lost:
        plan.blocked.append(
            f"{len(lost)} row(s) outside the selection live on only in a selected row (their "
            "bank line moved to it); select them too or leave this row: " + sample(lost)
        )

    _guard(session, plan, allowed_reconciliations, allowed_equity)
    _effects(session, plan, allowed_reconciliations)
    plan.suggestions = _derived_suggestions(session, ids)
    rewired = {(r.row.id, "superseded_by") for r in plan.restore if not r.in_place}
    plan.unlinked = [p for p in outside_links(session, ids) if p not in rewired]
    plan.delete_counts = delete_preview(session, sorted(ids))
    return plan


def outside_links(session: Session, ids: Collection[uuid.UUID]) -> list[tuple[uuid.UUID, str]]:
    """Every (row, column) where a row outside ``ids`` names a row of it as
    ``superseded_by`` or ``reverses_id``: the links the guarded delete cuts."""
    found: list[tuple[uuid.UUID, str]] = []
    for column in (Transaction.superseded_by, Transaction.reverses_id):
        for chunk in _chunks(ids):
            found.extend(
                (row_id, column.key)
                for row_id in session.execute(
                    select(Transaction.id).where(column.in_(chunk), id_not_in(Transaction.id, ids))
                ).scalars()
            )
    return sorted(found)


def _import_entries(plan: RemovalPlan) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """The rows of the set that are an import's own entries on equity (issue
    #923), and those with every row of their correction chains before them.

    An opening balance an import read (on ``equity.opening_balances``) and
    the other side of an investment account's cash or handover (on
    ``equity.securities``) are written by the import itself: origin
    ``import``, no source fetch. Such a row of the selection belongs to the
    import and goes with it, and so does every correction of it that stays
    on those accounts: its reversal, ``move-opening-balances``' replacement,
    a person's amended amount (a correction, so only with
    ``--include-corrections``, and listed as a person's choice). Any other
    leg on an ``equity`` account was booked by another feature (a starting
    balance, a trade a person recorded, a true-up, an asset's value, a row a
    person marked as a securities trade) and stays protected."""

    def equity(row: Row) -> set[str]:
        return {plan.accounts[a].path for a, _ in row.legs if plan.accounts[a].type == "equity"}

    def entry(i: uuid.UUID, r: Row) -> bool:
        paths = equity(r)
        return bool(paths) and paths <= IMPORT_EQUITY and plan.kinds[i] in (SEED, CORRECTION)

    # Written by the import itself (or as ``import`` by Purser's own move).
    base = {
        i
        for i, r in plan.rows.items()
        if entry(i, r) and r.origin == core.Origin.IMPORT.value and r.source_fetch_id is None
    }

    def after_base(row: Row) -> bool:
        while row.reverses_id in plan.rows:
            row = plan.rows[row.reverses_id]
            if row.id in base:
                return True
        return False

    own = base | {
        i
        for i, r in plan.rows.items()
        if entry(i, r) and plan.kinds[i] == CORRECTION and after_base(r)
    }
    chains = set(own)
    for row_id in own:
        row = plan.rows[row_id]
        while row.reverses_id in plan.rows and row.reverses_id not in chains:
            chains.add(row.reverses_id)
            row = plan.rows[row.reverses_id]
    return own, chains


def _guard(
    session: Session,
    plan: RemovalPlan,
    allowed_reconciliations: Collection[uuid.UUID],
    allowed_equity: Collection[uuid.UUID],
) -> None:
    ids = set(plan.rows)
    touched = {a for r in plan.rows.values() for a, _ in r.legs} | {
        a for r in plan.restore for a, _ in r.row.legs
    }
    closed = sorted(plan.accounts[a].path for a in touched if plan.accounts[a].closed)
    if closed:
        plan.blocked.append(
            f"the removal touches closed account(s) {', '.join(closed)}; reopen them first "
            "(a closed account's balance is final)"
        )
    own, chains = _import_entries(plan)
    plan.import_equity = sorted(own)
    on_equity = {
        i: {
            plan.accounts[a].path
            for a, _ in r.legs
            if plan.accounts[a].type == "equity" and a not in set(allowed_equity)
        }
        for i, r in plan.rows.items()
        if i not in own
    }
    on_equity = {i: paths for i, paths in on_equity.items() if paths}
    if on_equity:
        paths = sorted({p for found in on_equity.values() for p in found})
        plan.blocked.append(
            f"{len(on_equity)} selected row(s) post to Purser's own account(s) "
            f"{', '.join(paths)} that no import booked itself (a starting balance, a "
            "securities trade's cash or a row marked as one, a true-up, an asset's value); "
            "undo those through the feature that wrote them: " + sample(sorted(on_equity))
        )
    trade = sorted((ids & ledger_service.trade_cash_lineage_set(session)) - chains)
    named = _existing(session, PositionEvent.transaction_id, ids)
    if trade or named:
        plan.blocked.append(
            f"{len(set(trade) | named)} selected row(s) are a securities trade's cash; reverse "
            "the trade first (POST /position-events/<id>/reverse), which frees the row: "
            + sample(sorted(set(trade) | named))
        )
    adjustments = {
        tx_id: rec_id
        for chunk in _chunks(ids)
        for rec_id, tx_id in session.execute(
            select(AccountReconciliation.id, AccountReconciliation.adjustment_tx_id).where(
                AccountReconciliation.adjustment_tx_id.in_(chunk)
            )
        )
        if tx_id is not None
    }
    foreign = sorted(t for t, r in adjustments.items() if r not in set(allowed_reconciliations))
    if foreign:
        plan.blocked.append(
            f"{len(foreign)} selected row(s) are a reconciliation's adjustment; withdraw the "
            "reconciliation instead (purser admin withdraw-reconciliation): " + sample(foreign)
        )
    system = (
        _existing(session, AccountStartingBalance.transaction_id, ids)
        | _existing(session, BrokerageTrueUp.transaction_id, ids)
        | _existing(session, AssetValueChange.transaction_id, ids)
    )
    if system:
        plan.blocked.append(
            f"{len(system)} selected row(s) are Purser's own entries (a starting balance, a "
            "true-up, an asset value change); undo them through the feature that wrote them: "
            + sample(sorted(system))
        )
    instances = sorted(i for i, r in plan.rows.items() if r.schedule_id is not None)
    if instances:
        plan.blocked.append(
            f"{len(instances)} selected row(s) are a schedule's instances; skip or reset them "
            "in the schedule instead: " + sample(instances)
        )


def _existing(session: Session, column: Any, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    found: set[uuid.UUID] = set()
    for chunk in _chunks(ids):
        found.update(
            v for v in session.execute(select(column).where(column.in_(chunk))).scalars() if v
        )
    return found


# --------------------------------------------------------------------------
# Effects on each account: balance, starting balance, reconciliations
# --------------------------------------------------------------------------


def _heads(plan: RemovalPlan) -> list[Row]:
    """The set's chain heads: rows nothing reverses. Every reversal of a row
    of the set is in the set, so the set alone decides."""
    reversed_ids = {r.reverses_id for r in plan.rows.values() if r.reverses_id is not None}
    return [r for r in plan.rows.values() if r.id not in reversed_ids]


def _effects(session: Session, plan: RemovalPlan, withdrawn: Collection[uuid.UUID]) -> None:
    heads = _heads(plan)
    effects: dict[uuid.UUID, AccountEffect] = {}

    def effect(account_id: uuid.UUID) -> AccountEffect:
        if account_id not in effects:
            effects[account_id] = AccountEffect(account=plan.accounts[account_id])
        return effects[account_id]

    for row in plan.rows.values():
        for account_id, _amount in row.legs:
            if plan.accounts[account_id].is_virtual:
                continue
            e = effect(account_id)
            e.rows += 1
            e.earliest = row.date if e.earliest is None else min(e.earliest, row.date)
    for row in heads:
        if row.status not in COUNTABLE:
            continue
        for account_id, amount in row.legs:
            if not plan.accounts[account_id].is_virtual:
                effect(account_id).removed += amount
    for restore in plan.restore:
        for account_id, amount in restore.row.legs:
            if plan.accounts[account_id].is_virtual:
                continue
            e = effect(account_id)
            if restore.status in COUNTABLE:
                e.restored += amount
            e.earliest = (
                restore.row.date if e.earliest is None else min(e.earliest, restore.row.date)
            )
    plan.effects = dict(sorted(effects.items(), key=lambda kv: kv[1].account.path))
    if not effects:
        return

    # Starting balances give way (decision 123): the reseat after the
    # removal recomputes `older` without the removed rows.
    excluded = set(plan.rows)
    for sb in session.execute(
        select(AccountStartingBalance).where(AccountStartingBalance.account_id.in_(list(effects)))
    ).scalars():
        e = effects[sb.account_id]
        before = sum(
            (
                amount
                for row in heads
                if row.status in COUNTABLE and row.date < sb.horizon
                for account_id, amount in row.legs
                if account_id == sb.account_id
            ),
            Decimal("0"),
        )
        restored = sum(
            (
                amount
                for r in plan.restore
                if r.status in COUNTABLE and r.row.date < sb.horizon
                for account_id, amount in r.row.legs
                if account_id == sb.account_id
            ),
            Decimal("0"),
        )
        earliest = _earliest_remaining(session, sb.account_id, excluded)
        restored_dates = [
            r.row.date
            for r in plan.restore
            if r.status in COUNTABLE and any(a == sb.account_id for a, _ in r.row.legs)
        ]
        candidates = [d for d in [earliest, *restored_dates] if d is not None]
        first = min([sb.horizon, *candidates])
        entry = session.get(Transaction, sb.transaction_id) if sb.transaction_id else None
        amount_before = core.quantize(Decimal(sb.amount))
        e.starting_balance = StartingBalanceEffect(
            amount_before=amount_before,
            amount_after=core.quantize(amount_before + before - restored),
            date_before=entry.date if entry is not None else None,
            date_after=first - timedelta(days=1),
            horizon=sb.horizon,
        )

    # Reconciliations whose checked balance this moves.
    withdrawn_ids = set(withdrawn)
    recs = session.execute(
        select(AccountReconciliation)
        .where(AccountReconciliation.account_id.in_(list(effects)))
        .order_by(AccountReconciliation.account_id, AccountReconciliation.as_of)
    ).scalars()
    from purser import reconciliation

    candidates_ = [r for r in recs if r.id not in withdrawn_ids]
    checks = reconciliation.check(session, candidates_)
    for rec in candidates_:
        e = effects[rec.account_id]
        statuses = BASIS_STATUSES[rec.basis]
        delta = Decimal("0")
        for row in heads:
            if row.status in statuses and row.date <= rec.as_of:
                delta -= sum((a for acct, a in row.legs if acct == rec.account_id), Decimal("0"))
        for r in plan.restore:
            if r.status in statuses and r.row.date <= rec.as_of:
                delta += sum((a for acct, a in r.row.legs if acct == rec.account_id), Decimal("0"))
        sb_effect = e.starting_balance
        if sb_effect is not None:
            if sb_effect.date_after <= rec.as_of:
                delta += sb_effect.amount_after
            if sb_effect.date_before is not None and sb_effect.date_before <= rec.as_of:
                delta -= sb_effect.amount_before
        delta = core.quantize(delta)
        if delta == 0:
            continue  # this claim reads exactly as before
        now = checks[rec.id].difference
        e.reconciliations.append(
            ReconciliationEffect(
                reconciliation_id=rec.id,
                as_of=rec.as_of,
                basis=rec.basis,
                difference_now=now,
                difference_after=core.quantize(now + delta),
            )
        )


def _earliest_remaining(
    session: Session, account_id: uuid.UUID, excluded: set[uuid.UUID]
) -> date | None:
    """The earliest live row (a chain head, pending or posted) the account
    keeps after the removal, its starting balance's own rows aside — the
    date the reseat dates the entry the day before."""
    from purser import starting_balance

    reversal = aliased(Transaction)
    query = (
        select(Transaction.id, Transaction.date)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account_id,
            Transaction.status.in_(list(COUNTABLE)),
            ~exists().where(reversal.reverses_id == Transaction.id),
            Transaction.id.not_in(starting_balance._own_rows()),
        )
        .order_by(Transaction.date, Transaction.id)
    )
    for row_id, on in session.execute(query):
        if row_id not in excluded:
            return on
    return None


# --------------------------------------------------------------------------
# Execute
# --------------------------------------------------------------------------


def touched_accounts(plan: RemovalPlan) -> set[uuid.UUID]:
    return {a for r in plan.rows.values() for a, _ in r.legs if not plan.accounts[a].is_virtual} | {
        a for r in plan.restore for a, _ in r.row.legs if not plan.accounts[a].is_virtual
    }


def lock_and_plan(session: Session, make_plan: Callable[[], RemovalPlan]) -> RemovalPlan:
    """Plan, lock every real account the plan touches (in id order, before
    the balance watermark: decision 88), shut every other writer out of the
    ledger (:func:`exclude_writers`), and plan again: the plan returned is
    exactly what the apply will find when it executes. A plan that now
    reaches an account it did not lock is refused: something changed
    meanwhile."""
    first = make_plan()
    locks.lock_accounts(session, touched_accounts(first))
    exclude_writers(session)
    plan = make_plan()
    if not touched_accounts(plan) <= touched_accounts(first):
        raise RemovalRefused("the selection changed while it was being locked; run it again")
    return plan


def exclude_writers(session: Session, *, deadline: float | None = None) -> None:
    """Hold the ledger against every other writer until the caller commits
    (issue #922): ``transactions`` in EXCLUSIVE mode (plain reads go on;
    no other transaction may lock, insert, change or delete a row), the
    tables the guarded delete disables triggers on in SHARE ROW EXCLUSIVE
    mode (the lock its ALTER TABLE takes anyway), and the balance watermark.

    A correction locks only the row it corrects, so the account locks alone
    let one land between the plan and the delete, which then cut its
    reversal loose and committed. Under these locks nothing the plan read in
    the ledger can change before the commit.

    The locks are taken in the house order (accounts, then rows, then the
    watermark) and never waited for: each try asks NOWAIT, and when another
    transaction holds one the try is undone (a savepoint) and repeated after
    a pause, until ``deadline`` seconds (:data:`LOCK_DEADLINE_SECONDS`) have
    passed and the apply refuses. The account locks before them are waited
    for, as by every account writer (id order); these never are, so no
    writer holding a ledger row can be waiting on the apply while it waits on
    that writer, and no request of the apply queues in front of others."""
    tables = sorted({table for table, _trigger in _POSTED_GUARD_TRIGGERS} - {"transactions"})
    limit = time.monotonic() + (LOCK_DEADLINE_SECONDS if deadline is None else deadline)
    pause = 0.05
    while True:
        try:
            with session.begin_nested():
                session.execute(text("LOCK TABLE transactions IN EXCLUSIVE MODE NOWAIT"))
                session.execute(
                    text(f"LOCK TABLE {', '.join(tables)} IN SHARE ROW EXCLUSIVE MODE NOWAIT")
                )
                session.execute(text("SELECT 1 FROM balance_watermark FOR UPDATE NOWAIT"))
            return
        except DBAPIError as exc:
            if _sqlstate(exc) != _LOCK_NOT_AVAILABLE:
                raise
        if time.monotonic() >= limit:
            raise RemovalRefused(
                "other writers kept the ledger busy (a sync, an import or an edit); nothing "
                "changed. Run it again when Purser is quiet, or stop `purser serve` and "
                "`purser worker` for the apply"
            )
        _pause(pause)
        pause = min(pause * 2, _LOCK_PAUSE_MAX)


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


def lock_conflict(exc: DBAPIError) -> str | None:
    """The words for a database error that only means another writer was in
    the way (a deadlock Postgres broke by rolling the apply back, or a lock
    it could not get), or None for any other error."""
    if _sqlstate(exc) in (_DEADLOCK_DETECTED, _LOCK_NOT_AVAILABLE):
        return (
            "another writer held a row the apply needed, so Postgres rolled the apply back; "
            "nothing changed. Run it again"
        )
    return None


def execute_removal(
    session: Session,
    plan: RemovalPlan,
    *,
    before_delete: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Execute ``plan`` (already refused or accepted by the caller) inside the
    caller's transaction: release and reject outside matches, restore outside
    rows, mark the balance watermark from the earliest affected date, delete
    every row of the set through the shared guarded delete, drop the payees
    only those rows named, and reseat the starting balances it touched.
    Returns the executed counts and facts; the caller audits, emits and
    compares them with the plan."""
    from purser import starting_balance

    for match_id in plan.matches_reject:
        matching.reject_match(session, match_id=match_id, token=None)
    for match_id in plan.matches_release:
        matching.unmatch(session, match_id=match_id, token=None)

    restored: list[dict[str, str]] = []
    for item in plan.restore:
        if item.in_place:
            # Its conversion's reversal is deleted with the set below, so the
            # row is the live head of its chain again, exactly as it was.
            balances.mark_dirty(session, item.row.date)
            restored.append(
                {"id": str(item.row.id), "original_id": str(item.row.id), "status": item.status}
            )
            continue
        child = session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(Transaction.id == item.row.id)
        ).scalar_one()
        clone, _hash = transfers.resurrect_original(
            session, child, status=core.Status(item.status), token=None
        )
        balances.mark_dirty(session, child.date)
        restored.append({"id": str(clone.id), "original_id": str(child.id), "status": item.status})

    ids = sorted(plan.rows)
    if before_delete is not None:
        before_delete()
    # What the delete is about to cut must be what the plan expects (#922):
    # a link from a row the plan never listed means a writer reached the set
    # after it was planned, and the delete would leave that row standing
    # without what it names.
    links = outside_links(session, ids)
    if links != plan.unlinked:
        unexpected = sorted({row_id for row_id, _column in set(links) - set(plan.unlinked)})
        raise RemovalRefused(
            f"{len(unexpected)} row(s) the plan did not list name rows it removes (a "
            "correction, a merge or a match written after the plan); nothing was committed, "
            "run it again: " + sample(unexpected)
        )
    suggestions_deleted = _rowcount(
        session.execute(delete(Suggestion).where(id_in(Suggestion.id, plan.suggestions)))
        if plan.suggestions
        else None
    )
    deleted = guarded_delete(session, ids)
    if deleted["transactions_deleted"] != len(ids) or deleted["lineage_nulled"] != len(
        plan.unlinked
    ):
        raise RemovalRefused(
            f"the delete removed {deleted['transactions_deleted']} rows and cut "
            f"{deleted['lineage_nulled']} link(s) from rows outside the plan, not the planned "
            f"{len(ids)} and {len(plan.unlinked)}; nothing was committed, run it again"
        )
    payees_deleted = _drop_orphan_payees(
        session, {r.payee_id for r in plan.rows.values() if r.payee_id is not None}
    )

    reseated: list[dict[str, Any]] = []
    for account_id, e in plan.effects.items():
        if e.starting_balance is None:
            continue
        outcome = starting_balance.reseat(session, account_id, skip_locked=False)
        if outcome is not None:
            reseated.append(outcome.as_dict())
    session.flush()
    networth_days_dropped = _mark_from(session, plan) if ids else 0
    return {
        **deleted,
        "suggestions_deleted": suggestions_deleted,
        "networth_days_dropped": networth_days_dropped,
        "rows_restored": len(restored),
        "restored": restored,
        "payees_deleted": payees_deleted,
        "starting_balances": reseated,
    }


def _rowcount(result: Any) -> int:
    return int(result.rowcount or 0) if result is not None else 0


def _mark_from(session: Session, plan: RemovalPlan) -> int:
    """Mark the balance watermark for the removal and drop the stored net
    worth days only the removed rows explained. Every balance from the
    earliest removed date on is recomputed at commit, except days before the
    earliest date anything remains (a transaction, a valuation, a holdings
    snapshot): nothing is left there to recompute, and the stored net-worth
    days there existed only because of the removed rows, so they are deleted
    rather than re-materialized as zeros (the ledger reads as if the rows had
    never been written). Returns the number of net-worth days dropped."""
    removed_from = min(r.date for r in plan.rows.values())
    remaining = [
        d
        for d in (
            session.execute(select(func.min(Transaction.date))).scalar(),
            session.execute(select(func.min(Valuation.as_of))).scalar(),
            session.execute(select(func.min(HoldingsSnapshot.as_of))).scalar(),
        )
        if d is not None
    ]
    first = min(remaining) if remaining else None
    if first is None or first > removed_from:
        stale = delete(NetWorthDaily).where(NetWorthDaily.as_of >= removed_from)
        if first is not None:
            stale = stale.where(NetWorthDaily.as_of < first)
        dropped = _rowcount(session.execute(stale))
        if first is not None:
            balances.mark_dirty(session, first)
        # A net-worth mark still pending from the removed rows' own import
        # (the consumer had not run yet) would re-materialize those days as
        # zeros: nothing is left before ``first``, so it starts there.
        session.execute(
            text(
                "UPDATE balance_watermark SET networth_dirty_from = :first "
                "WHERE networth_dirty_from >= :removed AND (CAST(:first AS date) IS NULL "
                "OR networth_dirty_from < :first)"
            ),
            {"first": first, "removed": removed_from},
        )
        if first is None:
            session.execute(
                text(
                    "UPDATE balance_watermark SET networth_dirty_from = NULL "
                    "WHERE networth_dirty_from >= :removed"
                ),
                {"removed": removed_from},
            )
        return dropped
    balances.mark_dirty(session, removed_from)
    return 0


def _derived_suggestions(session: Session, removed: set[uuid.UUID]) -> list[uuid.UUID]:
    """Open inbox cards that name removed rows and no surviving one: Purser's
    proposals drawn only from the removed rows (a rule proposed from a
    confirmed pair of them, a pair or a split to confirm). A decided card is
    a person's decision (an accepted rule exists, a rejection suppresses) and
    stays."""
    found: list[uuid.UUID] = []
    if not removed:
        return found
    removed_s = {str(i) for i in removed}
    cards = list(session.execute(select(Suggestion).where(Suggestion.status == "open")).scalars())
    named: dict[uuid.UUID, set[str]] = {}
    for card in cards:
        ids = set(_uuid_strings(card.draft)) | set(_uuid_strings(card.evidence))
        if ids & removed_s:
            named[card.id] = ids
    if not named:
        return found
    candidates = {uuid.UUID(i) for ids in named.values() for i in ids - removed_s}
    surviving = {str(i) for i in _existing(session, Transaction.id, candidates)}
    return sorted(card_id for card_id, ids in named.items() if not ids & surviving)


def _uuid_strings(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _uuid_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _uuid_strings(item)
    elif isinstance(value, str) and len(value) == 36:
        try:
            yield str(uuid.UUID(value))
        except ValueError:
            return


def _drop_orphan_payees(session: Session, candidates: set[uuid.UUID]) -> int:
    """Delete the payees among ``candidates`` nothing names any more: a payee
    only the removed rows used was written with them. An alias (a rename
    rule's choice) and a payee a schedule, a rule, a suggestion or another
    payee names stay."""
    if not candidates:
        return 0
    other = aliased(Payee)
    total = 0
    for chunk in _chunks(candidates):
        result = session.execute(
            delete(Payee).where(
                Payee.id.in_(chunk),
                Payee.merged_into_id.is_(None),
                ~exists().where(Transaction.payee_id == Payee.id),
                ~exists().where(Schedule.payee_id == Payee.id),
                ~exists().where(Suggestion.subject_payee_id == Payee.id),
                ~exists().where(Rule.payee_scope_id == Payee.id),
                ~exists().where(other.merged_into_id == Payee.id),
            )
        )
        total += int(result.rowcount or 0)  # type: ignore[attr-defined]
    return total


def account_rows(plan: RemovalPlan) -> dict[uuid.UUID, list[str]]:
    """The deleted row ids per real account they post to (for audit rows)."""
    out: dict[uuid.UUID, list[str]] = defaultdict(list)
    for row in sorted(plan.rows.values(), key=lambda r: (r.date, r.id)):
        for account_id in dict.fromkeys(a for a, _ in row.legs):
            if not plan.accounts[account_id].is_virtual:
                out[account_id].append(str(row.id))
    return out


def earliest_date(plan: RemovalPlan) -> date | None:
    dates = [r.date for r in plan.rows.values()] + [r.row.date for r in plan.restore]
    return min(dates) if dates else None


def money(value: Decimal) -> str:
    return format(core.quantize(value).quantize(Decimal("0.01")), "f")
