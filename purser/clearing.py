"""Read the bank evidence on each side of a register row (#1247, #1248)."""

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from typing import Any, Literal

from sqlalchemy import ColumnElement, Select, and_, delete, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased, load_only, selectinload
from sqlalchemy.sql.selectable import CTE

from purser import hand_entries, lineage, voids
from purser.core.ledger import Status
from purser.db import id_in
from purser.models import (
    Account,
    AccountReconciliation,
    ApiToken,
    AuditLog,
    BrokerageTrueUp,
    ClearedMark,
    Event,
    Posting,
    RawFetch,
    Transaction,
)

ClearingStatus = Literal["cleared", "pending", "not_cleared"]
SideKey = tuple[uuid.UUID, uuid.UUID]
COUNTED = ("posted", "pending")

# These queries do not need descriptions, notes or payees. The long-history
# read also leaves obvious posted feed rows in SQL.
_POSTINGS = (
    selectinload(Transaction.postings)
    .load_only(Posting.id, Posting.transaction_id, Posting.account_id, Posting.amount)
    .selectinload(Posting.account)
)
_LEDGER_FIELDS = load_only(
    Transaction.id,
    Transaction.stable_id,
    Transaction.status,
    Transaction.date,
    Transaction.origin,
    Transaction.source_fetch_id,
    Transaction.content_hash,
    Transaction.created_at,
    Transaction.entered_on,
    Transaction.schedule_id,
    Transaction.reopened_from_id,
    Transaction.split_account_id,
    Transaction.superseded_by,
    Transaction.is_reversal,
)


@dataclass(frozen=True)
class ClearingMark:
    status: ClearingStatus
    date: date
    # A person's, an agent's or a reconcile's mark, not the bank's (#1455).
    marked: bool = False


@dataclass(frozen=True)
class Side:
    mark: ClearingMark
    amount: Decimal

    def in_not_cleared(self, basis: str) -> bool:
        return self.mark.status == "not_cleared" or (
            self.mark.status == "pending" and basis == "posted_only"
        )


def synced_account(account: Account) -> bool:
    from purser.feed.drift import checked_type

    return (
        not account.is_virtual
        and account.closed_at is None
        and account.connection_id is not None
        and account.external_id is not None
        and checked_type(account.type, feed_balance_is_cash=account.feed_balance_is_cash)
    )


def kept_by_hand(account: Account) -> bool:
    """An open checking, savings, cash or credit-card account no bank feeds.
    The person is the evidence there: a side is cleared when they mark it
    (decision 461)."""
    return account.closed_at is None and _marked_by_hand(account)


def _marked_by_hand(account: Account) -> bool:
    """``kept_by_hand`` whether the account is open or closed."""
    from purser.feed.drift import ELIGIBLE_TYPES

    return (
        not account.is_virtual and account.connection_id is None and account.type in ELIGIBLE_TYPES
    )


def keeps_marks(account: Account) -> bool:
    """Whether the account's sides have clearing marks at all."""
    return synced_account(account) or kept_by_hand(account)


def keeps_marks_clause() -> ColumnElement[bool]:
    """SQL: the accounts whose sides ``clearing_open`` holds, open or closed:
    any with a bank feed, and those ``kept_by_hand``. Migration 0153's
    ``clearing_reopen`` has the same test."""
    from purser.feed.drift import ELIGIBLE_TYPES

    return and_(
        Account.is_virtual.is_(False),
        or_(Account.connection_id.is_not(None), Account.type.in_(sorted(ELIGIBLE_TYPES))),
    )


def _real_ids(row: Transaction) -> set[uuid.UUID]:
    return {p.account_id for p in row.postings if not p.account.is_virtual}


def _file_origin(origin: str, source_fetch_id: uuid.UUID | None) -> bool:
    # A correction can move the hash, so the original need not still hold it.
    return origin == "import" and source_fetch_id is None


def file_history_ids(session: Session, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Find register rows whose first revision was imported from a file."""
    roots = lineage.correction_roots(session, ids)
    if not roots:
        return set()
    file_roots = {
        row_id
        for row_id, origin, source_fetch_id in session.execute(
            select(Transaction.id, Transaction.origin, Transaction.source_fetch_id).where(
                id_in(Transaction.id, set(roots.values()))
            )
        )
        if _file_origin(origin, source_fetch_id)
    }
    return {row_id for row_id, root in roots.items() if root in file_roots}


def _uncleared_in_file(row: Transaction) -> bool:
    """A row its file marked uncleared, still ``expected``, that no bank row
    can come for: Quicken's uncashed check. The copy an undone match leaves
    of one is Purser's own (origin ``system``) and still that check."""
    return (
        row.status == "expected"
        and row.schedule_id is None
        and row.source_fetch_id is None
        and (
            row.origin == "import" or (row.origin == "system" and row.reopened_from_id is not None)
        )
        and all(p.account.is_virtual or p.account.connection_id is None for p in row.postings)
    )


def uncleared_in_file(session: Session, today: date, account: Account | None) -> set[uuid.UUID]:
    """The rows ``_uncleared_in_file`` through today, on ``account`` or, when
    None, on every one ``kept_by_hand``. Read before the statement that needs
    them: as a clause of it, the two lookups per row make the planner read a
    long history row by row."""
    from purser.feed.drift import ELIGIBLE_TYPES

    if account is not None and not kept_by_hand(account):
        return set()
    leg, on = aliased(Posting), aliased(Account)
    legs = (
        select(leg.id)
        .join(on, on.id == leg.account_id)
        .where(leg.transaction_id == Transaction.id, on.is_virtual.is_(False))
        .correlate(Transaction)
    )
    here = legs.where(on.type.in_(sorted(ELIGIBLE_TYPES)), on.closed_at.is_(None))
    if account is not None:
        here = here.where(leg.account_id == account.id)
    return set(
        session.scalars(
            select(Transaction.id).where(
                Transaction.status == "expected",
                or_(
                    Transaction.origin == "import",
                    and_(Transaction.origin == "system", Transaction.reopened_from_id.is_not(None)),
                ),
                Transaction.source_fetch_id.is_(None),
                Transaction.schedule_id.is_(None),
                Transaction.superseded_by.is_(None),
                Transaction.date <= today,
                here.exists(),
                ~legs.where(on.connection_id.is_not(None)).exists(),
            )
        )
    )


def _file_vouches(
    session: Session, sides: Mapping[SideKey, uuid.UUID], rows: Mapping[uuid.UUID, Transaction]
) -> set[SideKey]:
    """Of these sides of file rows on accounts kept by hand, those the file
    says are cleared: it posted the row, with this side. Not what it left
    uncleared, posted in Purser since or not, and not a side a person added
    when they made the row a transfer or a split. Each side comes with the
    file's row: the row itself, or the one linked into this transfer."""
    sides = {side: row_id for side, row_id in sides.items() if rows[side[0]].status in COUNTED}
    if not sides:
        return set()
    # Back through an unlink too, which brings a linked row back as a copy.
    roots = lineage.lineage_roots(session, set(sides.values()))
    first = set(roots.values())
    posted_since = set(
        session.scalars(
            select(Transaction.id).where(id_in(Transaction.id, first), locally_posted_clause())
        )
    )
    in_file = {
        (row_id, account_id)
        for row_id, account_id in session.execute(
            select(Posting.transaction_id, Posting.account_id).where(
                id_in(Posting.transaction_id, first)
            )
        )
    }
    return {
        side
        for side, row_id in sides.items()
        if roots[row_id] not in posted_since and (roots[row_id], side[1]) in in_file
    }


def _rows(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Transaction]:
    if not ids:
        return {}
    return {
        row.id: row
        for row in session.scalars(
            select(Transaction).where(id_in(Transaction.id, ids)).options(_LEDGER_FIELDS, _POSTINGS)
        )
    }


def locally_posted_clause(row: Any = Transaction) -> ColumnElement[bool]:
    """A local Post writes the posted event after the bank row's creation.

    Imported posted rows write it in their creation transaction. Events
    survive audit retention, including the Post of an imported pending.
    """
    return (
        select(Event.id)
        .where(
            Event.entity_type == "transaction",
            Event.entity_id == row.id,
            Event.type == "transaction.posted",
            Event.at > row.created_at,
        )
        .exists()
    )


@cache
def _original() -> Any:
    """One alias for ``_inherited_fetch`` (as ``lineage._correction``)."""
    return aliased(Transaction)


def _inherited_fetch(row: Any = Transaction) -> ColumnElement[bool]:
    """Resurrection moves the identity and carries the same source fetch."""
    original = _original()
    return (
        select(original.id)
        .where(
            original.superseded_by == row.id,
            original.status == "void",
            original.source_fetch_id == row.source_fetch_id,
        )
        .exists()
    )


def _posted_sightings(
    session: Session, rows: list[tuple[Transaction, str | None]]
) -> dict[uuid.UUID, date]:
    """The date the bank first posted each locally posted pending.

    Use recorded transfer evidence first. For the remaining ledger rows,
    the archive keeps the bank's actual status when import skips a duplicate.
    """
    from purser.feed import envelope, providers

    if not rows:
        return {}
    posted = {
        receipt_id: date.fromisoformat(payload["date"])
        for receipt_id, payload in session.execute(
            select(Event.entity_id, Event.payload).where(
                Event.type == "transfer.bank_posted",
                id_in(Event.entity_id, {row.id for row, _ in rows}),
            )
        )
    }
    hashes = {
        identity: row
        for row, identity in rows
        if row.id not in posted and row.source_fetch_id is not None and identity is not None
    }
    if not hashes:
        return posted
    origin_ids = {row.source_fetch_id for row in hashes.values() if row.source_fetch_id is not None}
    origins = {
        raw_id: (connection, at)
        for raw_id, connection, at in session.execute(
            select(RawFetch.id, RawFetch.connection_id, RawFetch.fetched_at).where(
                id_in(RawFetch.id, origin_ids)
            )
        )
    }
    by_connection: dict[uuid.UUID, dict[str, Transaction]] = {}
    for identity, row in hashes.items():
        origin = origins.get(row.source_fetch_id) if row.source_fetch_id is not None else None
        if origin is not None and (connection_id := origin[0]) is not None:
            by_connection.setdefault(connection_id, {})[identity] = row
    for connection_id, wanted in by_connection.items():
        # A row shows in the fetches at or after the one that imported it.
        # Once every row still wanted was imported after the fetch at hand,
        # the fetches before the next of those can show none of them: the
        # scan jumps there instead of decrypting every fetch in between
        # (#1432). The rows found, and where, are the same.
        def imported(row: Transaction) -> datetime:
            assert row.source_fetch_id is not None
            return origins[row.source_fetch_id][1]

        while wanted:
            fetches = session.scalars(
                select(RawFetch)
                .where(
                    RawFetch.connection_id == connection_id,
                    RawFetch.bank_link_check.is_(False),
                    RawFetch.fetched_at >= min(imported(row) for row in wanted.values()),
                )
                .order_by(RawFetch.fetched_at, RawFetch.id)
                .execution_options(yield_per=4)
            )
            jump = False
            try:
                for fetch in fetches:
                    if all(imported(row) > fetch.fetched_at for row in wanted.values()):
                        jump = True
                        break
                    provider = providers.of_fetch(fetch)
                    for account in envelope.load(fetch).get("accounts") or []:
                        if not isinstance(account, dict) or not account.get("transactions"):
                            continue
                        for bank_row, identity in zip(
                            account["transactions"], provider.row_identities(account), strict=True
                        ):
                            source_row = wanted.get(identity)
                            if (
                                source_row is not None
                                and source_row.source_fetch_id is not None
                                and fetch.fetched_at >= imported(source_row)
                                and not bank_row.get("pending")
                            ):
                                posted[source_row.id] = envelope.row_time(bank_row).date()
                                del wanted[identity]
                    if not wanted:
                        break
            finally:
                fetches.close()
            if not jump:
                break
    return posted


def _rows_with_inherited_fetch(session: Session, rows: list[Transaction]) -> set[uuid.UUID]:
    source_ids = {row.id for row in rows if row.source_fetch_id is not None}
    if not source_ids:
        return set()
    return set(
        session.scalars(
            select(Transaction.id).where(id_in(Transaction.id, source_ids), _inherited_fetch())
        )
    )


def bank_marks(session: Session, rows: list[Transaction]) -> dict[SideKey, ClearingMark]:
    """Read the closest bank sighting of each side, including linked originals."""
    marks, _ = _bank_evidence(session, rows)
    return marks


def transfer_receipt_sides(heads: Select[uuid.UUID]) -> CTE:
    """Prove bank evidence for candidate transfer sides without loading their history.

    Follow the transfer's corrections to its linked bank originals. A bank
    row corrected once or converted to a transfer still speaks for its
    original account. Leave less direct provenance to the full evidence read.
    Both pending and posted bank evidence keep an overdue reminder quiet.
    """
    from purser import transfers

    owner, reversal = aliased(Transaction), aliased(Transaction)
    owners = (
        select(
            Transaction.id.label("head_id"),
            Transaction.id.label("owner_id"),
            literal(0).label("depth"),
        )
        .where(Transaction.id.in_(heads))
        .cte("transfer_receipt_owners", recursive=True)
    )
    owners = owners.union_all(
        select(owners.c.head_id, reversal.reverses_id, owners.c.depth + 1)
        .join(owner, owner.id == owners.c.owner_id)
        .join(reversal, reversal.id == owner.reverses_id)
        .where(reversal.reverses_id.is_not(None), owners.c.depth < lineage._MAX_HOPS)
    )
    child = aliased(Transaction)
    linked = (
        select(owners.c.head_id, child.id.label("row_id"))
        .join(child, child.superseded_by == owners.c.owner_id)
        .where(child.status == "void", transfers.linked_original_clause(child))
        .cte("linked_transfer_receipts")
    )
    row, undo, original = aliased(Transaction), aliased(Transaction), aliased(Transaction)
    sources = (
        select(linked.c.head_id, linked.c.row_id)
        .union_all(
            select(linked.c.head_id, original.id)
            .join(row, row.id == linked.c.row_id)
            .join(undo, undo.id == row.reverses_id)
            .join(original, original.id == undo.reverses_id)
            .where(row.source_fetch_id.is_(None)),
            select(row.id, original.id)
            .join(undo, undo.id == row.reverses_id)
            .join(original, original.id == undo.reverses_id)
            .where(row.id.in_(heads), row.source_fetch_id.is_(None)),
        )
        .subquery()
    )
    return (
        select(sources.c.head_id, func.array_agg(Posting.account_id)[1].label("account_id"))
        .join(row, row.id == sources.c.row_id)
        .join(Posting, Posting.transaction_id == row.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            row.source_fetch_id.is_not(None),
            row.reverses_id.is_(None),
            row.split_account_id.is_(None),
            ~_inherited_fetch(row),
            Account.is_virtual.is_(False),
        )
        .group_by(sources.c.head_id, row.id)
        .having(func.count() == 1)
        .cte("transfer_receipt_sides")
    )


def _bank_evidence(
    session: Session, rows: list[Transaction]
) -> tuple[dict[SideKey, ClearingMark], dict[SideKey, uuid.UUID]]:
    """Read bank marks, and the sides whose history begins in a file import
    with the row that does."""
    from purser import transfers

    multi = {row.id: _real_ids(row) for row in rows}
    transfers_by_id = {
        row.id: row for row in rows if len(multi[row.id]) > 1 and row.split_account_id is None
    }
    inherited = _rows_with_inherited_fetch(session, rows)
    ancestry = lineage.ancestry(
        session,
        [
            row.id
            for row in rows
            if not row.source_fetch_id or row.id in transfers_by_id or row.id in inherited
        ],
    )
    owners: dict[uuid.UUID, list[uuid.UUID]] = {}
    for row_id in transfers_by_id:
        for ancestor in [row_id, *ancestry.get(row_id, [])]:
            owners.setdefault(ancestor, []).append(row_id)
    children = (
        list(
            session.scalars(
                select(Transaction)
                .where(
                    id_in(Transaction.superseded_by, owners.keys()),
                    Transaction.status == "void",
                    transfers.linked_original_clause(),
                )
                .options(_LEDGER_FIELDS, _POSTINGS)
            )
        )
        if owners
        else []
    )
    parent_statuses = transfers.linked_original_statuses(session, owners.keys()) if children else {}
    inherited_children = _rows_with_inherited_fetch(session, children)
    child_ancestry = lineage.ancestry(
        session,
        [row.id for row in children if not row.source_fetch_id or row.id in inherited_children],
    )
    ancestry.update(child_ancestry)
    ancestor_ids = {item for chain in ancestry.values() for item in chain}
    ancestors = _rows(session, ancestor_ids)

    def is_file_history(row: Transaction) -> bool:
        chain = ancestry.get(row.id)
        original = ancestors.get(chain[-1], row) if chain else row
        return _file_origin(original.origin, original.source_fetch_id)

    file_sides = {
        (row.id, account_id): row.id
        for row in rows
        if is_file_history(row)
        for account_id in multi[row.id]
    }
    bank_rows = {
        row.id: row for row in [*rows, *children, *ancestors.values()] if row.source_fetch_id
    }
    converted = [
        row
        for row in bank_rows.values()
        if row.split_account_id is None and len(_real_ids(row)) > 1
    ]
    converted_sides = (
        transfers._own_sides(session, converted, {row.id: _real_ids(row) for row in converted})
        if converted
        else {}
    )
    locally_posted = (
        set(
            session.scalars(
                select(Transaction.id).where(
                    id_in(Transaction.id, bank_rows.keys()), locally_posted_clause()
                )
            )
        )
        if bank_rows
        else set()
    )

    def sighting(row: Transaction) -> tuple[Transaction, str | None] | None:
        sources = [
            bank_rows[row_id]
            for row_id in [row.id, *ancestry.get(row.id, [])]
            if row_id in bank_rows
        ]
        if not sources:
            return None
        fetch_id = sources[0].source_fetch_id
        same_fetch = [source for source in sources if source.source_fetch_id == fetch_id]
        identity = next((source.content_hash for source in same_fetch if source.content_hash), None)
        return same_fetch[-1], identity

    sightings = {
        row.id: found for row in [*rows, *children] if (found := sighting(row)) is not None
    }
    posted_dates = _posted_sightings(
        session, [found for found in sightings.values() if found[0].id in locally_posted]
    )

    def evidence(row: Transaction, status: str) -> dict[uuid.UUID, ClearingMark]:
        found = sightings.get(row.id)
        if found is None:
            return {}
        source, _ = found
        bank_status = source.status if source.status in COUNTED else status
        bank_date = source.date
        if source.id in locally_posted:
            bank_status = "posted" if source.id in posted_dates else "pending"
            bank_date = posted_dates.get(source.id, bank_date)
        real_ids = _real_ids(source)
        if source.split_account_id is not None:
            own = {source.split_account_id}
        else:
            own = converted_sides.get(source.id, real_ids if len(real_ids) == 1 else set())
        mark = ClearingMark("pending" if bank_status == "pending" else "cleared", bank_date)
        return dict.fromkeys(own, mark)

    marks = {
        (row.id, account_id): mark
        for row in rows
        for account_id, mark in evidence(row, row.status).items()
    }
    for child in children:
        assert child.superseded_by is not None
        for head in owners[child.superseded_by]:
            if is_file_history(child):
                # On its own accounts the linked row speaks, not the transfer.
                file_sides.update(((head, account_id), child.id) for account_id in _real_ids(child))
            for account_id, mark in evidence(
                child, parent_statuses.get(str(child.id), transfers_by_id[head].status)
            ).items():
                key = (head, account_id)
                if key not in marks or mark.status == "cleared":
                    marks[key] = mark
    return marks, file_sides


def classify(
    session: Session,
    rows: list[Transaction],
    today: date,
    *,
    coverage: dict[uuid.UUID, date | None] | None = None,
) -> dict[SideKey, Side]:
    """Classify listed sides once for the register, the filter and the sum."""
    from purser import merges
    from purser.ledger.accounts import BALANCE_ADJUSTMENTS_PATH, OPENING_PATH, is_securities_trade

    starts = dict(coverage) if coverage is not None else {}
    # Every synced account the rows touch, in one read (#1434).
    unread = {
        posting.account.id: posting.account
        for row in rows
        for posting in row.postings
        if posting.account.id not in starts and synced_account(posting.account)
    }
    starts.update(
        (account_id, covered.start)
        for account_id, covered in merges.coverages(session, unread.values()).items()
    )
    eligible: dict[SideKey, Decimal] = {}
    dated: dict[uuid.UUID, Transaction] = {}
    # Sides with no mark of their own that can wait in Not cleared all the
    # same: only a person's mark shows on them.
    blank: dict[SideKey, Side] = {}
    early: dict[uuid.UUID, Transaction] = {}
    own: set[SideKey] = set()  # the sides on accounts kept by hand
    for row in rows:
        if row.date > today or row.superseded_by is not None:
            continue
        from_file = _uncleared_in_file(row)
        if row.status not in COUNTED and not from_file and not hand_entries.is_hand_entry(row):
            continue
        if any(p.account.path in (OPENING_PATH, BALANCE_ADJUSTMENTS_PATH) for p in row.postings):
            continue
        for posting in row.postings:
            account = posting.account
            by_hand = kept_by_hand(account)
            if not by_hand and (from_file or not synced_account(account)):
                continue
            # Without a feed there is no coverage: the rows from before it
            # were marked when the account left it (``leave_feed``).
            start = None if by_hand else starts[account.id]
            key = (row.id, account.id)
            if by_hand:
                own.add(key)
            if start is not None and row.date < start:
                if row.status == "pending" and row.source_fetch_id is None:
                    blank[key] = Side(
                        ClearingMark("not_cleared", row.date), amount_on(row, account.id)
                    )
                    early[row.id] = row
                continue
            eligible[key] = eligible.get(key, Decimal(0)) + (
                posting.amount if row.status in COUNTED else Decimal(0)
            )
            dated[row.id] = row
    if not dated:
        return _with_stored_marks(session, {}, early, blank)

    voided = voids.voided_ids(session, dated.keys())
    superseded = set(
        session.scalars(
            select(Transaction.reverses_id).where(id_in(Transaction.reverses_id, dated.keys()))
        )
    )
    # A reconciliation adjustment stays a bookkeeping row after recategorization.
    corrections = lineage.correction_ancestry(
        session, [row.id for row in dated.values() if not row.source_fetch_id]
    )
    roots = {row_id: chain[-1] if chain else row_id for row_id, chain in corrections.items()}
    adjustments = (
        set(
            session.scalars(
                select(AccountReconciliation.adjustment_tx_id)
                .where(id_in(AccountReconciliation.adjustment_tx_id, set(roots.values())))
                .union_all(
                    select(BrokerageTrueUp.transaction_id).where(
                        id_in(BrokerageTrueUp.transaction_id, set(roots.values()))
                    )
                )
            )
        )
        if roots
        else set()
    )
    sources = [
        row
        for row in dated.values()
        if row.id not in voided
        and row.id not in superseded
        and roots.get(row.id) not in adjustments
    ]
    marks, file_sides = _bank_evidence(session, sources)
    unbacked = {
        row.id: ClearingMark("not_cleared", hand_entries.entered_on(row))
        for row in sources
        # A trade's own cash books the proceeds on a sweep feed that may
        # never send a sale receipt. Keep any bank marks a linked trade has.
        if not is_securities_trade(row.postings)
    }
    vouched = (file_sides.keys() - own) | _file_vouches(
        session, {key: row_id for key, row_id in file_sides.items() if key in own}, dated
    )
    sides = {}
    for key, amount in eligible.items():
        mark = marks.get(key)
        if key in own and mark is not None and mark.status == "pending":
            # The feed that would post it is gone.
            mark = ClearingMark("not_cleared", mark.date)
        if mark is None and key not in vouched:
            mark = unbacked.get(key[0])
        if mark is not None:
            sides[key] = Side(mark, amount)
        elif key in file_sides and dated[key[0]].split_account_id not in (None, key[1]):
            # A line of a file's split that a person edited waits like any.
            blank[key] = Side(ClearingMark("not_cleared", dated[key[0]].date), amount)
    return _with_stored_marks(session, sides, early | dated, blank)


def _bears_mark_last(row: Transaction) -> tuple[bool, datetime, uuid.UUID]:
    return not row.is_reversal, row.created_at, row.id


def _with_stored_marks(
    session: Session,
    sides: dict[SideKey, Side],
    rows: dict[uuid.UUID, Transaction],
    blank: dict[SideKey, Side],
) -> dict[SideKey, Side]:
    """A stored mark clears a side the balance counts and no bank row backs
    (decisions 392 and 457).

    Bank evidence, cleared or pending, wins. An entry that is not pending or
    posted yet moves no balance, so there is nothing for its mark to clear.
    ``blank`` holds sides that show nothing unless one is stored.
    """
    open_ = sides | blank
    # One head per (stable_id, account), as a rule. A ledger where an account
    # was deleted before #1635 can hold several that share a stable id (#1629):
    # the mark then clears the one its public id opens
    # (``transaction_identity``), the newest that is no reversal, whatever order
    # they were read in. ``clearing_open`` keeps every such side listed, so only
    # this choice is ever made.
    keys = {
        (rows[row_id].stable_id, account_id): (row_id, account_id)
        for (row_id, account_id), side in sorted(
            open_.items(), key=lambda item: _bears_mark_last(rows[item[0][0]])
        )
        if side.mark.status == "not_cleared" and rows[row_id].status in COUNTED
    }
    if not keys:
        return sides
    marks = stored_marks(session, {stable_id for stable_id, _ in keys})
    for (stable_id, account_id), marked_on in marks.items():
        if (key := keys.get((stable_id, account_id))) is None:
            continue  # the mark of the row's other side
        sides[key] = Side(ClearingMark("cleared", marked_on, marked=True), open_[key].amount)
    return sides


def stored_marks(session: Session, stable_ids: Collection[uuid.UUID]) -> dict[SideKey, date]:
    if not stable_ids:
        return {}
    return {
        (stable_id, account_id): marked_on
        for stable_id, account_id, marked_on in session.execute(
            select(ClearedMark.stable_id, ClearedMark.account_id, ClearedMark.marked_on).where(
                id_in(ClearedMark.stable_id, stable_ids)
            )
        )
    }


def settled_side_clause() -> tuple[ColumnElement[bool], Any, Any]:
    """SQL: the enclosing query's ``Posting``, a real account's leg of its
    ``Transaction``, is on a side ``classify`` can only call cleared or file
    history. Returns the clause and the two aliases, ``reversal`` and
    ``original``, the query outer-joins with :func:`with_correction`."""
    other = aliased(Posting)
    other_real_account = (
        select(other.id)
        .join(Account, Account.id == other.account_id)
        .where(
            other.transaction_id == Transaction.id,
            other.account_id != Posting.account_id,
            Account.is_virtual.is_(False),
        )
        .correlate(Transaction, Posting)
        .exists()
    )
    own_side = or_(
        Transaction.split_account_id.is_not_distinct_from(Posting.account_id),
        ~other_real_account,
    )
    known_posted_bank_side = and_(
        Transaction.status == "posted",
        Transaction.source_fetch_id.is_not(None),
        own_side,
        ~locally_posted_clause(),
        ~_inherited_fetch(),
    )
    # The same for a bank row corrected once (the categorize pass corrects
    # most posted rows that land uncategorized, #1432): the replacement
    # carries no fetch, and ``classify`` reads its evidence from the row it
    # corrected, which is that known posted bank side with its one real leg
    # on this account. Rows corrected more than once are classified as before.
    # Read through outer joins from each candidate row (one hop: replacement,
    # reversal, original), not as a subquery the planner would build for
    # every corrected row of the ledger.
    reversal, original, original_leg = aliased(Transaction), aliased(Transaction), aliased(Posting)
    original_real = (
        select(func.count(original_leg.id))
        .join(Account, Account.id == original_leg.account_id)
        .where(original_leg.transaction_id == original.id, Account.is_virtual.is_(False))
        .correlate(original)
        .scalar_subquery()
    )
    corrected_posted_bank_side = and_(
        Transaction.status == "posted",
        Transaction.source_fetch_id.is_(None),
        own_side,
        original.id.is_not(None),
        original.status == "posted",
        original.source_fetch_id.is_not(None),
        original.split_account_id.is_(None),
        original_real == 1,
        select(original_leg.id)
        .where(
            original_leg.transaction_id == original.id,
            original_leg.account_id == Posting.account_id,
        )
        .correlate(original, Posting)
        .exists(),
        ~locally_posted_clause(original),
        ~_inherited_fetch(original),
    )
    # A file import's own row (a QIF or CSV history, never corrected, no
    # bank row carried on into it): ``classify`` finds no bank evidence for
    # it and leaves its sides out as file history. Not one the file left
    # uncleared, open or posted in Purser since: on an account no bank feeds
    # a person clears it.
    carried_from = aliased(Transaction)
    file_history_row = and_(
        Transaction.origin == "import",
        Transaction.source_fetch_id.is_(None),
        Transaction.reverses_id.is_(None),
        Transaction.status != "expected",
        ~locally_posted_clause(),
        ~select(carried_from.id)
        .where(carried_from.superseded_by == Transaction.id)
        .correlate(Transaction)
        .exists(),
    )
    return (
        or_(known_posted_bank_side, corrected_posted_bank_side, file_history_row),
        reversal,
        original,
    )


def with_correction(
    stmt: Select[*tuple[Any, ...]], reversal: Any, original: Any
) -> Select[*tuple[Any, ...]]:
    """Join the row a once-corrected ``Transaction`` replaced (one hop:
    replacement, reversal, original)."""
    return stmt.outerjoin(reversal, reversal.id == Transaction.reverses_id).outerjoin(
        original, and_(original.id == reversal.reverses_id, original.reverses_id.is_(None))
    )


def balance_sides(
    session: Session,
    accounts: list[Account],
    today: date,
) -> dict[SideKey, Side]:
    """Only sides that could explain part of the comparison, including bank pendings."""
    return _open_sides(session, accounts, today)[0]


def _open_sides(
    session: Session, accounts: list[Account], today: date
) -> tuple[dict[SideKey, Side], dict[uuid.UUID, Transaction]]:
    """``balance_sides``, and the rows it read them from."""
    from purser import clearing_open, merges

    if not accounts:
        return {}, {}
    by_hand = [account.id for account in accounts if kept_by_hand(account)]
    starts: dict[uuid.UUID, date | None] = dict.fromkeys(by_hand)
    starts.update(
        (account_id, covered.start)
        for account_id, covered in merges.coverages(
            session, [account for account in accounts if account.id not in starts]
        ).items()
    )
    listed = [Transaction.status.in_(COUNTED), hand_entries.hand_entry_clause()]
    if by_hand and (left := uncleared_in_file(session, today, None)):
        listed.append(id_in(Transaction.id, left))
    by_start: dict[date | None, set[uuid.UUID]] = {}
    for account_id, start in starts.items():
        by_start.setdefault(start, set()).add(account_id)
    by_account = or_(
        *[
            id_in(Posting.account_id, ids)
            if start is None
            else and_(id_in(Posting.account_id, ids), Transaction.date >= start)
            for start, ids in by_start.items()
        ]
    )
    # Only the sides whose clearing is not settled (``clearing_open``, #1432):
    # the rest of the account's history can add nothing. Until ``settle`` has
    # read new ones, the SQL below still leaves out what it can.
    settled, reversal, original = settled_side_clause()
    candidates = with_correction(
        select(Posting.transaction_id).join(Transaction, Transaction.id == Posting.transaction_id),
        reversal,
        original,
    ).where(
        Transaction.id.in_(clearing_open.rows_on(starts)),
        by_account,
        Transaction.date <= today,
        ~settled,
    )
    rows = list(
        session.scalars(
            select(Transaction)
            .where(
                Transaction.id.in_(candidates),
                Transaction.superseded_by.is_(None),
                or_(*listed),
                lineage.chain_head_clause(),
            )
            .options(_LEDGER_FIELDS, _POSTINGS)
        )
    )
    sides = {
        key: side
        for key, side in classify(session, rows, today, coverage=starts).items()
        if key[1] in starts and side.mark.status != "cleared"
    }
    return sides, {row.id: row for row in rows}


def shown_side(row: Transaction) -> uuid.UUID | None:
    """The account whose side the flat register row shows across accounts."""
    from purser import transfers

    if row.split_account_id is not None:
        return row.split_account_id
    real = [p for p in row.postings if not p.account.is_virtual]
    if len(real) == 1 or transfers.is_transfer(row):
        return min(real, key=lambda p: p.amount).account_id
    return None


def from_perspective(
    row: Transaction, account_id: uuid.UUID | None, marks: dict[SideKey, Side]
) -> ClearingMark | None:
    """Use the same side as the flat register row, including in all-account reads."""
    if account_id is None:
        account_id = shown_side(row)
    if account_id is None:
        return None
    side = marks.get((row.id, account_id))
    return side.mark if side is not None else None


def amount_on(row: Transaction, account_id: uuid.UUID) -> Decimal:
    """The row's movement on the account, whether or not it counts yet."""
    return sum((p.amount for p in row.postings if p.account_id == account_id), Decimal(0))


def marked_sides(session: Session, ids: Collection[uuid.UUID]) -> set[SideKey]:
    """The sides of these rows a person, an agent or a reconcile marked
    cleared, whatever the bank says of them."""
    if not ids:
        return set()
    return {
        (row_id, account_id)
        for row_id, account_id in session.execute(
            select(Transaction.id, ClearedMark.account_id)
            .join(ClearedMark, ClearedMark.stable_id == Transaction.stable_id)
            .where(id_in(Transaction.id, ids))
        )
    }


def marked_pending(session: Session, account_id: uuid.UUID, today: date) -> list[Transaction]:
    """The account's pending rows a person marked cleared there: the bank's
    posted balance has their money though no bank row stands behind them.
    One whose bank row has arrived, as pending, is the bank's to clear."""
    rows = list(
        session.scalars(
            select(Transaction)
            .join(ClearedMark, ClearedMark.stable_id == Transaction.stable_id)
            .where(
                ClearedMark.account_id == account_id,
                Transaction.status == "pending",
                Transaction.superseded_by.is_(None),
                Transaction.date <= today,
                Transaction.id.in_(
                    select(Posting.transaction_id).where(Posting.account_id == account_id)
                ),
            )
            .options(_LEDGER_FIELDS, _POSTINGS)
        )
    )
    marks = bank_marks(session, rows) if rows else {}
    return [row for row in rows if (row.id, account_id) not in marks]


@dataclass(frozen=True)
class OpenItem:
    """A row of an account's Not cleared list, as a reconcile reads it."""

    row: Transaction
    # The side's movement, also while the balance does not count it yet (a
    # transfer still ``expected``).
    amount: Decimal
    pending_at_bank: bool

    @property
    def counted(self) -> bool:
        return self.row.status in COUNTED


def open_items(
    session: Session, account: Account, through: date, today: date
) -> dict[uuid.UUID, OpenItem]:
    """The account's not cleared transactions dated on or before ``through``,
    by row, newest first: the register's Not cleared view, with every bank
    pending whatever the account's basis. What is left of the balance is the
    cleared balance. Empty on an account with no clearing marks (a loan, a
    property, an investment account): nothing there can be marked
    (``refuse_unmarkable``)."""
    from purser.ledger.tx_read import register_waiting

    if not keeps_marks(account):
        return {}
    sides, read = _open_sides(session, [account], today)
    waiting, split_legs = register_waiting(session, today, account)
    listed = {row_id for row_id, _ in sides} | waiting
    rows = {row_id: row for row_id, row in read.items() if row_id in listed}
    rows |= _rows(session, listed - read.keys())
    items = {}
    for row in sorted(rows.values(), key=lambda r: (r.date, r.created_at, r.id), reverse=True):
        if row.date > through:
            continue
        side = sides.get((row.id, account.id))
        amount = (
            split_legs[row.id]
            if side is None and row.id in split_legs
            else amount_on(row, account.id)
        )
        items[row.id] = OpenItem(
            row=row,
            amount=amount,
            pending_at_bank=side is not None and side.mark.status == "pending",
        )
    return items


def refuse_unmarkable(session: Session, row: Transaction, account: Account, today: date) -> None:
    """Refuse a side a person cannot mark cleared: one with no clearing mark,
    and one the bank lists as pending. The one rule for a single mark and for
    a reconcile that names its transactions (which counts a pending, and marks
    nothing on it)."""
    from purser import transfer_clearing
    from purser.ledger.errors import LedgerError

    side = classify(session, [row], today).get((row.id, account.id))
    if side is None and not (
        synced_account(account) and row.id in _waiting(session, account, today)
    ):
        if transfer_clearing.can_mark(session, row, account.id, today):
            return
        other = " Pass account to mark another side of this row." if len(_real_ids(row)) > 1 else ""
        raise LedgerError(
            f"the side on {account.path} has no clearing mark to change: the account is closed, "
            "a loan, a property or an investment account, or the row is planned, history from a "
            f"file or from before the feed, an adjustment, a void or dated after today.{other}"
        )
    if side is not None and side.mark.status == "pending":
        raise LedgerError(
            "the bank lists this transaction as pending; it clears when the bank posts it"
        )


def set_mark(
    session: Session,
    *,
    tx_id: uuid.UUID,
    account_id: uuid.UUID | None,
    cleared: bool,
    token: ApiToken,
    today: date,
) -> uuid.UUID:
    """Mark one side of a row cleared, or take the mark away (decision 392).

    ``tx_id`` is the exact head; ``account_id`` names the side, the one the
    register row shows when it is None. Any side Not cleared lists can be
    marked, a manual transaction, a transfer's side or a split's line that
    waits for its bank row included (decision 457); not one the bank lists as
    pending, which clears when the bank posts it. A row still ``expected``
    counts from now on (``count_open``). Unmarking is always allowed. A call
    that changes nothing writes nothing. Returns the side's account.
    """
    from purser import audit
    from purser.ledger.errors import LedgerError, NotFoundError

    row = session.scalars(
        select(Transaction).where(Transaction.id == tx_id).options(_LEDGER_FIELDS, _POSTINGS)
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"transaction {tx_id} not found")
    real = _real_ids(row)
    if account_id is None:
        account_id = shown_side(row)
        if account_id is None:
            raise LedgerError("name the account whose side to mark: this row has several")
    elif account_id not in real:
        raise LedgerError("the account is not one of this transaction's accounts")
    if cleared:
        refuse_unmarkable(session, row, session.get_one(Account, account_id), today)
        if row.status == "expected":
            count_open(session, [row], token)
        changed = session.execute(
            pg_insert(ClearedMark)
            .values(stable_id=row.stable_id, account_id=account_id, marked_on=today)
            .on_conflict_do_nothing()
            .returning(ClearedMark.stable_id)
        ).first()
    else:
        changed = session.execute(
            delete(ClearedMark)
            .where(ClearedMark.stable_id == row.stable_id, ClearedMark.account_id == account_id)
            .returning(ClearedMark.stable_id)
        ).first()
    # Stored state decides: a call that changed nothing writes no audit row.
    if changed is not None:
        audit.record(
            session,
            actor_token_id=token.id,
            action="transaction.mark_cleared" if cleared else "transaction.unmark_cleared",
            entity_type="transaction",
            entity_id=row.id,
            before={"account_id": str(account_id), "cleared": not cleared},
            after={"account_id": str(account_id), "cleared": cleared},
        )
    return account_id


def _waiting(session: Session, account: Account, today: date) -> set[uuid.UUID]:
    """The rows on the account that wait for their bank row: manual
    transactions, transfer sides and split lines nobody marked cleared."""
    from purser.ledger.tx_read import register_waiting

    return register_waiting(session, today, account)[0]


def to_clear(session: Session, account: Account, as_of: date, today: date) -> list[uuid.UUID]:
    """The rows a reconcile to ``as_of`` clears on ``account`` when it names
    none (decision 393), by stable id.

    With a feed, every posted side the bank has not backed, dated on or
    before ``as_of`` (a posted row counts in either basis). The rows that
    wait for their bank row are left out: only a person's choice clears
    those. Without one nothing waits: every side the balance counts.
    """
    if not keeps_marks(account):
        return []
    by_hand = kept_by_hand(account)
    held = set() if by_hand else _waiting(session, account, today)
    waiting = {
        row_id
        for (row_id, _), side in balance_sides(session, [account], today).items()
        if side.mark.status == "not_cleared" and row_id not in held
    }
    if not waiting:
        return []
    return sorted(
        session.scalars(
            select(Transaction.stable_id).where(
                id_in(Transaction.id, waiting),
                Transaction.status.in_(COUNTED if by_hand else ("posted",)),
                Transaction.date <= as_of,
            )
        ),
        key=str,
    )


def count_open(session: Session, rows: Collection[Transaction], token: ApiToken) -> None:
    """The balance counts these rows from now on, because a person says the
    bank's has them: a manual transaction still ``expected`` is entered, a
    row its file left uncleared is posted, as Mark paid does."""
    from purser import due_entries, ledger

    from_file = {row.id for row in rows if _uncleared_in_file(row)}
    for row_id in sorted(from_file):
        ledger.transition_status(session, tx_id=row_id, new_status=Status.POSTED, token=token)
    due_entries.enter_hand_entries(
        session, [row.id for row in rows if row.id not in from_file], token_id=token.id
    )


def leave_feed(session: Session, account: Account, today: date) -> list[uuid.UUID]:
    """Take the account off its bank feed; returns the public ids of the rows
    marked cleared by it.

    The one place a mapping is cleared. A row from before the feed, and any
    side of a file's row, had no clearing mark and counted as cleared; without
    a feed some would read not cleared. They are marked in the same write,
    whatever their date, except what Not cleared listed already."""
    from purser import merges

    synced = synced_account(account)
    start = merges.coverage(session, account).start if synced else None
    listed = _waiting(session, account, today) if synced else set()
    account.external_id = None
    account.connection_id = None
    account.bank_link_evidence = None
    session.flush()  # the trigger opens the account's sides
    if not synced:
        return []
    sides, rows = _open_sides(session, [account], today)
    opened = [
        rows[row_id]
        for row_id, _ in sides
        if row_id not in listed and rows[row_id].status in COUNTED
    ]
    at_bank, file_sides = _bank_evidence(session, opened)
    from_file = file_sides.keys() - at_bank.keys()
    marked = sorted(
        (
            row.stable_id
            for row in opened
            if (start is not None and row.date < start) or (row.id, account.id) in from_file
        ),
        key=str,
    )
    store_marks(session, account.id, marked, today)
    return marked


def carry_marks(
    session: Session, *, source: Transaction, survivor: Transaction, token_id: uuid.UUID | None
) -> None:
    """``survivor``, the row that superseded ``source`` under another public
    id, takes the marks on ``source``'s sides: the money is still in the
    bank's balance. ``source`` keeps its own for when the two are taken apart
    (``part_marks``). Called where a memo is carried (``memos.carry``)."""
    from purser import audit

    if source.stable_id == survivor.stable_id:
        return
    carried = session.scalars(
        pg_insert(ClearedMark)
        .from_select(
            ["stable_id", "account_id", "marked_on"],
            select(
                literal(survivor.stable_id), ClearedMark.account_id, ClearedMark.marked_on
            ).where(ClearedMark.stable_id == source.stable_id),
        )
        .on_conflict_do_nothing()
        .returning(ClearedMark.account_id)
    ).all()
    for account_id in carried:
        audit.record(
            session,
            actor_token_id=token_id,
            action="transaction.mark_cleared",
            entity_type="transaction",
            entity_id=survivor.id,
            before={"account_id": str(account_id), "cleared": False},
            after={
                "account_id": str(account_id),
                "cleared": True,
                "carried_from": str(source.stable_id),
            },
        )


def _carried_accounts(
    session: Session, *, source: uuid.UUID, survivor: uuid.UUID
) -> set[uuid.UUID]:
    """The accounts on which ``survivor`` had its mark, or had it before a
    person took it away, from ``source`` (``carry_marks``)."""
    from purser import audit

    entries = session.scalars(
        select(AuditLog)
        .where(
            AuditLog.entity_type == "transaction",
            AuditLog.entity_id.in_(select(Transaction.id).where(Transaction.stable_id == survivor)),
            AuditLog.action.in_(("transaction.mark_cleared", "transaction.unmark_cleared")),
        )
        .order_by(*audit.latest_first())
    )
    last: dict[str, str | None] = {}
    for entry in entries:
        after = (entry.before_after or {}).get("after") or {}
        if "carried_from" in after or "taken_apart" in after:
            last.setdefault(after["account_id"], after.get("carried_from"))
    return {uuid.UUID(account) for account, origin in last.items() if origin == str(source)}


def part_marks(
    session: Session,
    *,
    survivor: Transaction,
    part: Transaction,
    token_id: uuid.UUID | None,
    dissolved: bool = False,
) -> None:
    """Undo ``carry_marks`` when ``part`` comes back from ``survivor``. A mark
    it brought goes back with it, or is gone from both when a person took it
    away meanwhile; one ``survivor`` had of its own stays there.
    ``dissolved``: ``survivor`` is no more, so a side marked while the two
    were one is ``part``'s."""
    from purser import audit

    if part.stable_id == survivor.stable_id:
        return
    ids = {part.stable_id: part.id, survivor.stable_id: survivor.id}
    marks = {
        (stable_id, account_id): marked_on
        for stable_id, account_id, marked_on in session.execute(
            select(ClearedMark.stable_id, ClearedMark.account_id, ClearedMark.marked_on).where(
                id_in(ClearedMark.stable_id, ids)
            )
        )
    }
    if not marks:
        return
    carried = _carried_accounts(session, source=part.stable_id, survivor=survivor.stable_id)

    def record(stable_id: uuid.UUID, account_id: uuid.UUID, cleared: bool) -> None:
        audit.record(
            session,
            actor_token_id=token_id,
            action="transaction.mark_cleared" if cleared else "transaction.unmark_cleared",
            entity_type="transaction",
            entity_id=ids[stable_id],
            before={"account_id": str(account_id), "cleared": not cleared},
            after={"account_id": str(account_id), "cleared": cleared, "taken_apart": True},
        )

    for account_id in sorted(_real_ids(part)):
        own = marks.get((part.stable_id, account_id))
        joint = marks.get((survivor.stable_id, account_id))
        if joint is not None and own is None and dissolved:
            store_marks(session, account_id, [part.stable_id], joint)
            record(part.stable_id, account_id, True)
        elif own is None or not (account_id in carried or (joint is not None and dissolved)):
            continue
        gone = part.stable_id if joint is None else survivor.stable_id
        session.execute(
            delete(ClearedMark).where(
                ClearedMark.stable_id == gone, ClearedMark.account_id == account_id
            )
        )
        record(gone, account_id, False)


def store_marks(
    session: Session, account_id: uuid.UUID, stable_ids: list[uuid.UUID], today: date
) -> None:
    """Mark these rows' sides on the account cleared; a mark already there stays."""
    if stable_ids:
        # One array, not a row of parameters each: a first reconcile can mark
        # an account's whole history.
        ids = func.unnest(literal(stable_ids, ARRAY(PG_UUID(as_uuid=True)))).column_valued("id")
        session.execute(
            pg_insert(ClearedMark)
            .from_select(
                ["stable_id", "account_id", "marked_on"],
                select(ids, literal(account_id), literal(today)),
            )
            .on_conflict_do_nothing()
        )
