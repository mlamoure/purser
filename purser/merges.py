"""Merges: a destination's bank rows settle split entries (issue #1042,
DESIGN §3.3, decision 185; replaces decisions 118's and 180's backing).

A split's ``[Account]`` line is a **split entry**: a leg on that account,
counted in its balance and in net worth from the split's date, like any
manual transaction. It is not a hand entry (#824): it moves the balance at
once, is never listed as hand-entered and is never voided by the hand-entry
settle path.

When that account's own feed row arrives it **settles** the entry: one row
for one entry is an ordinary match (``split_backing``: automatic when
certain, otherwise a card); one row, or one set of rows, for several entries
is a **merge** a person or their agent makes (``merge``, with ``dry_run``).
Both are the same record here, a :class:`~purser.models.Merge`:

- each settled entry's split is re-split with that line's leg on
  ``equity.split_clearing`` instead of the destination (a posted split by the
  correction pair, a manual pending in place; the split's own account, its
  categories and its date never move);
- each row's category leg moves to ``equity.split_clearing`` through the
  ledger's own recategorization (decision 177's path), and the row keeps
  the bank's date and amount.

So the destination's postings ARE the bank's rows on the bank's dates, the
split's income and spending are unchanged, and ``equity.split_clearing``
holds the money in transit between the two dates (zero once both passed;
net worth counts it, so history never dips). The row is the visible record
in the destination's register, listing what it covers; the settled entries
leave that register. An **unmerge** is the exact mirror: the split's legs go
back to the destination and each row gets its category back.

A ``kept`` merge records entries a person keeps as they are (the feed will
never send their row): no ledger change; the entry stops waiting, so the
brokerage true-up is free to correct it and the account's reconciliation
stops listing it.

What Purser shows of the entries still waiting (decisions 227 and 228,
issue #1186; ``attention_items``):

- Needs attention lists a merge only as a **supported combination**: one
  unconfirmed bank row and two or more waiting entries of its account, each
  dated inside the one-to-one row window of that row, whose legs sum exactly
  to the row's (``supported_combinations``). The item carries the evidence;
  Purser never merges one by itself.
- A waiting entry whose row window closed with no unconfirmed row that fits
  it, alone or in a combination, is **historical with no counterpart**
  (``no_counterpart``): never in Needs attention, listed in the account's
  reconciliation with Keep.

LOCK ORDER (#1042 A10, folds #969): the destination account, then the
splits by id, then the rows by id, then a ``split_backing`` card. The
automatic passes take each with SKIP LOCKED and never wait for a person.
"""

import itertools
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.orm import Session, aliased, selectinload

from purser import audit, balances, clock, events, matching, voids
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser.core import ledger as core
from purser.db import id_in
from purser.ledger import LedgerError
from purser.logging import get_logger
from purser.models import (
    Account,
    AccountStartingBalance,
    ApiToken,
    Connection,
    Merge,
    MergeEntry,
    MergeRow,
    Posting,
    Transaction,
)

log = get_logger(__name__)

KIND_FEED_ROWS = "feed_rows"
KIND_KEPT = "kept"
KINDS = (KIND_FEED_ROWS, KIND_KEPT)

# A row settles an entry one-to-one when dated within these days of the
# split (A2): feeds may date a contribution a few days before the pay date,
# and plan feeds post 8 to 10 days after an early direct deposit.
ROW_WINDOW_BEFORE_DAYS = 7
ROW_WINDOW_AFTER_DAYS = 14
# A supported combination (decision 227) is searched among at most this many
# waiting entries per bank row, the nearest in date first, and holds at most
# this many of them: 3,784 sums a row at the most.
COMBINATION_CANDIDATES = 12
COMBINATION_MAX_ENTRIES = 8
# One request's bounds: each entry and each row costs a lock.
MAX_ENTRIES = 50
MAX_ROWS = 50

EVENT_CREATED = "merge.created"
EVENT_REMOVED = "merge.removed"

# Why a merge ended (``merges.unmerge_reason``): every value written there. A
# merge a replay made again adds ``:remade:<merge id>`` to ``REASON_PURGE``.
REASON_PERSON = "unmerge"
REASON_UNDO = "undo"
REASON_TRANSFER_COUNTERPART = "transfer_counterpart"
REASON_PENDING_CHANGED = "pending_changed"
REASON_PURGE = "purge"
REASON_SPLIT = "transaction.split"
REASON_UNSPLIT = "transaction.unsplit"
REASON_MATCH_UNDONE = "match.unmatch"

USER_ORIGINS = (core.Origin.HUMAN.value, core.Origin.AGENT.value)


class MergeError(LedgerError):
    """A merge, unmerge or keep the ledger refuses (a 422)."""


@dataclass(frozen=True)
class EntryRef:
    """A split entry as a caller names it: the split (any row of its
    correction chain; the live head is used) and, when the split has more
    than one line on the account, the line's place among its lines
    (1-based, the order ``get_transaction`` lists them)."""

    transaction_id: uuid.UUID
    line: int | None = None


@dataclass
class Entry:
    """One ``[Account]`` line of a live split head, as it stands now."""

    head: Transaction
    root: uuid.UUID
    index: int  # 0-based among the split's lines
    account: Account
    amount: Decimal  # the line, in the flat form's sign
    memo: str | None
    merge_id: uuid.UUID | None = None
    merge_kind: str | None = None
    # Settled the old way (decision 118: bank rows voided into the split): a
    # line the last pass (decision 221) has not converted yet, or marked
    # Kept: settled, never waiting or matchable.
    legacy: bool = False

    @property
    def date(self) -> date:
        return self.head.split_line_date or self.head.date

    @property
    def leg(self) -> Decimal:
        """What the line books on its account: the line negated."""
        return -core.quantize(self.amount)

    @property
    def line(self) -> int:
        return self.index + 1

    @property
    def key(self) -> tuple[uuid.UUID, int]:
        return (self.head.id, self.index)

    @property
    def settled(self) -> bool:
        return self.merge_kind == KIND_FEED_ROWS or self.legacy

    @property
    def kept(self) -> bool:
        return self.merge_kind == KIND_KEPT


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def live_entries(
    session: Session, roots: list[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[MergeEntry, Merge]]]:
    """split root -> its entries in live merges (settled or kept)."""
    if not roots:
        return {}
    out: dict[uuid.UUID, list[tuple[MergeEntry, Merge]]] = defaultdict(list)
    for entry, merge in session.execute(
        select(MergeEntry, Merge)
        .join(Merge, Merge.id == MergeEntry.merge_id)
        .where(MergeEntry.split_root.in_(set(roots)), Merge.unmerged_at.is_(None))
        .order_by(Merge.created_at, MergeEntry.position)
    ).all():
        out[entry.split_root].append((entry, merge))
    return out


def move_split_entries(
    session: Session,
    source: Transaction,
    destination: Transaction,
    *,
    token: ApiToken | None,
) -> None:
    """Move an exact settlement with unchanged account lines.

    The destination already carries the same clearing postings. Moving
    the split part of the merge leaves its bank records and anchor share intact.
    """
    source_root = bank_lineage.correction_roots(session, [source.id])[source.id]
    entries = live_entries(session, [source_root]).get(source_root, [])
    if not entries:
        return
    root = bank_lineage.correction_roots(session, [destination.id])[destination.id]
    for entry, _ in entries:
        entry.split_root = root
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token is not None else None,
        action="merge.move_split",
        entity_type="transaction",
        entity_id=destination.id,
        before={"split_id": str(source.id)},
        after={
            "split_id": str(destination.id),
            "merge_ids": [str(record.id) for record in {m.id: m for _, m in entries}.values()],
        },
    )


def _same(a: Decimal, b: Decimal) -> bool:
    return core.quantize(Decimal(a)) == core.quantize(Decimal(b))


def assign_postings(
    session: Session, tx: Transaction, postings: list[Posting]
) -> dict[uuid.UUID, tuple[Account, Merge]]:
    """posting id -> (the account its line names, the live merge holding it)
    for the legs of split ``tx`` a live merge holds: a settled entry's leg
    sits on ``equity.split_clearing`` and is shown as its ``[Account]`` line
    again; a kept entry's leg is still on its account. Matched by leg amount
    and memo (amount alone when no memo fits): two legs alike in both are
    interchangeable."""
    return assign_postings_many(session, [(tx, postings)])


def assign_postings_many(
    session: Session, splits: list[tuple[Transaction, list[Posting]]]
) -> dict[uuid.UUID, tuple[Account, Merge]]:
    """:func:`assign_postings` for several splits at once (a register page,
    #1080): the same answer, in a fixed number of queries."""
    splits = [(tx, postings) for tx, postings in splits if tx.split_account_id is not None]
    if not splits:
        return {}
    roots = bank_lineage.correction_roots(session, [tx.id for tx, _ in splits])
    entries = live_entries(session, list(roots.values()))
    if not entries:
        return {}
    accounts = {
        a.id: a
        for a in session.execute(
            select(Account).where(
                Account.id.in_({m.account_id for held in entries.values() for _, m in held})
            )
        ).scalars()
    }
    out: dict[uuid.UUID, tuple[Account, Merge]] = {}
    for tx, postings in splits:
        free = list(postings)
        left = list(entries.get(roots[tx.id], []))
        for strict in (True, False):
            for item in list(left):
                entry, merge = item
                target = accounts.get(merge.account_id)
                if target is None:
                    continue
                for p in free:
                    on_right = (
                        ledger_service.is_split_clearing(p.account)
                        if merge.kind == KIND_FEED_ROWS
                        else p.account_id == merge.account_id
                    )
                    if not on_right or not _same(p.amount, entry.amount):
                        continue
                    if strict and (p.memo or None) != (entry.memo or None):
                        continue
                    out[p.id] = (target, merge)
                    free.remove(p)
                    left.remove(item)
                    break
    return out


class PageReads:
    """One register page's split entries and account coverages, read once
    and shared by everything the page computes from them (#1434): the "no
    matching row yet" badge, the entry states, the unmatched reasons. Each
    read the same rows per split before, two or three times a page."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._entries: dict[uuid.UUID, list[Entry]] = {}
        self._coverage: dict[uuid.UUID, Coverage] = {}

    def prefetch(self, heads: list[Transaction]) -> None:
        """Read the entries of every split of ``heads`` not read yet, at once."""
        unread = [head for head in heads if head.id not in self._entries]
        if unread:
            self._entries.update(split_entries_many(self.session, unread))

    def entries(self, head: Transaction) -> list[Entry]:
        found = self._entries.get(head.id)
        if found is None:
            found = self._entries[head.id] = split_entries(self.session, head)
        return found

    def coverage(self, account: Account) -> "Coverage":
        found = self._coverage.get(account.id)
        if found is None:
            found = self._coverage[account.id] = coverage(self.session, account)
        return found


def split_entries(session: Session, head: Transaction) -> list[Entry]:
    """The ``[Account]`` lines of split ``head`` as entries, in line order."""
    return split_entries_many(session, [head])[head.id]


def split_entries_many(session: Session, heads: list[Transaction]) -> dict[uuid.UUID, list[Entry]]:
    """``split_entries`` for many splits, their lines read together
    (``splits.describe_lines_many``, #1434)."""
    from purser import splits  # function-local: splits imports this module

    out: dict[uuid.UUID, list[Entry]] = {head.id: [] for head in heads}
    split_heads = [head for head in heads if head.split_account_id is not None]
    if not split_heads:
        return out
    roots = bank_lineage.correction_roots(session, [head.id for head in split_heads])
    lines_of = splits.describe_lines_many(session, split_heads)
    for head in split_heads:
        for index, line in enumerate(lines_of[head.id]):
            if line["kind"] != "account":
                continue
            account = session.get(Account, uuid.UUID(str(line["account_id"])))
            assert account is not None
            out[head.id].append(
                Entry(
                    head=head,
                    root=roots[head.id],
                    index=index,
                    account=account,
                    amount=core.quantize(line["amount"]),
                    memo=line["memo"],
                    merge_id=line.get("merge_id"),
                    merge_kind=line.get("merge_kind"),
                    legacy=bool(line.get("legacy_backing_ids")),
                )
            )
    return out


def _live_split_heads() -> Any:
    return and_(
        Transaction.split_account_id.is_not(None),
        Transaction.status.in_(matching.MATCHABLE_STATUSES),
        Transaction.superseded_by.is_(None),
        bank_lineage.chain_head_clause(),
    )


def _load(session: Session, ids: Any) -> list[Transaction]:
    ids = list(ids)
    if not ids:
        return []
    return list(
        session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(Transaction.id.in_(ids))
            .order_by(Transaction.date, Transaction.created_at, Transaction.id)
        ).scalars()
    )


def _written_split(row: Transaction) -> bool:
    # An entered scheduled occurrence (decision 308) is the schedule's standing
    # instruction; its entry terms follow every correction and reopen.
    return (
        row.origin in USER_ORIGINS
        or row.entry_terms is not None
        or row.split_line_date is not None
        or (row.status == "pending" and row.source_fetch_id is not None)
    )


def _written_split_clause(row: Any) -> Any:
    return or_(
        row.origin.in_(USER_ORIGINS),
        row.entry_terms.is_not(None),
        row.split_line_date.is_not(None),
        and_(row.status == "pending", row.source_fetch_id.is_not(None)),
    )


def open_entries(
    session: Session,
    *,
    account_ids: list[uuid.UUID] | None = None,
    since: date | None = None,
    user_only: bool = False,
) -> list[Entry]:
    """Every split entry still on its account (not settled), kept or not,
    on ``account_ids`` (all accounts when None), from splits dated on or
    after ``since`` (and, ``user_only``, a person's or an agent's). Settled
    entries left their account, so one query over that account's legs
    finds the rest."""
    query = (
        select(Transaction.id)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            _live_split_heads(),
            Account.is_virtual.is_(False),
            Posting.account_id != Transaction.split_account_id,
        )
        .distinct()
    )
    if account_ids is not None:
        query = query.where(Posting.account_id.in_(account_ids))
    if since is not None:
        query = query.where(func.coalesce(Transaction.split_line_date, Transaction.date) >= since)
    if user_only:
        query = query.where(_written_split_clause(Transaction))
    heads = _load(session, session.execute(query).scalars())
    wanted = set(account_ids) if account_ids is not None else None
    out = []
    entries_of = split_entries_many(session, heads)
    for head in heads:
        for entry in entries_of[head.id]:
            if entry.settled:
                continue
            if wanted is not None and entry.account.id not in wanted:
                continue
            out.append(entry)
    return out


@dataclass(frozen=True)
class Coverage:
    """From which day an account's own feed rows can settle a split entry:
    ``start`` (None: from any day). An entry dated before it is history the
    account's starting balance already counts (``covered_by``) or that its
    feed never delivered."""

    start: date | None
    covered_by: str | None  # starting_balance | None
    covered_through: date | None  # the last day the figure covers


def coverage(session: Session, account: Account) -> Coverage:
    """The day the account's feed coverage starts (``coverages``)."""
    return coverages(session, [account])[account.id]


def coverages(session: Session, accounts: Collection[Account]) -> dict[uuid.UUID, Coverage]:
    """``{account: the day its feed coverage starts}`` (#1042 A3/A6): the
    starting balance's horizon (rows before it are what the starting balance
    stands for, decision 123) or its ``feed_start``, whichever is later; on
    an account with neither, the feed's own reach (``feed_reaches``). In a
    fixed number of reads: a register page's rows touch many accounts
    (#1434)."""
    if not accounts:
        return {}
    held = {
        row.account_id: row
        for row in session.scalars(
            select(AccountStartingBalance).where(
                id_in(AccountStartingBalance.account_id, [account.id for account in accounts])
            )
        )
    }
    out: dict[uuid.UUID, Coverage] = {}
    unfigured: list[Account] = []
    for account in accounts:
        figure = held.get(account.id)
        days = [
            day
            for day in (figure.horizon if figure else None, account.feed_start)
            if day is not None
        ]
        if not days:
            unfigured.append(account)
            continue
        out[account.id] = Coverage(
            start=max(days),
            covered_by="starting_balance" if figure else None,
            covered_through=core.days_before(figure.horizon) if figure else None,
        )
    # No starting figure (a SimpleFIN feed-holdings account has none, §7.5):
    # the feed's own reach. An entry dated before it is history the feed
    # never delivers (the true-up corrects it); one dated after it waits.
    reach = feed_reaches(session, unfigured)
    for account in unfigured:
        out[account.id] = Coverage(start=reach[account.id], covered_by=None, covered_through=None)
    return out


def _first_window(session: Session, connection: Connection) -> date:
    """The earliest day the connection's first fetch reached (the first sync
    reaches ``FIRST_SYNC_DAYS`` behind it), or would reach before any fetch."""
    from purser.feed import service as feed_service

    window = feed_service._first_fetch_window_start(session, connection.id)
    if window is not None:
        return window
    return connection.created_at.date() - timedelta(days=feed_service.FIRST_SYNC_DAYS)


def feed_reach(session: Session, account: Account) -> date | None:
    """The earliest day the account's feed has reached (``feed_reaches``)."""
    return feed_reaches(session, [account])[account.id]


def feed_reaches(session: Session, accounts: Collection[Account]) -> dict[uuid.UUID, date | None]:
    """``{account: the earliest day its feed has reached}``: the earliest of
    its first imported feed row, its connection's first window
    (``_first_window``) and how far a backfill went (``backfill_cursor``).
    None for an account without a feed.

    A first row dated in or after the first window never moves the answer,
    so only the rows before the latest of the windows are read, not the
    accounts' whole histories (#1432)."""
    fed = {
        account.id: account.connection_id
        for account in accounts
        if account.connection_id is not None
    }
    out: dict[uuid.UUID, date | None] = {account.id: None for account in accounts}
    if not fed:
        return out
    known = {
        connection.id: (_first_window(session, connection), connection.backfill_cursor)
        for connection in session.scalars(
            select(Connection).where(id_in(Connection.id, set(fed.values())))
        )
    }
    first_rows = dict(
        session.execute(
            select(Posting.account_id, func.min(Transaction.date))
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                id_in(Posting.account_id, fed),
                Transaction.origin == core.Origin.IMPORT.value,
                Transaction.source_fetch_id.is_not(None),
                Transaction.date < max(window for window, _ in known.values()),
            )
            .group_by(Posting.account_id)
        ).all()
    )
    for account_id, connection_id in fed.items():
        window, cursor = known[connection_id]
        days = (first_rows.get(account_id), window, cursor)
        out[account_id] = min(day for day in days if day is not None)
    return out


def feed_connected(account: Account) -> bool:
    return (
        not account.is_virtual and account.connection_id is not None and account.closed_at is None
    )


def is_waiting(entry: Entry, cover: Coverage) -> bool:
    """A3: a split entry on a feed-connected account, made by a person or an
    agent, dated on or after the start of the feed's coverage, neither
    settled nor kept. An entry on a loan or property never waits (decision
    406): that account follows its balance, the true-up holds nothing back
    for it (decision 390), so nothing on its register waits for its bank;
    a lender's row of exactly the leg still settles it (``is_matchable``)."""
    from purser import hand_entries

    return (
        entry.merge_kind is None
        and not entry.legacy
        and _written_split(entry.head)
        and feed_connected(entry.account)
        and hand_entries.sends_own_rows(entry.account)
        and (cover.start is None or entry.date >= cover.start)
    )


def is_matchable(entry: Entry, cover: Coverage) -> bool:
    """An entry a bank row may settle one-to-one: a person's or an agent's,
    neither settled nor kept, on an open account, dated on or after the
    account's coverage. A file import's rows settle one as a feed's do, so
    unlike ``is_waiting`` the account need not have a feed."""
    return (
        entry.merge_kind is None
        and not entry.legacy
        and _written_split(entry.head)
        and not entry.account.is_virtual
        and entry.account.closed_at is None
        and (cover.start is None or entry.date >= cover.start)
    )


def matchable_entries(session: Session, *, since: date | None = None) -> list[Entry]:
    """Every entry a bank row may settle (``is_matchable``), oldest first."""
    found = open_entries(session, since=since, user_only=True)
    covers: dict[uuid.UUID, Coverage] = {}
    out = []
    for entry in found:
        cover = covers.get(entry.account.id)
        if cover is None:
            cover = covers[entry.account.id] = coverage(session, entry.account)
        if is_matchable(entry, cover):
            out.append(entry)
    out.sort(key=lambda e: (e.head.date, e.head.created_at, e.head.id, e.index))
    return out


def waiting_entries(session: Session, *, account_ids: list[uuid.UUID] | None = None) -> list[Entry]:
    """Every waiting entry (A3), on ``account_ids`` when given, oldest
    first. Read per bank-connected account from its coverage's start, so
    entries the starting figure covers (years of them, on an account set up
    late) are never loaded."""
    entry = aliased(Transaction)
    leg = aliased(Posting)
    query = (
        select(Account)
        .where(
            Account.is_virtual.is_(False),
            Account.connection_id.is_not(None),
            Account.closed_at.is_(None),
            Account.id.in_(
                select(leg.account_id)
                .join(entry, entry.id == leg.transaction_id)
                .where(
                    entry.split_account_id.is_not(None),
                    leg.account_id != entry.split_account_id,
                    entry.status.in_(matching.MATCHABLE_STATUSES),
                    entry.superseded_by.is_(None),
                    _written_split_clause(entry),
                )
            ),
        )
        .order_by(Account.id)
    )
    if account_ids is not None:
        query = query.where(Account.id.in_(account_ids))
    out = []
    for account in session.execute(query).scalars():
        cover = coverage(session, account)
        for found in open_entries(
            session, account_ids=[account.id], since=cover.start, user_only=True
        ):
            if is_waiting(found, cover):
                out.append(found)
    out.sort(key=lambda e: (e.head.date, e.head.created_at, e.head.id, e.index))
    return out


def entry_state(entry: Entry, cover: Coverage) -> str:
    """What the register shows on an entry still on its account:
    ``waiting``, ``kept``, ``covered_by_starting_balance``,
    ``before_feed`` (dated before a feed with
    no starting figure: the true-up corrects it), ``no_feed`` or
    ``follows_balance`` (a loan or property with a feed: nothing there waits
    for a bank row, decision 406). ``follows_balance`` is read before the
    coverage checks, so a line dated before coverage on such an account
    reads it too: a loan has no starting-balance row, and its feed's balance
    covers every date alike."""
    from purser import hand_entries

    if entry.kept:
        return "kept"
    if not feed_connected(entry.account):
        return "no_feed"
    if not hand_entries.sends_own_rows(entry.account):
        return "follows_balance"
    if cover.start is not None and entry.date < cover.start:
        if cover.covered_through is not None and entry.date <= cover.covered_through:
            return f"covered_by_{cover.covered_by}"
        return "before_feed"
    if not _written_split(entry.head):
        return "imported"
    return "waiting"


def held_for_waiting(session: Session, account: Account, as_of: date) -> tuple[Decimal, int]:
    """What the brokerage true-up holds back on ``account`` (#1042 A3): the
    sum of its waiting entries' legs dated on or before ``as_of``, and how
    many there are. A waiting entry counts in the postings now and will
    leave them when its row settles it, so the broker's cash does not hold
    it yet."""
    held = Decimal(0)
    count = 0
    for entry in waiting_entries(session, account_ids=[account.id]):
        if entry.date <= as_of:
            held += entry.leg
            count += 1
    return core.quantize(held), count


# ---------------------------------------------------------------------------
# Bank identity (a purge and a replay keep it)
# ---------------------------------------------------------------------------


def bank_keys(session: Session, row_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """row id -> the bank identity of the line it carries: the content hash
    held along its lineage (the row's own, else the nearest earlier row's),
    else its lineage root's id. A merge, a rejection and an unmerge are
    remembered by this key, so the memory survives a purge and a replay,
    which delete the rows but bring back the same bank identities."""
    if not row_ids:
        return {}
    ancestry = bank_lineage.ancestry(session, row_ids)
    every = {i for rid in row_ids for i in (rid, *ancestry[rid])}
    hashes = dict(
        session.execute(
            select(Transaction.id, Transaction.content_hash).where(
                Transaction.id.in_(every), Transaction.content_hash.is_not(None)
            )
        ).all()
    )
    out: dict[uuid.UUID, str] = {}
    for rid in row_ids:
        chain = [rid, *ancestry[rid]]
        held = next((hashes[i] for i in chain if i in hashes), None)
        out[rid] = f"h:{held}" if held is not None else f"r:{chain[-1]}"
    return out


# ---------------------------------------------------------------------------
# Records: what the destination's register shows on a merge's rows
# ---------------------------------------------------------------------------


def merge_of_rows(session: Session, row_ids: list[uuid.UUID]) -> dict[uuid.UUID, Merge]:
    """row id -> the live merge whose record it is (by correction root)."""
    if not row_ids:
        return {}
    roots = bank_lineage.correction_roots(session, row_ids)
    found = {
        root: merge
        for root, merge in session.execute(
            select(MergeRow.row_root, Merge)
            .join(Merge, Merge.id == MergeRow.merge_id)
            .where(MergeRow.row_root.in_(set(roots.values())), Merge.unmerged_at.is_(None))
        ).all()
    }
    return {rid: found[root] for rid, root in roots.items() if root in found}


def covers(session: Session, merge: Merge) -> list[dict[str, Any]]:
    """The entries a merge covers, as the record lists them: the split's
    live head, date, payee, line and leg."""
    roots = [e.split_root for e in merge.entries]
    current = bank_lineage.current_rows(session, roots)
    heads = {t.id: t for t in _load(session, set(current.values()))}
    out = []
    for entry in merge.entries:
        head = heads.get(current[entry.split_root])
        out.append(
            {
                "transaction_id": str(head.id) if head else None,
                "date": head.date if head else None,
                "payee": head.payee.name if head is not None and head.payee else None,
                "line": entry.position + 1,
                "amount": core.quantize(Decimal(entry.amount)),
                "memo": entry.memo,
            }
        )
    return out


def correction_heads(session: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """``{row: the head of its correction chain}``: forward through
    corrections only, never from a void pending to its posted successor (the
    merge's pending carry decides that, A4)."""
    current = {row_id: row_id for row_id in ids}
    for _ in range(64):
        step = bank_lineage._replacements(session, set(current.values()))
        if not step:
            break
        current = {row_id: step.get(now, now) for row_id, now in current.items()}
    return current


def record_rows(session: Session, merge: Merge) -> list[Transaction]:
    """:func:`record_rows_many` for one merge."""
    return record_rows_many(session, [merge])[merge.id]


def record_rows_many(
    session: Session, merges: Collection[Merge]
) -> dict[uuid.UUID, list[Transaction]]:
    """Each live merge's rows as they stand now (the heads of their
    correction chains), in position order; a row a purge removed is absent. A
    pending record the bank dropped is the void pending until the carry
    decides."""
    if len(merges) > 1:  # one read of their rows, not one per merge
        ids = [m.id for m in merges]
        session.scalars(
            select(Merge).options(selectinload(Merge.rows)).where(Merge.id.in_(ids))
        ).all()
    roots = {m.id: [r.row_root for r in m.rows if r.row_root is not None] for m in merges}
    current = correction_heads(session, [root for found in roots.values() for root in found])
    rows = {t.id: t for t in _load(session, set(current.values()))}
    return {
        merge_id: [rows[current[root]] for root in found if current[root] in rows]
        for merge_id, found in roots.items()
    }


def describe(session: Session, merge: Merge) -> dict[str, Any]:
    account = session.get(Account, merge.account_id)
    rows = record_rows(session, merge) if merge.kind == KIND_FEED_ROWS else []
    return {
        "merge_id": str(merge.id),
        "kind": merge.kind,
        "account": account.path if account else None,
        "account_id": str(merge.account_id),
        "automatic": merge.automatic,
        "converted": merge.converted,
        "created_at": merge.created_at,
        "unmerged_at": merge.unmerged_at,
        "date": max((r.date for r in rows), default=None),
        "amount": core.quantize(sum((Decimal(e.amount) for e in merge.entries), Decimal(0))),
        "entries": covers(session, merge),
        "rows": [
            {
                "transaction_id": str(r.id),
                "date": r.date,
                "amount": _leg_on(r, merge.account_id),
                "status": r.status,
            }
            for r in rows
        ],
    }


def _leg_on(row: Transaction, account_id: uuid.UUID) -> Decimal:
    return core.quantize(
        sum((Decimal(p.amount) for p in row.postings if p.account_id == account_id), Decimal(0))
    )


# ---------------------------------------------------------------------------
# The writes
# ---------------------------------------------------------------------------


def _require_write(token: ApiToken | None, what: str) -> None:
    from purser.admin import security

    if token is not None and not security.can_write(token.scopes):
        raise MergeError(f"{what} requires write scope")


def _lock_account(session: Session, account_id: uuid.UUID, *, skip_locked: bool) -> Account:
    found = session.execute(
        select(Account)
        .where(Account.id == account_id)
        .with_for_update(key_share=True, skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if found is None:
        if skip_locked:
            raise ledger_service.RowBusy("the account is held by another writer")
        raise ledger_service.NotFoundError(f"account {account_id} not found")
    return found


def _is_live_head(session: Session, tx: Transaction | None) -> bool:
    return (
        tx is not None
        and tx.split_account_id is not None
        and tx.status in matching.MATCHABLE_STATUSES
        and tx.superseded_by is None
        and not session.execute(
            select(exists().where(Transaction.reverses_id == tx.id))
        ).scalar_one()
    )


def _resolve_entries(
    session: Session, refs: list[EntryRef], account: Account | None
) -> list[Entry]:
    """The entries ``refs`` name, read from the splits' live heads (the
    caller locked them)."""
    out: list[Entry] = []
    seen: set[tuple[uuid.UUID, int]] = set()
    current = bank_lineage.current_rows(session, [r.transaction_id for r in refs])
    for ref in refs:
        head = session.get(Transaction, current[ref.transaction_id])
        if not _is_live_head(session, head):
            raise MergeError(f"transaction {ref.transaction_id} is not a live split")
        assert head is not None
        lines = split_entries(session, head)
        if ref.line is not None:
            found = [e for e in lines if e.line == ref.line]
            if not found:
                raise MergeError(
                    f"line {ref.line} of split {head.id} is not an [Account] line "
                    "(lines count from 1, in the order get_transaction lists them)"
                )
        else:
            found = [
                e
                for e in lines
                if (account is None or e.account.id == account.id) and not e.settled
            ]
            if len(found) != 1:
                where = f" on {account.path}" if account is not None else ""
                raise MergeError(
                    f"split {head.id} has {len(found)} open [Account] lines{where}; "
                    "name the line (line, counting from 1)"
                )
        entry = found[0]
        if account is not None and entry.account.id != account.id:
            raise MergeError(
                f"line {entry.line} of split {head.id} books to {entry.account.path}, "
                f"not {account.path}"
            )
        if entry.legacy:
            raise MergeError(
                f"line {entry.line} of split {head.id} was matched the old way: its bank rows "
                "were folded into the split before merges, and the upgrade kept it as it is. "
                "To merge it instead, save the split without those rows (or remove the split): "
                "they come back as they were, and the line then waits for them"
            )
        if entry.settled:
            raise MergeError(
                f"line {entry.line} of split {head.id} is already in a merge; unmerge it first"
            )
        if entry.key in seen:
            raise MergeError(f"line {entry.line} of split {head.id} is named twice")
        seen.add(entry.key)
        out.append(entry)
    return out


def row_refusal(session: Session, row: Transaction, account: Account) -> str | None:
    """Why ``row`` cannot settle a split entry on ``account`` (None when it
    can): a live single bank row on the account (one account leg, one
    category), carrying a bank line, not a transfer, a split, trade cash or
    another merge's record, not voided, with a nonzero leg, its bank line
    settling no bill."""
    if row.status not in matching.MATCHABLE_STATUSES or row.superseded_by is not None:
        return f"is {row.status}: only a live pending or posted row matches a split entry"
    if session.execute(select(exists().where(Transaction.reverses_id == row.id))).scalar_one():
        return "was corrected; name its replacement"
    if voids.voided_refusal(session, row) is not None:
        return "is voided"
    if row.split_account_id is not None:
        return "is a split; a merge takes single bank rows"
    real = [p for p in row.postings if not p.account.is_virtual]
    virtual = [p for p in row.postings if p.account.is_virtual]
    if len(real) != 1 or len(virtual) != 1:
        return "is not a single bank row (one account leg, one category)"
    if real[0].account_id != account.id:
        return f"is on {real[0].account.path}, not on {account.path}"
    if ledger_service.has_clearing_leg(row.postings):
        return "is already the record of a merge"
    if ledger_service.has_system_leg(row.postings):
        return "moves with a securities trade or an asset's value"
    if core.quantize(Decimal(real[0].amount)) == 0:
        return "is zero"
    if not matching.bank_line_ids(session, [row]):
        return "is not a bank row: a merge takes rows the bank (or an import) delivered"
    if matching.rows_holding_a_match(session, [row]):
        return "has a match with a scheduled transaction; unmatch it first"
    return None


def _repoint_split(
    session: Session,
    *,
    head: Transaction,
    moves: list[tuple[uuid.UUID, uuid.UUID, Decimal, str | None]],
    token: ApiToken | None,
    action: str,
    audit_extra: dict[str, Any],
) -> Transaction:
    """Re-split ``head`` with each ``(from account, to account, leg, memo)``
    leg moved: the correction pair for a posted split (it keeps its origin,
    so a person's split stays theirs), in place for a manual pending one."""
    from purser import splits

    postings = list(head.postings)
    specs: list[core.PostingSpec] = []
    taken: set[uuid.UUID] = set()
    for source, target, leg, memo in moves:
        found = None
        for strict in (True, False):
            found = next(
                (
                    p
                    for p in postings
                    if p.id not in taken
                    and p.account_id == source
                    and _same(p.amount, leg)
                    and (not strict or (p.memo or None) == (memo or None))
                ),
                None,
            )
            if found is not None:
                break
        if found is None:
            raise MergeError(f"split {head.id} has no leg of {leg} to move; read it again")
        taken.add(found.id)
        specs.append(
            core.PostingSpec(
                account_id=target,
                amount=core.quantize(Decimal(found.amount)),
                currency=found.currency.strip(),
                memo=found.memo,
            )
        )
    for p in postings:
        if p.id in taken:
            continue
        specs.append(
            core.PostingSpec(
                account_id=p.account_id,
                amount=core.quantize(Decimal(p.amount)),
                currency=p.currency.strip(),
                memo=p.memo,
                takes_difference=p.takes_difference,
            )
        )
    if head.status == core.Status.POSTED.value:
        new = ledger_service.reverse_and_replace_with_specs(
            session,
            tx=head,
            token=token,
            replacement_specs=specs,
            origin=core.Origin(head.origin),
            action=action,
            audit_extra=audit_extra,
            split_account_id=head.split_account_id,
        )
        if head.entered_on is not None:
            new.entered_on = head.entered_on
        return new
    return splits._rewrite_in_place(
        session,
        tx=head,
        specs=specs,
        split_account_id=head.split_account_id,
        token=token,
        action=action,
        audit_extra=audit_extra,
    )


def _move_category(
    session: Session,
    *,
    row: Transaction,
    category: Account,
    token: ApiToken | None,
    action: str,
    audit_extra: dict[str, Any],
) -> Transaction:
    """The row's category leg onto ``category`` through the ledger's own
    recategorization: the correction pair for a posted row, in place for a
    pending one (decision 177's path). The bank leg, the date, the amount,
    the payee and the description stay the bank's."""
    real = next(p for p in row.postings if not p.account.is_virtual)
    leg = next(p for p in row.postings if p.account.is_virtual)
    if row.status == core.Status.POSTED.value:
        specs = core.expand_flat(
            account_id=real.account_id,
            category_id=category.id,
            amount=core.quantize(Decimal(real.amount)),
            currency=real.currency.strip(),
        )
        origin = core.Origin(row.origin) if row.origin in USER_ORIGINS else core.Origin.SYSTEM
        return ledger_service.reverse_and_replace_with_specs(
            session,
            tx=row,
            token=token,
            replacement_specs=specs,
            origin=origin,
            action=action,
            audit_extra={**audit_extra, "category": str(category.path)},
        )
    before = str(leg.account.path)
    leg.account = category
    session.flush()
    session.expire(row, ["postings"])
    balances.mark_dirty(session, row.date)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action=action,
        entity_type="transaction",
        entity_id=row.id,
        before={"category": before},
        after={"category": str(category.path), **audit_extra},
    )
    return row


def _category_of(row: Transaction) -> Account:
    return next(p.account for p in row.postings if p.account.is_virtual)


def _follow_starting_figures(session: Session, account_ids: set[uuid.UUID]) -> None:
    """A6: every account a split write, an un-split or a merge touched gives
    its starting balance the chance to follow at once (an entry dated
    before the starting balance is older history it gives way to), instead
    of at the next sync."""
    from purser import starting_balance

    session.flush()
    for account_id in sorted(account_ids):
        if starting_balance.get(session, account_id) is not None:
            starting_balance.reseat(session, account_id, skip_locked=True)


def follow_starting_figures(session: Session, txs: list[Transaction | None]) -> None:
    """``_follow_starting_figures`` for every real account ``txs`` post to."""
    ids: set[uuid.UUID] = set()
    for tx in txs:
        if tx is None:
            continue
        for p in tx.postings:
            if not p.account.is_virtual:
                ids.add(p.account_id)
    _follow_starting_figures(session, ids)


def _take_out_of_starting(
    session: Session, account: Account, entry: Entry
) -> tuple[Decimal, Decimal] | None:
    """What the account's starting balance's stored sums hold of ``entry``'s
    leg (decision 174's rule, ``counted_for_line`` on the split's line): a
    merge takes the leg out of the account, so it takes it out of the stored
    sums too, and an unmerge puts back exactly that. None for nothing.
    Raises ``StartingBalanceError`` where Purser cannot tell."""
    from purser import starting_balance

    counted = starting_balance.counted_for_line(session, account.id, entry.head)
    if counted is None:
        return None
    leg = entry.leg

    def part(total: Decimal) -> Decimal:
        if total == 0 or (total > 0) != (leg > 0):
            return Decimal(0)
        return leg if abs(leg) <= abs(total) else core.quantize(total)

    posted, pending = part(counted.posted), part(counted.pending)
    if posted == 0 and pending == 0:
        return None
    return core.quantize(posted), core.quantize(pending)


@dataclass
class _Plan:
    account: Account
    entries: list[Entry]
    rows: list[Transaction]
    out: dict[str, Any] = field(default_factory=dict)


def _plan(
    session: Session,
    *,
    refs: list[EntryRef],
    row_ids: list[uuid.UUID],
    account_ref: str | None,
    kind: str,
    skip_locked: bool,
) -> _Plan:
    if not refs:
        raise MergeError("a merge names at least one split entry")
    if len(refs) > MAX_ENTRIES:
        raise MergeError(f"a merge names at most {MAX_ENTRIES} split entries, not {len(refs)}")
    if len(row_ids) > MAX_ROWS:
        raise MergeError(f"a merge names at most {MAX_ROWS} rows, not {len(row_ids)}")
    if kind == KIND_FEED_ROWS and not row_ids:
        raise MergeError(
            "a merge needs the destination's bank rows; to keep entries as they are, use keep"
        )
    if kind == KIND_KEPT and row_ids:
        raise MergeError("keep names split entries only, no rows")
    if len(set(row_ids)) != len(row_ids):
        raise MergeError("a row is named twice")
    # The account first (A10), from the request, else the rows, else the
    # one account the entries name.
    current_rows = bank_lineage.current_rows(session, row_ids) if row_ids else {}
    rows = _load(session, set(current_rows.values()))
    if len(rows) != len(set(current_rows.values())):
        missing = set(current_rows.values()) - {r.id for r in rows}
        raise MergeError(f"row not found: {', '.join(str(i) for i in sorted(missing))}")
    account_id: uuid.UUID | None = None
    if account_ref:
        account_id = ledger_service.resolve_account(session, account_ref).id
    elif rows:
        real = {p.account_id for r in rows for p in r.postings if not p.account.is_virtual}
        if len(real) == 1:
            account_id = next(iter(real))
    if account_id is None:
        # Read the entries once unlocked, only to find their account.
        heads = bank_lineage.current_rows(session, [r.transaction_id for r in refs])
        found: set[uuid.UUID] = set()
        for ref in refs:
            head = session.get(Transaction, heads[ref.transaction_id])
            if head is None:
                continue
            for e in split_entries(session, head):
                if (ref.line is None or e.line == ref.line) and not e.settled:
                    found.add(e.account.id)
        if len(found) > 1:
            raise MergeError(
                "the entries' lines book to several accounts: name one with account (path or id)"
            )
        if not found:
            raise MergeError(
                "no entry names a waiting [Account] line (a category line, or one already "
                "matched or kept)"
            )
        account_id = next(iter(found))
    account = _lock_account(session, account_id, skip_locked=skip_locked)
    if account.is_virtual:
        raise MergeError(f"{account.path} is a category, not an account")
    if account.closed_at is not None and account.id not in session.info.get(
        "historical_accounts", ()
    ):
        raise MergeError(f"{account.path} is closed; reopen it to merge on it")
    # Then the splits by id, then the rows by id.
    head_ids = sorted(
        set(bank_lineage.current_rows(session, [r.transaction_id for r in refs]).values())
    )
    ledger_service.lock_rows(session, _load(session, head_ids), skip_locked=skip_locked)
    entries = _resolve_entries(session, refs, account)
    ledger_service.lock_rows(session, rows, skip_locked=skip_locked)
    rows = _load(session, [r.id for r in rows])
    for row in rows:
        why = row_refusal(session, row, account)
        if why is not None:
            raise MergeError(f"row {row.id} {why}")
    if kind == KIND_KEPT:
        for e in entries:
            if e.kept:
                raise MergeError(f"line {e.line} of split {e.head.id} is already kept")
    total_entries = core.quantize(sum((e.leg for e in entries), Decimal(0)))
    total_rows = core.quantize(sum((_leg_on(r, account.id) for r in rows), Decimal(0)))
    if kind == KIND_FEED_ROWS and total_entries != total_rows:
        raise MergeError(
            f"the entries book {total_entries} on {account.path} and the rows sum to "
            f"{total_rows}: a merge's entries and rows sum exactly the same (a rounding "
            "difference stays an explicit line on the split)"
        )
    if kind == KIND_FEED_ROWS and total_entries == 0:
        raise MergeError("a merge moves a nonzero amount")
    plan = _Plan(account=account, entries=entries, rows=rows)
    plan.out = {
        "kind": kind,
        "account": str(account.path),
        "account_id": str(account.id),
        "amount": total_entries,
        "date": max((r.date for r in rows), default=None),
        "entries": [
            {
                "transaction_id": str(e.head.id),
                "line": e.line,
                "date": e.head.date,
                "payee": e.head.payee.name if e.head.payee else None,
                "amount": e.leg,
                "memo": e.memo,
            }
            for e in entries
        ],
        "rows": [
            {
                "transaction_id": str(r.id),
                "date": r.date,
                "amount": _leg_on(r, account.id),
                "status": r.status,
                "description": r.description,
            }
            for r in rows
        ],
    }
    return plan


def merge(
    session: Session,
    *,
    entries: list[EntryRef],
    row_ids: list[uuid.UUID],
    token: ApiToken | None,
    account_ref: str | None = None,
    dry_run: bool = False,
    automatic: bool = False,
    converted: bool = False,
    suggestion_id: uuid.UUID | None = None,
    skip_locked: bool = False,
    signal: str | None = None,
) -> dict[str, Any]:
    """Settle split entries with the destination's bank rows (decision 185):
    the entries' legs and the rows' category legs move to
    ``equity.split_clearing``, so the rows become the record on the bank's
    dates and the money counts once. The entries and the rows sum exactly
    the same. ``dry_run`` checks everything and writes nothing.
    ``token=None`` is Purser itself (the automatic one-to-one match, the
    upgrade's conversion). ``signal`` (``rule:<id>``) names the
    transfer_link rule that settled it on its own (decision 241), recorded on
    the audit row. The caller owns the commit."""
    _require_write(token, "a merge")
    plan = _plan(
        session,
        refs=entries,
        row_ids=row_ids,
        account_ref=account_ref,
        kind=KIND_FEED_ROWS,
        skip_locked=skip_locked,
    )
    if dry_run:
        return {"dry_run": True, **plan.out}
    return _write_merge(
        session,
        plan,
        token=token,
        automatic=automatic,
        converted=converted,
        suggestion_id=suggestion_id,
        signal=signal,
    )


def _write_merge(
    session: Session,
    plan: _Plan,
    *,
    token: ApiToken | None,
    automatic: bool,
    converted: bool,
    suggestion_id: uuid.UUID | None,
    signal: str | None = None,
) -> dict[str, Any]:
    from purser import starting_balance

    account = plan.account
    clearing = ledger_service.split_clearing_account(session)
    # The starting balance's share first, before anything moves: where
    # Purser cannot tell what it counted, the merge is refused with the
    # remedy rather than adjusted by a guess (decision 174's rule).
    taken: list[tuple[Decimal, Decimal] | None] = []
    for entry in plan.entries:
        try:
            taken.append(_take_out_of_starting(session, account, entry))
        except starting_balance.StartingBalanceError as exc:
            raise MergeError(str(exc)) from exc
    record = Merge(
        kind=KIND_FEED_ROWS,
        account_id=account.id,
        automatic=automatic,
        converted=converted,
        suggestion_id=suggestion_id,
        created_by=token.id if token else None,
    )
    session.add(record)
    session.flush()
    session.refresh(record, ["created_at"])  # the server default, for the response
    extra = {"merge_id": str(record.id)}
    by_head: dict[uuid.UUID, list[Entry]] = defaultdict(list)
    for entry in plan.entries:
        by_head[entry.head.id].append(entry)
    roots = bank_lineage.correction_roots(session, list(by_head))
    for position, entry in enumerate(plan.entries):
        moved = taken[position]
        session.add(
            MergeEntry(
                merge_id=record.id,
                split_root=roots[entry.head.id],
                position=entry.index,
                amount=entry.leg,
                memo=entry.memo,
                starting_posted=moved[0] if moved is not None else None,
                starting_pending=moved[1] if moved is not None else None,
            )
        )
    heads: list[Transaction] = []
    for its in by_head.values():
        head = its[0].head
        heads.append(
            _repoint_split(
                session,
                head=head,
                moves=[(account.id, clearing.id, e.leg, e.memo) for e in its],
                token=token,
                action="merge.split_entry",
                audit_extra=extra,
            )
        )
    keys = bank_keys(session, [r.id for r in plan.rows])
    row_roots = bank_lineage.correction_roots(session, [r.id for r in plan.rows])
    records: list[Transaction] = []
    for position, row in enumerate(plan.rows):
        prior = _category_of(row)
        session.add(
            MergeRow(
                merge_id=record.id,
                row_root=row_roots[row.id],
                position=position,
                bank_key=keys[row.id],
                amount=_leg_on(row, account.id),
                prior_category_id=prior.id,
            )
        )
        records.append(
            _move_category(
                session,
                row=row,
                category=clearing,
                token=token,
                action="merge.record",
                audit_extra=extra,
            )
        )
    for amounts in taken:
        if amounts is not None:
            starting_balance.move_stored_sums(
                session, account.id, posted=-amounts[0], pending=-amounts[1]
            )
    session.flush()
    _withdraw_pair_cards(session, plan.rows, token)
    from purser import split_backing  # function-local: it imports this module

    split_backing.after_merge(
        session,
        entries=plan.entries,
        rows=plan.rows,
        keys=[keys[r.id] for r in plan.rows],
        token=token,
        suggestion_id=suggestion_id,
        head_id=heads[0].id,
        merge_id=record.id,
    )
    out = {
        **plan.out,
        "merge_id": str(record.id),
        "created_at": record.created_at,
        "entries": covers(session, record),
        # The rows as they stand now: a posted row's record is its
        # correction's replacement.
        "rows": [
            {**item, "transaction_id": str(rec.id)}
            for item, rec in zip(plan.out["rows"], records, strict=True)
        ],
        "record_ids": [str(r.id) for r in records],
    }
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="merge.create",
        entity_type="merge",
        entity_id=record.id,
        after={
            "account_id": str(account.id),
            "automatic": automatic,
            "converted": converted,
            "suggestion_id": str(suggestion_id) if suggestion_id else None,
            "entries": [{"transaction_id": str(h.id)} for h in heads],
            "split_ids": [str(h.id) for h in heads],
            "row_ids": [str(r.id) for r in records],
            "amount": str(plan.out["amount"]),
            **({"signal": signal} if signal is not None else {}),
        },
    )
    # The upgrade's conversion of historic lines (NIT 6 of the review) emits
    # nothing per line: no burst to admin webhooks; its audit rows and the
    # one ``merges.convert`` audit row of the run record it.
    if not converted:
        events.emit(
            session,
            type_=EVENT_CREATED,
            entity_type="merge",
            entity_id=record.id,
            payload={
                "merge_id": str(record.id),
                "account_id": str(account.id),
                "account": str(account.path),
                "kind": KIND_FEED_ROWS,
                "automatic": automatic,
                "converted": converted,
                "date": plan.out["date"].isoformat() if plan.out["date"] else None,
                "amount": str(plan.out["amount"]),
                "split_ids": [str(h.id) for h in heads],
                "row_ids": [str(r.id) for r in records],
            },
        )
    if len(plan.entries) == 1 and not converted:
        _emit_backing_alias(
            session,
            added=True,
            head=heads[0],
            entry=plan.entries[0],
            rows=records,
            account=account,
            automatic=automatic,
            suggestion_id=suggestion_id,
            reason=None,
        )
    _follow_starting_figures(
        session, {account.id, *(h.split_account_id for h in heads if h.split_account_id)}
    )
    return out


def _emit_backing_alias(
    session: Session,
    *,
    added: bool,
    head: Transaction,
    entry: Any,
    rows: list[Transaction],
    account: Account,
    automatic: bool,
    suggestion_id: uuid.UUID | None,
    reason: str | None,
) -> None:
    """Decision 180's ``transaction.split_backing_added`` / ``_removed`` for
    a one-to-one settlement, beside ``merge.created`` / ``merge.removed``,
    for one release (A11): an admin webhook subscribed to them keeps
    hearing of the line its row settles."""
    from purser import splits

    amount = core.quantize(Decimal(entry.amount))
    line_amount = -amount if isinstance(entry, MergeEntry) else amount
    for row in rows:
        payload: dict[str, Any] = {
            "seq": splits._next_seq(session, head.id),
            "transaction_id": str(head.id),
            "line": f"[{account.path}]",
            "line_amount": str(line_amount),
        }
        if added:
            payload.update(
                {
                    "to_id": str(row.id),
                    "to_status": row.status,
                    "date": row.date.isoformat(),
                    "amount": str(_leg_on(row, account.id)),
                    "automatic": automatic,
                    **({"suggestion_id": str(suggestion_id)} if suggestion_id else {}),
                }
            )
        else:
            payload.update(
                {
                    "from_id": str(row.id),
                    "restored_id": str(row.id),
                    "status": row.status,
                    "reason": reason,
                }
            )
        if added:
            events.emit(
                session,
                type_=splits.EVENT_BACKING_ADDED,
                entity_type="transaction",
                entity_id=head.id,
                payload=payload,
            )
        else:
            events.emit(
                session,
                type_=splits.EVENT_BACKING_REMOVED,
                entity_type="transaction",
                entity_id=head.id,
                payload=payload,
            )


def keep(
    session: Session,
    *,
    entries: list[EntryRef],
    token: ApiToken | None,
    dry_run: bool = False,
    account_ref: str | None = None,
) -> dict[str, Any]:
    """Keep split entries as they are (#1042 A3: "the feed won't send this
    row"): they stop waiting, so the brokerage true-up is free to correct
    them and the account's reconciliation stops listing them. No ledger
    change; Unmerge on the record takes it back. ``account_ref`` names the
    account whose lines are kept when the entries book to several (#1478,
    decision 408), as a merge's does."""
    _require_write(token, "keeping a split entry")
    plan = _plan(
        session,
        refs=entries,
        row_ids=[],
        account_ref=account_ref,
        kind=KIND_KEPT,
        skip_locked=False,
    )
    if dry_run:
        return {"dry_run": True, **plan.out}
    record = Merge(
        kind=KIND_KEPT,
        account_id=plan.account.id,
        created_by=token.id if token else None,
    )
    session.add(record)
    session.flush()
    session.refresh(record, ["created_at"])  # the server default, for the response
    roots = bank_lineage.correction_roots(session, [e.head.id for e in plan.entries])
    for entry in plan.entries:
        session.add(
            MergeEntry(
                merge_id=record.id,
                split_root=roots[entry.head.id],
                position=entry.index,
                amount=entry.leg,
                memo=entry.memo,
            )
        )
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="merge.keep",
        entity_type="merge",
        entity_id=record.id,
        after={
            "account_id": str(plan.account.id),
            "split_ids": [str(e.head.id) for e in plan.entries],
            "amount": str(plan.out["amount"]),
        },
    )
    events.emit(
        session,
        type_=EVENT_CREATED,
        entity_type="merge",
        entity_id=record.id,
        payload={
            "merge_id": str(record.id),
            "account_id": str(plan.account.id),
            "account": str(plan.account.path),
            "kind": KIND_KEPT,
            "automatic": False,
            "converted": False,
            "date": None,
            "amount": str(plan.out["amount"]),
            "split_ids": [str(e.head.id) for e in plan.entries],
            "row_ids": [],
        },
    )
    return {**plan.out, "merge_id": str(record.id), "created_at": record.created_at}


def get_merge(session: Session, merge_id: uuid.UUID) -> Merge:
    found = session.get(Merge, merge_id)
    if found is None:
        raise ledger_service.NotFoundError(f"merge {merge_id} not found")
    return found


def unmerge(
    session: Session,
    *,
    merge_id: uuid.UUID,
    token: ApiToken | None,
    reason: str = REASON_PERSON,
    dry_run: bool = False,
    skip_locked: bool = False,
    remember: bool = True,
) -> dict[str, Any]:
    """Undo a merge exactly (rule 6): each split's legs go back to the
    account, each row gets back the category it had (the uncategorized
    placeholder for its sign when that category is gone), the starting
    balance's stored sums get back what the merge took, and the entries
    wait again. A kept record simply ends. The merge stays on file,
    ``unmerged_at`` set. ``remember`` records a one-to-one pair as rejected,
    so the automatic match never settles it again."""
    _require_write(token, "an unmerge")
    record = get_merge(session, merge_id)
    if record.unmerged_at is not None:
        raise MergeError("this merge was already undone")
    account = _lock_account(session, record.account_id, skip_locked=skip_locked)
    roots = [e.split_root for e in record.entries]
    current = bank_lineage.current_rows(session, roots)
    heads = _load(session, sorted(set(current.values())))
    ledger_service.lock_rows(session, heads, skip_locked=skip_locked)
    heads = _load(session, sorted(set(current.values())))
    rows: list[Transaction] = []
    if record.kind == KIND_FEED_ROWS:
        # A void pending the bank dropped stays as it is: it counts nowhere.
        rows = [r for r in record_rows(session, record) if r.status != core.Status.VOID.value]
        ledger_service.lock_rows(session, rows, skip_locked=skip_locked)
        rows = _load(session, [r.id for r in rows])
    session.refresh(record)
    if record.unmerged_at is not None:
        raise MergeError("this merge was undone meanwhile")
    heads_by_id = {h.id: h for h in heads}
    for root in {e.split_root for e in record.entries}:
        head = heads_by_id.get(current[root])
        if not _is_live_head(session, head):
            raise MergeError(
                f"the split this merge covers ({current[root]}) is no longer live; read it again"
            )
    out = describe(session, record)
    if dry_run:
        return {"dry_run": True, **out}
    restored_heads: list[Transaction] = []
    back: list[Transaction] = []
    if record.kind == KIND_FEED_ROWS:
        clearing = ledger_service.split_clearing_account(session)
        extra = {"merge_id": str(record.id), "reason": reason}
        by_head: dict[uuid.UUID, list[MergeEntry]] = defaultdict(list)
        for entry in record.entries:
            by_head[current[entry.split_root]].append(entry)
        for head_id, its in by_head.items():
            restored_heads.append(
                _repoint_split(
                    session,
                    head=heads_by_id[head_id],
                    moves=[
                        (clearing.id, account.id, core.quantize(Decimal(e.amount)), e.memo)
                        for e in its
                    ],
                    token=token,
                    action="merge.split_entry_back",
                    audit_extra=extra,
                )
            )
        prior = {r.position: r for r in record.rows}
        by_row_root = {r.row_root: r for r in record.rows}
        row_roots = bank_lineage.correction_roots(session, [r.id for r in rows])
        for row in rows:
            held = by_row_root.get(row_roots[row.id])
            category = (
                session.get(Account, held.prior_category_id)
                if held is not None and held.prior_category_id is not None
                else None
            )
            if (
                category is None
                or not category.is_virtual
                or ledger_service.is_system_account(category)
            ):
                from purser.feed.importer import _uncategorized

                category = _uncategorized(session, income=_leg_on(row, account.id) > 0)
            back.append(
                _move_category(
                    session,
                    row=row,
                    category=category,
                    token=token,
                    action="merge.record_back",
                    audit_extra=extra,
                )
            )
        del prior
        from purser import starting_balance

        for entry in record.entries:
            if entry.starting_posted is not None or entry.starting_pending is not None:
                starting_balance.move_stored_sums(
                    session,
                    account.id,
                    posted=Decimal(entry.starting_posted or 0),
                    pending=Decimal(entry.starting_pending or 0),
                )
        out["split_ids"] = [str(h.id) for h in restored_heads]
        out["row_ids"] = [str(r.id) for r in back]
    record.unmerged_at = clock._utc_now()
    record.unmerged_by = token.id if token else None
    record.unmerge_reason = reason
    session.flush()
    if remember and record.kind == KIND_FEED_ROWS:
        from purser import split_backing

        split_backing.remember_unmerge(session, record, token=token, reason=reason)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="merge.remove",
        entity_type="merge",
        entity_id=record.id,
        before={"kind": record.kind},
        after={
            "reason": reason,
            "split_ids": out.get("split_ids", []),
            "row_ids": out.get("row_ids", []),
        },
    )
    events.emit(
        session,
        type_=EVENT_REMOVED,
        entity_type="merge",
        entity_id=record.id,
        payload={
            "merge_id": str(record.id),
            "account_id": str(account.id),
            "account": str(account.path),
            "kind": record.kind,
            "reason": reason,
            "amount": str(out["amount"]),
            "split_ids": out.get("split_ids", []),
            "row_ids": out.get("row_ids", []),
        },
    )
    if record.kind == KIND_FEED_ROWS:
        if len(record.entries) == 1 and restored_heads:
            _emit_backing_alias(
                session,
                added=False,
                head=restored_heads[0],
                entry=record.entries[0],
                rows=back,
                account=account,
                automatic=record.automatic,
                suggestion_id=record.suggestion_id,
                reason=reason,
            )
        _follow_starting_figures(
            session,
            {account.id, *(h.split_account_id for h in heads if h.split_account_id is not None)},
        )
    out["unmerged"] = True
    return out


def _withdraw_pair_cards(session: Session, rows: list[Transaction], token: ApiToken | None) -> None:
    """A row that became a merge's record pairs with nothing any more:
    withdraw open transfer_pair cards naming it."""
    from purser import splits

    splits._withdraw_pair_cards(session, rows, token)


# ---------------------------------------------------------------------------
# Lifecycle guards (A8)
# ---------------------------------------------------------------------------

UNMERGE_REMEDY = "unmerge it first (DELETE /merges/{merge_id}, or unmerge with merge_id {merge_id})"


def merges_of_split(session: Session, tx: Transaction) -> list[Merge]:
    """The live feed-row merges that settle a line of split ``tx``."""
    if tx.split_account_id is None:
        return []
    root = bank_lineage.correction_roots(session, [tx.id])[tx.id]
    return [m for _, m in live_entries(session, [root]).get(root, []) if m.kind == KIND_FEED_ROWS]


def kept_of_split(session: Session, tx: Transaction) -> list[Merge]:
    if tx.split_account_id is None:
        return []
    root = bank_lineage.correction_roots(session, [tx.id])[tx.id]
    return [m for _, m in live_entries(session, [root]).get(root, []) if m.kind == KIND_KEPT]


def refusal_for(session: Session, tx: Transaction, what: str) -> str | None:
    """Why ``what`` (an un-split, a lines-changing re-split, a void, a
    recategorization) is refused on ``tx`` while a merge holds it: a merged
    split or a merge's record row. None when nothing holds it."""
    held = merges_of_split(session, tx)
    if held:
        merge_id = held[0].id
        return (
            f"a line of this split is in a merge ({merge_id}), so {what} is refused: "
            + UNMERGE_REMEDY.format(merge_id=merge_id)
        )
    if tx.split_account_id is None and ledger_service.has_clearing_leg(tx.postings):
        found = merge_of_rows(session, [tx.id]).get(tx.id)
        record_id = str(found.id) if found is not None else "?"
        return (
            f"this row is the record of a merge ({record_id}) of split entries, so {what} is "
            "refused: " + UNMERGE_REMEDY.format(merge_id=record_id)
        )
    return None


def refuse(session: Session, tx: Transaction, what: str) -> None:
    refusal = refusal_for(session, tx, what)
    if refusal is not None:
        raise MergeError(refusal)


# ---------------------------------------------------------------------------
# Pending records (A4) and purges (A8)
# ---------------------------------------------------------------------------


def carry_pending_records(session: Session, *, account_ids: list[uuid.UUID]) -> dict[str, int]:
    """A4: a pending record row the bank has since posted or dropped. Run on
    every sync after the pending reconciliation: for each live merge on
    these accounts whose row is now a void pending, its posted successor
    takes its place when it carries the same amount (its category leg moved
    to ``equity.split_clearing`` the same way); otherwise — another amount,
    or no successor (the pending vanished) — the merge is undone, the
    entries wait again, and Needs attention says so."""
    stats = {"merges_carried": 0, "merges_undone": 0}
    if not account_ids:
        return stats
    clearing = ledger_service.split_clearing_account(session)
    live = list(
        session.execute(
            select(Merge)
            .options(selectinload(Merge.rows), selectinload(Merge.entries))
            .where(
                Merge.account_id.in_(account_ids),
                Merge.kind == KIND_FEED_ROWS,
                Merge.unmerged_at.is_(None),
            )
            .order_by(Merge.created_at, Merge.id)
        ).scalars()
    )
    locked: set[uuid.UUID] = set()
    for record in live:
        changed = False
        broken = False
        for held in record.rows:
            if held.row_root is None:
                continue
            # The row as the merge holds it: the root, or the head of its
            # correction chain.
            head_id = correction_heads(session, [held.row_root])[held.row_root]
            row = session.get(Transaction, head_id)
            if row is None or row.status != core.Status.VOID.value:
                continue
            if record.account_id not in locked:
                # A10: the account before any row (the successor's category
                # move below, or the unmerge), as every other merge writer;
                # only once there is something to change.
                _lock_account(session, record.account_id, skip_locked=False)
                locked.add(record.account_id)
            successor = session.get(Transaction, row.superseded_by) if row.superseded_by else None
            if successor is None or successor.status not in matching.MATCHABLE_STATUSES:
                broken = True
                continue
            # A void pending's posted successor: the same amount carries.
            successor = _load(session, [successor.id])[0]
            destination = session.get(Account, record.account_id)
            if (
                destination is None
                or successor.split_account_id is not None
                or _leg_on(successor, record.account_id) != core.quantize(Decimal(held.amount))
                or row_refusal(session, successor, destination) is not None
            ):
                broken = True
                continue
            prior = _category_of(successor)
            carried = _move_category(
                session,
                row=successor,
                category=clearing,
                token=None,
                action="merge.record",
                audit_extra={"merge_id": str(record.id), "pending_id": str(row.id)},
            )
            held.row_root = bank_lineage.correction_roots(session, [carried.id])[carried.id]
            held.prior_category_id = prior.id
            held.bank_key = bank_keys(session, [carried.id])[carried.id]
            changed = True
        if broken:
            # Any row of the record that is no longer the money: give the
            # carried rows back first (so the unmerge reads one state).
            session.flush()
            _unmerge_broken(session, record)
            stats["merges_undone"] += 1
        elif changed:
            session.flush()
            stats["merges_carried"] += 1
    return stats


def _unmerge_broken(session: Session, record: Merge) -> None:
    """Undo a merge one of whose pending rows vanished or posted for another
    amount: the live rows get their categories back, the splits their legs,
    the stored sums their amounts; the void pending stays void."""
    unmerge(
        session,
        merge_id=record.id,
        token=None,
        reason=REASON_PENDING_CHANGED,
        skip_locked=False,
        remember=False,
    )


def unmerge_for_purge(
    session: Session, *, account_ids: set[uuid.UUID], row_ids: set[uuid.UUID] | None = None
) -> int:
    """A8: an account or feed purge unmerges first — every live merge on the
    accounts (or, given ``row_ids``, whose record rows are among them), and
    every merge whose split lives on one of the accounts — so the bank line
    and the split entries survive the delete. A purge and replay re-merges
    by bank identity (``remerge_after_replay``)."""
    if not account_ids:
        return 0
    undone = 0
    for record in list(
        session.execute(
            select(Merge)
            .options(selectinload(Merge.rows), selectinload(Merge.entries))
            .where(Merge.unmerged_at.is_(None))
            .order_by(Merge.created_at, Merge.id)
        ).scalars()
    ):
        on_account = record.account_id in account_ids
        if row_ids is not None and on_account:
            rows = {r.id for r in record_rows(session, record)}
            roots = {r.row_root for r in record.rows}
            on_account = bool((rows | roots) & row_ids) or record.kind == KIND_KEPT
        heads = bank_lineage.current_rows(session, [e.split_root for e in record.entries])
        split_side = any(
            (h := session.get(Transaction, head_id)) is not None
            and h.split_account_id in account_ids
            for head_id in heads.values()
        )
        if not on_account and not split_side:
            continue
        unmerge(session, merge_id=record.id, token=None, reason=REASON_PURGE, remember=False)
        undone += 1
    return undone


def remerge_after_replay(session: Session, *, account_ids: list[uuid.UUID]) -> int:
    """A8: after a purge and a replay of these accounts, every merge a purge
    undid is made again when all of its rows are back by bank identity and
    its entries still wait. Returns how many it re-made."""
    remade = 0
    for record in list(
        session.execute(
            select(Merge)
            .options(selectinload(Merge.rows), selectinload(Merge.entries))
            .where(
                Merge.account_id.in_(account_ids),
                Merge.kind == KIND_FEED_ROWS,
                Merge.unmerge_reason == REASON_PURGE,
            )
            .order_by(Merge.created_at, Merge.id)
        ).scalars()
    ):
        if _remade(session, record):
            continue
        rows = _rows_by_keys(session, record.account_id, [r.bank_key for r in record.rows])
        if rows is None:
            continue
        current = bank_lineage.current_rows(session, [e.split_root for e in record.entries])
        refs = [
            EntryRef(transaction_id=current[e.split_root], line=e.position + 1)
            for e in record.entries
        ]
        try:
            with session.begin_nested():
                made = merge(
                    session,
                    entries=refs,
                    row_ids=[r.id for r in rows],
                    token=None,
                    account_ref=str(record.account_id),
                    automatic=record.automatic,
                    converted=record.converted,
                    suggestion_id=record.suggestion_id,
                )
        except (LedgerError, ledger_service.RowBusy) as exc:
            log.info("merge not re-made after replay", merge_id=str(record.id), reason=str(exc))
            continue
        record.unmerge_reason = f"{REASON_PURGE}:remade:{made['merge_id']}"
        session.flush()
        remade += 1
    return remade


def _remade(session: Session, record: Merge) -> bool:
    return (record.unmerge_reason or "").startswith(f"{REASON_PURGE}:remade:")


def _rows_by_keys(
    session: Session, account_id: uuid.UUID, keys: list[str]
) -> list[Transaction] | None:
    hashes = [k[2:] for k in keys if k.startswith("h:")]
    if len(hashes) != len(keys):
        return None
    found = list(
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(Transaction.content_hash.in_(hashes), Posting.account_id == account_id)
        ).scalars()
    )
    if len(found) != len(keys):
        return None
    current = bank_lineage.current_rows(session, [t.id for t in found])
    return _load(session, set(current.values()))


# ---------------------------------------------------------------------------
# Needs attention and the account's reconciliation (rules 4 and 5, A3, A4;
# decisions 227 and 228)
# ---------------------------------------------------------------------------


def unconfirmed_rows(session: Session, account: Account, since: date) -> list[Transaction]:
    """The account's bank rows that could still settle a split entry: live
    single bank rows dated on or after ``since`` that no merge, match,
    transfer or void holds (``row_refusal``)."""
    candidates = _load(
        session,
        session.execute(
            select(Transaction.id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status.in_(matching.MATCHABLE_STATUSES),
                Transaction.superseded_by.is_(None),
                Transaction.split_account_id.is_(None),
                Transaction.date >= since,
                bank_lineage.chain_head_clause(),
                ~voids.voided_clause(),
            )
            .distinct()
        ).scalars(),
    )
    from purser import transfers

    out = []
    for row in candidates:
        if transfers.is_transfer(row):
            continue
        if row_refusal(session, row, account) is None:
            out.append(row)
    return out


def in_row_window(entry_date: date, row_date: date) -> bool:
    """Whether a bank row dated ``row_date`` is inside the one-to-one window
    of an entry dated ``entry_date``: from ``ROW_WINDOW_BEFORE_DAYS`` before
    the split to ``ROW_WINDOW_AFTER_DAYS`` after it, the sense
    ``split_backing.eligible_rows`` reads them in."""
    return (
        entry_date - timedelta(days=ROW_WINDOW_BEFORE_DAYS)
        <= row_date
        <= entry_date + timedelta(days=ROW_WINDOW_AFTER_DAYS)
    )


@dataclass(frozen=True)
class Combination:
    """One unconfirmed bank row and the waiting entries of its account whose
    legs sum exactly to its leg there (decision 227)."""

    row: Transaction
    entries: tuple[Entry, ...]  # by date, then (transaction id, line)

    @property
    def total(self) -> Decimal:
        return core.quantize(sum((e.leg for e in self.entries), Decimal(0)))

    @property
    def same_payee(self) -> bool:
        """Every entry's split names one payee (and names one at all)."""
        payees = {e.head.payee_id for e in self.entries}
        return len(payees) == 1 and None not in payees


def supported_combinations(
    account_id: uuid.UUID, entries: list[Entry], rows: list[Transaction]
) -> tuple[list[Combination], set[tuple[uuid.UUID, int]]]:
    """The merges of several entries the evidence supports (decision 227),
    one at the most per row of ``rows``, in their order: **two or more** of
    ``entries`` (waiting entries of the account), each in the row's
    direction and dated so that the row is inside its one-to-one window
    (``in_row_window``), whose legs sum **exactly** to the row's leg on the
    account. One entry that fits a row alone is no combination: that is the
    one-to-one match's (``split_backing``).

    When several subsets fit a row, the one with the fewest distinct splits
    (the lines of one split belong together), then the smallest total of
    days between each entry and the row, then the lowest sorted
    (transaction id, line) keys: the same answer on every read.

    Bounded: a row is read against at most ``COMBINATION_CANDIDATES``
    entries, the nearest in date first (then by key), and a combination
    holds at most ``COMBINATION_MAX_ENTRIES`` of them. Each row is read on
    its own, so an entry can stand in two rows' combinations; merging one
    takes it out of the other at the next read.

    Also returns the keys of every entry that is in any subset that fits
    any row, chosen or not: such an entry has a plausible counterpart
    (decision 228). Nothing here writes: a combination is merged only by a
    person's or an agent's ``merge``."""
    chosen: list[Combination] = []
    fitting: set[tuple[uuid.UUID, int]] = set()
    for row in rows:
        leg = _leg_on(row, account_id)
        away = {e.key: abs((e.head.date - row.date).days) for e in entries}
        near = sorted(
            (
                e
                for e in entries
                # Of the row's sign and smaller than it: every entry of a
                # subset of two or more is.
                if e.leg != 0
                and (e.leg > 0) == (leg > 0)
                and abs(e.leg) < abs(leg)
                and in_row_window(e.head.date, row.date)
            ),
            key=lambda e: (away[e.key], e.key),
        )[:COMBINATION_CANDIDATES]
        best: tuple[tuple[int, int, list[tuple[uuid.UUID, int]]], tuple[Entry, ...]] | None = None
        for size in range(2, min(len(near), COMBINATION_MAX_ENTRIES) + 1):
            for subset in itertools.combinations(near, size):
                if sum((e.leg for e in subset), Decimal(0)) != leg:
                    continue
                fitting.update(e.key for e in subset)
                rank = (
                    len({e.head.id for e in subset}),
                    sum(away[e.key] for e in subset),
                    sorted(e.key for e in subset),
                )
                if best is None or rank < best[0]:
                    best = (rank, subset)
        if best is not None:
            chosen.append(
                Combination(row, tuple(sorted(best[1], key=lambda e: (e.head.date, e.key))))
            )
    return chosen, fitting


def _row_out(row: Transaction, leg: Decimal) -> dict[str, Any]:
    return {
        "transaction_id": str(row.id),
        "date": row.date,
        "amount": leg,
        "status": row.status,
        "description": row.description,
    }


def _entry_out(entry: Entry) -> dict[str, Any]:
    return {
        "transaction_id": str(entry.head.id),
        "line": entry.line,
        "date": entry.date,
        "payee": entry.head.payee.name if entry.head.payee else None,
        "amount": entry.leg,
        "memo": entry.memo,
    }


def attention_items(
    session: Session,
    *,
    account_id: uuid.UUID | None = None,
    today: date | None = None,
    everything: bool = False,
) -> list[dict[str, Any]]:
    """The split entries still waiting, one item per destination account.

    Needs attention (the default) lists an account only for a merge the
    evidence supports (decision 227): its **combinations**
    (``supported_combinations``, read without the entries and rows an open
    one-to-one card offers: those are the card's), and the merges a
    pending's change undid in the last week (A4). An account whose entries
    and rows form no combination is not listed.

    ``everything`` lists every account with a waiting entry (the register's
    own list, ``GET /merges``), for a merge a person makes by hand.

    Either way an item carries every waiting entry of the account, every
    unconfirmed row that could settle one (of the entries' sign, or a
    combination's, from ``ROW_WINDOW_BEFORE_DAYS`` before the oldest
    entry), the combinations
    with their evidence (the row; each entry with its days from the row;
    ``total``, the entries' sum; ``difference``, the row less the total,
    zero by construction; ``same_payee``, every entry's split names one
    payee) and ``reconcile_count``: how many entries are **historical with
    no counterpart** (decision 228; ``no_counterpart`` on each) — dated more
    than ``ROW_WINDOW_AFTER_DAYS`` days before ``today`` (the row window
    closed), with no unconfirmed row that fits alone (the entry's leg
    exactly, inside its window), no fitting combination and no open
    one-to-one card. Those are the account reconciliation's, with Keep,
    and never Needs attention's."""
    from purser import split_backing

    today = today or clock.ledger_today()
    entries = waiting_entries(session, account_ids=[account_id] if account_id else None)
    by_account: dict[uuid.UUID, list[Entry]] = defaultdict(list)
    for entry in entries:
        by_account[entry.account.id].append(entry)
    offered_rows: set[uuid.UUID] = set()
    offered_entries: set[tuple[uuid.UUID, int]] = set()
    if entries:
        offered_rows, offered_entries = split_backing.offered(session)
    historical_before = today - timedelta(days=ROW_WINDOW_AFTER_DAYS)
    undone_since = clock.ledger_now() - timedelta(days=7)
    undone = list(
        session.execute(
            select(Merge).where(
                Merge.unmerge_reason == REASON_PENDING_CHANGED,
                Merge.unmerged_at >= undone_since,
                *([Merge.account_id == account_id] if account_id else []),
            )
        ).scalars()
    )
    accounts = set(by_account) | {m.account_id for m in undone}
    items = []
    for acct_id in sorted(accounts, key=str):
        account = session.get(Account, acct_id)
        if account is None:
            continue
        waiting = by_account.get(acct_id, [])
        rows: list[Transaction] = []
        if waiting:
            since = min(e.head.date for e in waiting) - timedelta(days=ROW_WINDOW_BEFORE_DAYS)
            rows = unconfirmed_rows(session, account, since)
        combinations, fitting = supported_combinations(
            account.id,
            [e for e in waiting if e.key not in offered_entries],
            [r for r in rows if r.id not in offered_rows],
        )
        recent_undone = [m for m in undone if m.account_id == acct_id]
        if not everything and not combinations and not recent_undone:
            continue
        legs = {r.id: _leg_on(r, account.id) for r in rows}
        # Historical with no counterpart (decision 228): the row window
        # closed and nothing unconfirmed fits, alone or combined.
        no_counterpart = {
            e.key
            for e in waiting
            if e.head.date < historical_before
            and e.key not in offered_entries
            and e.key not in fitting
            and not any(legs[r.id] == e.leg and in_row_window(e.head.date, r.date) for r in rows)
        }
        # The rows a person may merge by hand: those in any waiting direction,
        # and every combination's row (the review opens on it).
        directions = {e.leg > 0 for e in waiting}
        combined = {c.row.id for c in combinations}
        items.append(
            {
                "account_id": str(account.id),
                "account": str(account.path),
                "account_name": account.name,
                "entries": [
                    {
                        **_entry_out(e),
                        "waiting_days": (today - e.head.date).days,
                        "no_counterpart": e.key in no_counterpart,
                    }
                    for e in waiting
                ],
                "rows": [
                    _row_out(r, legs[r.id])
                    for r in rows
                    if (legs[r.id] > 0) in directions or r.id in combined
                ],
                "combinations": [
                    {
                        "row": _row_out(c.row, legs[c.row.id]),
                        "entries": [
                            {**_entry_out(e), "days_from_row": (e.head.date - c.row.date).days}
                            for e in c.entries
                        ],
                        "total": c.total,
                        "difference": core.quantize(legs[c.row.id] - c.total),
                        "same_payee": c.same_payee,
                    }
                    for c in combinations
                ],
                "undone": [
                    {"merge_id": str(m.id), "at": m.unmerged_at, "reason": m.unmerge_reason}
                    for m in recent_undone
                ],
                "reconcile_count": len(no_counterpart),
                "oldest": min((e.head.date for e in waiting), default=None),
            }
        )
    return items


def lines_without_counterpart(session: Session, head: Transaction) -> set[int]:
    """The lines of split ``head`` (counting from 1) that are waiting
    entries historical with no counterpart (decision 228), as their
    account's list reads them (``attention_items``)."""
    if not _written_split(head) or head.date >= clock.ledger_today() - timedelta(
        days=ROW_WINDOW_AFTER_DAYS
    ):
        return set()
    accounts = {
        e.account.id
        for e in split_entries(session, head)
        if e.merge_kind is None and not e.legacy and feed_connected(e.account)
    }
    return {
        e["line"]
        for account_id in sorted(accounts, key=str)
        for item in attention_items(session, account_id=account_id, everything=True)
        for e in item["entries"]
        if e["transaction_id"] == str(head.id) and e["no_counterpart"]
    }


def attention_count(session: Session, *, account_id: uuid.UUID | None = None) -> int:
    """How many accounts Needs attention lists (``attention_items``): those
    with a supported combination or a merge a pending's change undid in the
    last week. One query when no split entry of a person or an agent sits
    on a bank-connected account at all (Needs attention's count runs on
    every page, #750); the whole reading otherwise."""
    entry = aliased(Transaction)
    destination = aliased(Account)
    leg = aliased(Posting)
    any_entry = (
        select(leg.id)
        .join(entry, entry.id == leg.transaction_id)
        .join(destination, destination.id == leg.account_id)
        .where(
            entry.split_account_id.is_not(None),
            leg.account_id != entry.split_account_id,
            entry.status.in_(matching.MATCHABLE_STATUSES),
            entry.superseded_by.is_(None),
            _written_split_clause(entry),
            destination.is_virtual.is_(False),
            destination.connection_id.is_not(None),
            destination.closed_at.is_(None),
            *([leg.account_id == account_id] if account_id is not None else []),
        )
    )
    recent_undone = select(Merge.id).where(
        Merge.unmerge_reason == REASON_PENDING_CHANGED,
        Merge.unmerged_at >= clock.ledger_now() - timedelta(days=7),
        *([Merge.account_id == account_id] if account_id is not None else []),
    )
    if not session.execute(
        select(exists(any_entry.limit(1)) | exists(recent_undone.limit(1)))
    ).scalar():
        return 0
    return len(attention_items(session, account_id=account_id))


# ---------------------------------------------------------------------------
# The upgrade: split backing (decisions 118/180) becomes merges (A9)
# ---------------------------------------------------------------------------


@dataclass
class ConversionReport:
    """What the conversion did, or (``dry_run``) would do."""

    lines: int = 0
    converted: int = 0
    rows: int = 0
    # Lines it could not convert, marked Kept (decision 221), with why.
    kept: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "backed_lines": self.lines,
            "converted": self.converted,
            "rows": self.rows,
            "kept": self.kept,
        }


def _legacy_heads() -> Any:
    """The live split heads with a bank row still voided into them the old
    way (``splits.current_backers``' test: a match's settled expected is not
    one). A converted row's original points at its clone instead."""
    from purser import transfers

    return (
        select(Transaction.superseded_by)
        .where(
            Transaction.status == core.Status.VOID.value,
            Transaction.superseded_by.in_(select(Transaction.id).where(_live_split_heads())),
            transfers.linked_original_clause(),
        )
        .distinct()
    )


def legacy_lines_exist(session: Session) -> bool:
    """Whether any split line is still settled the old way: one query."""
    return bool(session.execute(select(exists(_legacy_heads().limit(1)))).scalar())


def legacy_backed(session: Session) -> list[tuple[Transaction, dict[str, Any], list[Transaction]]]:
    """Every backed ``[Account]`` line of a live split head in the old model
    (decision 118: bank rows voided into the split, ``superseded_by`` it):
    (split head, its line, its backing rows)."""
    from purser import splits

    heads = _load(session, session.execute(_legacy_heads()).scalars())
    out = []
    for head in heads:
        backers = {b.id: b for b in splits.current_backers(session, head)}
        if not backers:
            continue
        for line in splits.describe_lines(session, head):
            ids = [i for i in line.get("legacy_backing_ids", []) if i in backers]
            # A line the last pass marked Kept is held by its kept merge.
            if line["kind"] == "account" and ids and line.get("merge_id") is None:
                out.append((head, line, [backers[i] for i in ids]))
    return out


def _conversion_refusal(
    session: Session, head: Transaction, line: dict[str, Any], rows: list[Transaction]
) -> str | None:
    account = session.get(Account, uuid.UUID(str(line["account_id"])))
    if account is None:
        return "the line's account is gone"
    if account.closed_at is not None:
        return "closed_account"
    own = session.get(Account, head.split_account_id) if head.split_account_id else None
    if own is not None and own.closed_at is not None:
        return "closed_account"
    for row in rows:
        if row.status != core.Status.VOID.value or row.superseded_by != head.id:
            return "backing_changed"
    return None


def convert_backing(session: Session, *, dry_run: bool = False) -> ConversionReport:
    """A9, and the last pass of decision 221: every backed line becomes a
    merge with the same balances and the same income and spending; only the
    destination's daily history moves to the bank's dates (a line whose
    dates straddle a reconciliation converts too: nothing about a
    reconciliation is protected). Per line: the backing rows come back
    exactly (``splits.detach_rows``' own restore, with their prior status
    and hash), then the line merges with them. A line it cannot convert —
    its account or the split's closed, its rows no longer what backs it, an
    error — is marked Kept (decision 185's Keep: no ledger change, balances
    exact) and reported with why, so no line is left in the old shape.
    Never raises: each line in its own savepoint."""
    report = ConversionReport()
    found = legacy_backed(session)
    report.lines = len(found)
    if dry_run:
        _convert_lines(session, found, report, dry_run=True)
        return report
    # One running-balance recompute for the batch, not one per line's
    # savepoint (the review's SHOULD 3b: per-line recomputes from the
    # earliest line's date made the conversion quadratic).
    with balances.defer_recompute(session):
        _convert_lines(session, found, report, dry_run=False)
    return report


def _convert_lines(
    session: Session,
    found: list[tuple[Transaction, dict[str, Any], list[Transaction]]],
    report: ConversionReport,
    *,
    dry_run: bool,
) -> None:
    from purser import split_backing, splits

    for head, line, rows in found:
        why = _conversion_refusal(session, head, line, rows)
        if why is not None:
            _keep_left(session, head, line, why, report, dry_run=dry_run)
            continue
        if dry_run:
            report.converted += 1
            report.rows += len(rows)
            continue
        try:
            with session.begin_nested():
                current = session.get(Transaction, head.id)
                assert current is not None
                clones = splits.detach_rows(
                    session,
                    head=current,
                    rows=rows,
                    token=None,
                    reason="upgrade",
                    emit=False,
                )
                live = _load(session, [current.id])[0]
                entry = next(
                    (
                        e
                        for e in split_entries(session, live)
                        if e.account.id == uuid.UUID(str(line["account_id"]))
                        and _same(e.amount, line["amount"])
                        and not e.settled
                    ),
                    None,
                )
                if entry is None:
                    raise MergeError("the line is gone")
                made = merge(
                    session,
                    entries=[EntryRef(transaction_id=live.id, line=entry.line)],
                    row_ids=[c.id for c in clones],
                    token=None,
                    account_ref=str(entry.account.id),
                    converted=True,
                    automatic=split_backing.was_automatic(session, live, line, rows),
                )
                split_backing.convert_card(session, live, line, rows, uuid.UUID(made["merge_id"]))
        except Exception as exc:
            log.warning("backed line not converted", split_id=str(head.id), error=str(exc))
            _keep_left(session, head, line, f"error: {exc}", report, dry_run=False)
            continue
        report.converted += 1
        report.rows += len(rows)


def _keep_left(
    session: Session,
    head: Transaction,
    line: dict[str, Any],
    why: str,
    report: ConversionReport,
    *,
    dry_run: bool,
) -> None:
    """Mark a backed line the last pass cannot convert Kept (decision 221):
    a kept merge of its split entry, written as the conversion writes, by
    the system and with no event. The ledger does not change: its bank rows
    stay voided into the split and the line counts where it always did. A
    closed account takes this record (it writes no posting)."""
    found = {"split_id": str(head.id), "line": line["target"], "reason": why}
    if dry_run:
        report.kept.append(found)
        return
    with session.begin_nested():
        current = _load(session, [head.id])[0]
        entry = next(
            (
                e
                for e in split_entries(session, current)
                # The backed line itself, not an equal unbacked one beside it.
                if e.legacy
                and e.account.id == uuid.UUID(str(line["account_id"]))
                and _same(e.amount, line["amount"])
                and e.merge_id is None
            ),
            None,
        )
        if entry is None:
            log.warning("backed split line to keep not found; left as it is", **found)
            return
        report.kept.append(found)
        record_legacy_keep(session, entry, actor_token_id=None, reason=f"upgrade: {why}")


def record_legacy_keep(
    session: Session, entry: Entry, *, actor_token_id: uuid.UUID | None, reason: str
) -> None:
    """Record an existing legacy settlement kept during conversion or restored by undo."""
    record = Merge(kind=KIND_KEPT, account_id=entry.account.id, created_by=actor_token_id)
    session.add(record)
    session.flush()
    session.add(
        MergeEntry(
            merge_id=record.id,
            split_root=entry.root,
            position=entry.index,
            amount=entry.leg,
            memo=entry.memo,
        )
    )
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="merge.keep",
        entity_type="merge",
        entity_id=record.id,
        after={
            "account_id": str(entry.account.id),
            "split_ids": [str(entry.head.id)],
            "amount": str(entry.leg),
            "reason": reason,
        },
    )


# Serializes the conversion across processes (serve and worker start
# together in the split topology): the second one skips it.
CONVERT_LOCK_KEY = 0x7075727365720002  # ASCII "purser", then 0x0002


def convert_pending() -> ConversionReport | None:
    """The upgrade's conversion (A9) as the last pass of decision 221, run at
    every start after the migrations (``purser serve`` / ``purser worker``):
    it converts every backed line it can and marks the rest Kept, so after
    one start no line is left in the old shape. Migration 0089 only adds the schema
    (the review's SHOULD 3a: a migration that ran the live models would
    break once a later migration changes a table they map), so the backed
    lines convert here, with the models the running code has. Idempotent:
    a database without lines in the old model costs one query; one with
    kept lines (whose rows stay folded) reads and describes their splits at
    each start and finds nothing to do. A line that does not convert is
    marked Kept and logged; a failure of the whole pass
    rolls back and leaves every line as it was (settled, never waiting) for
    the next start. Returns the report, or None when nothing ran."""
    from purser.db import get_sessionmaker

    try:
        with get_sessionmaker()() as session:
            if not legacy_lines_exist(session):
                return None
            locked = session.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": CONVERT_LOCK_KEY}
            ).scalar_one()
            if not locked:
                return None
            report = convert_backing(session)
            if report.converted or report.kept:
                audit.record(
                    session,
                    actor_token_id=None,
                    action="merges.convert",
                    entity_type="merge",
                    after={
                        "converted": report.converted,
                        "rows": report.rows,
                        "kept": len(report.kept),
                    },
                )
            session.commit()
    except Exception:
        log.exception("split backing conversion failed; every line stays settled the old way")
        return None
    if report.converted:
        log.info("split backing converted to merges", **report.as_dict())
    for line in report.kept:
        log.warning("backed split line kept as it is (not convertible)", **line)
    return report


def preflight(session: Session, *, upgrade: Callable[[Any], None] | None = None) -> dict[str, Any]:
    """What the upgrade's conversion does to this database's backed split
    lines, or (already upgraded) what it left. Run with the new image on a
    database not yet upgraded, ``upgrade`` (the CLI's: every migration to
    head inside this session's transaction) brings the schema up, the
    conversion runs for real and the caller rolls everything back, so the
    report is exactly what the first start will do; on an upgraded database
    it reports (and converts, rolled back) the lines still in the old
    model. Never commits."""
    from purser.models import Suggestion

    version = session.execute(select(func.max(_alembic_version()))).scalar()
    upgraded = version is not None and str(version) >= "0089"
    cards = dict(
        session.execute(
            select(Suggestion.status, func.count())
            .where(Suggestion.kind == "split_backing")
            .group_by(Suggestion.status)
        ).all()
    )
    automatic = session.execute(
        select(func.count()).where(
            Suggestion.kind == "split_backing",
            Suggestion.source == "automatic",
            Suggestion.status == "accepted",
        )
    ).scalar_one()
    pending = session.execute(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.status == core.Status.VOID.value,
            Transaction.superseded_by.in_(select(Transaction.id).where(_live_split_heads())),
            Transaction.content_hash.is_not(None),
            Transaction.origin == core.Origin.IMPORT.value,
        )
    ).scalar_one()
    if not upgraded:
        if upgrade is None:
            raise MergeError("the database is not upgraded; run the preflight from the CLI")
        upgrade(session.connection())
        session.expire_all()
    report = convert_backing(session)
    return {
        "database_version": str(version) if version is not None else None,
        "upgraded": upgraded,
        "split_backing_cards": {str(k): int(v) for k, v in cards.items()},
        "automatic_attaches": int(automatic),
        "bank_rows_merged_into_splits": int(pending),
        **report.as_dict(),
    }


def _alembic_version() -> Any:
    from sqlalchemy import column, table

    return table("alembic_version", column("version_num")).c.version_num
