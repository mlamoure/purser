"""The register sides whose clearing is not settled (#1432, DESIGN §5.20).

The not-cleared set (``clearing.balance_sides``) is a handful of rows in a
long history. ``clearing_open`` holds the (transaction, account) sides that
can still be in it, so a read classifies those and never goes over the
history to rule the rest out.

Two rules keep it exact:

- **Sides come back by trigger.** Migration 0149 names every write that can
  change what a side's clearing is read from, and reopens the row's sides, and
  those of every row its bank line lives on in, in that write's own
  transaction. No writer has to remember it.
- **Sides leave only here.** :func:`settle` reads a side's evidence and drops
  it when ``classify`` can only leave it out of the set, whatever day it is
  asked on and whatever the account's coverage. A side it cannot settle stays
  and is classified on every read, so one left in costs time and never
  changes an answer.

``settle`` never waits for a writer and drops a side only at the ``version``
it read: a side a write reopened meanwhile has a new one and stays.

The nightly recheck reads every live side that is not in the table and puts
back the ones it finds unsettled, which only a write no trigger saw leaves out
(DESIGN §5.20 names those). It holds nothing while it reads, and writes one side
per transaction, so it always loses to a writer it meets (:func:`_put_back`).
"""

import uuid
from collections.abc import Collection, Mapping
from typing import Any

from sqlalchemy import BigInteger, Select, delete, func, literal, select, text, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from purser import clearing, lineage
from purser.db import id_in
from purser.logging import get_logger
from purser.models import Account, ClearedMark, ClearingOpen, Posting, Transaction

log = get_logger(__name__)

# Sides classified in one transaction of ``settle``.
BATCH = 1_000
# After dropping this many the planner's statistics of the table are far off.
ANALYZE_AFTER = 1_000

Versions = Mapping[clearing.SideKey, int]


def rows_on(account_ids: Collection[uuid.UUID]) -> Select[uuid.UUID]:
    """The rows with an unsettled side on one of the accounts. A subquery for
    the statement that reads the rows, never a read of its own: a correction
    committed between the two would take the old row out of the second and have
    its replacement missing from the first."""
    return select(ClearingOpen.transaction_id).where(id_in(ClearingOpen.account_id, account_ids))


def settle(*, recheck: bool = False) -> int:
    """Drop every settled side; returns how many. In a session of its own, a
    batch per transaction, so no lock is held for long.

    ``recheck`` (the nightly job) first reads the live sides that are not in
    the table too, and puts back any that is unsettled. Never raises: a
    failure only leaves reads slower."""
    from purser.db import get_sessionmaker

    try:
        with get_sessionmaker()() as session:
            if recheck:
                _recheck(session)
            settled = _drop(session, _settled_in_sql(session))
            session.commit()
            last: clearing.SideKey | None = None
            while batch := _batch(session, after=last):
                last = max(batch)
                done = _settled_by_evidence(session, batch)
                settled += _drop(session, {side: batch[side] for side in done})
                session.commit()
                session.expunge_all()
            if settled >= ANALYZE_AFTER:
                session.execute(text("ANALYZE clearing_open"))
                session.commit()
            return settled
    except Exception:
        log.exception("settling the clearing of register rows failed; reads stay exact")
        return 0


def _batch(session: Session, *, after: clearing.SideKey | None) -> dict[clearing.SideKey, int]:
    key = tuple_(ClearingOpen.transaction_id, ClearingOpen.account_id)
    stmt = select(ClearingOpen.transaction_id, ClearingOpen.account_id, ClearingOpen.version)
    if after is not None:
        stmt = stmt.where(key > after)
    rows = session.execute(
        stmt.order_by(ClearingOpen.transaction_id, ClearingOpen.account_id).limit(BATCH)
    )
    return {(row_id, account_id): version for row_id, account_id, version in rows}


def _live_sides() -> Select[*tuple[Any, ...]]:
    """Every side ``clearing_reopen`` could open (migration 0149). A reversal
    is one while it heads its chain: deleting an account, before #1635, took the
    replacement of a correction and left its reversal on the other one."""
    return (
        select(Posting.transaction_id, Posting.account_id)
        .distinct()
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Transaction.status != "void",
            clearing.keeps_marks_clause(),
            lineage.chain_head_clause(),
        )
    )


def _recheck(session: Session) -> None:
    """Read the evidence of every live side the table does not hold, and put
    back the unsettled ones."""
    settled, reversal, original = clearing.settled_side_clause()
    held = (
        select(ClearingOpen.version)
        .where(
            ClearingOpen.transaction_id == Posting.transaction_id,
            ClearingOpen.account_id == Posting.account_id,
        )
        .correlate(Posting)
        .exists()
    )
    unread = clearing.with_correction(_live_sides(), reversal, original).where(~held, ~settled)
    sides = [(row_id, account_id) for row_id, account_id in session.execute(unread)]
    session.commit()
    put_back: list[clearing.SideKey] = []
    gave_up: list[clearing.SideKey] = []
    for start in range(0, len(sides), BATCH):
        batch = sides[start : start + BATCH]
        unsettled = set(batch) - _settled_by_evidence(session, batch)
        session.commit()
        session.expunge_all()
        for side in sorted(unsettled):
            try:
                if _put_back(session, side):
                    put_back.append(side)
            except DBAPIError:
                session.rollback()
                gave_up.append(side)
    if put_back:
        log.warning(
            "clearing recheck: unsettled register sides were missing from clearing_open",
            sides=len(put_back),
            transactions=[str(row_id) for row_id, _ in put_back[:5]],
        )
    if gave_up:
        log.warning(
            "clearing recheck: gave up on unsettled register sides missing from clearing_open;"
            " a write was in the way, the next recheck tries again",
            sides=len(gave_up),
            transactions=[str(row_id) for row_id, _ in gave_up[:5]],
        )


def _put_back(session: Session, side: clearing.SideKey) -> bool:
    """List one side as open again, in a transaction of its own; False when a
    write did it first or the row is no longer live. Raises when a writer is
    in the way.

    The insert can wait for a writer: for one that holds the same side, and
    for one that locked the row or the account its foreign keys check. Postgres
    ends either party of a deadlock, the one whose check (after 1 s of
    waiting) finds it. So this holds no other side, and gives up long before a
    writer waiting for this one gets to check; the next night tries again. A
    timeout on one insert of many sides is not enough: a writer can have
    waited for the first of them for a second by the time the last one waits."""
    row_id, account_id = side
    try:
        session.execute(text("SET LOCAL lock_timeout = '100ms'"))
        put = session.execute(
            pg_insert(ClearingOpen)
            .from_select(
                ["transaction_id", "account_id"],
                _live_sides().where(
                    Posting.transaction_id == row_id, Posting.account_id == account_id
                ),
            )
            .on_conflict_do_nothing()
            .returning(ClearingOpen.version)
        ).all()
        session.commit()
        return bool(put)
    except IntegrityError:  # the row or the account was deleted meanwhile
        session.rollback()
        return False


def _settled_in_sql(session: Session) -> dict[clearing.SideKey, int]:
    """The sides SQL alone settles, with their versions: on void or corrected
    rows, on an account the row or the feed has left, and those
    ``clearing.settled_side_clause`` names."""
    settled, reversal, original = clearing.settled_side_clause()
    still_open = (
        clearing.with_correction(
            select(Posting.id)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .join(Account, Account.id == Posting.account_id),
            reversal,
            original,
        )
        .where(
            Posting.transaction_id == ClearingOpen.transaction_id,
            Posting.account_id == ClearingOpen.account_id,
            clearing.keeps_marks_clause(),
            Transaction.status != "void",
            lineage.chain_head_clause(),
            ~settled,
        )
        .correlate(ClearingOpen)
        .exists()
    )
    rows = session.execute(
        select(ClearingOpen.transaction_id, ClearingOpen.account_id, ClearingOpen.version).where(
            ~still_open
        )
    )
    return {(row_id, account_id): version for row_id, account_id, version in rows}


def _settled_by_evidence(
    session: Session, sides: Collection[clearing.SideKey]
) -> set[clearing.SideKey]:
    """The sides of posted rows the bank cleared, a person marked, or that
    never get a mark for a reason of the row's own. On an account no bank
    feeds also the pending ones a person marked: nothing else is coming, and
    a write that changes one reopens it."""
    from purser.ledger.accounts import BALANCE_ADJUSTMENTS_PATH, OPENING_PATH, is_securities_trade

    rows = {
        row_id: row
        for row_id, row in clearing._rows(session, {row_id for row_id, _ in sides}).items()
        if row.status in clearing.COUNTED
    }
    marks, file_sides = clearing._bank_evidence(session, list(rows.values()))
    marked = {
        (stable_id, account_id)
        for stable_id, account_id in session.execute(
            select(ClearedMark.stable_id, ClearedMark.account_id).where(
                id_in(ClearedMark.stable_id, {row.stable_id for row in rows.values()})
            )
        )
    }
    alone = _alone_under_their_id(
        session, [row for row in rows.values() if row.stable_id in {key[0] for key in marked}]
    )

    by_hand = {
        (row.id, posting.account_id)
        for row in rows.values()
        for posting in row.postings
        if clearing._marked_by_hand(posting.account)
    }
    vouched = (file_sides.keys() - by_hand) | clearing._file_vouches(
        session, {side: row_id for side, row_id in file_sides.items() if side in by_hand}, rows
    )

    def settled(side: clearing.SideKey) -> bool:
        if (row := rows.get(side[0])) is None:
            return False
        marked_alone = row.id in alone and (row.stable_id, side[1]) in marked
        if row.status != "posted":
            return side in by_hand and marked_alone
        if any(p.account.path in (OPENING_PATH, BALANCE_ADJUSTMENTS_PATH) for p in row.postings):
            return True
        if (mark := marks.get(side)) is not None:
            return mark.status == "cleared" or (side in by_hand and marked_alone)
        return side in vouched or is_securities_trade(row.postings) or marked_alone

    return {side for side in sides if settled(side)}


def _alone_under_their_id(session: Session, rows: Collection[Transaction]) -> set[uuid.UUID]:
    """The rows whose stable id only their own earlier revisions share.

    A mark is stored by stable id and clears one row. Which one, when several
    could bear it, is ``classify``'s to say on each read (#1629): the sides of
    those rows stay listed. A row outside this one's line counts even while it
    is void, because it can come back (an unlinked transfer) with no trigger
    reopening this one; a change to an earlier revision does reopen it."""
    sharing: dict[uuid.UUID, dict[uuid.UUID, tuple[uuid.UUID | None, uuid.UUID | None]]] = {}
    for row_id, stable_id, reverses_id, superseded_by in session.execute(
        select(
            Transaction.id,
            Transaction.stable_id,
            Transaction.reverses_id,
            Transaction.superseded_by,
        ).where(id_in(Transaction.stable_id, {row.stable_id for row in rows}))
    ):
        sharing.setdefault(stable_id, {})[row_id] = (reverses_id, superseded_by)
    alone = set()
    for row in rows:
        others = dict(sharing.get(row.stable_id, {}))
        line = [row.id]
        for current in line:  # grows: each revision adds the ones before it
            # Missing only when it was deleted since: nothing is left to drop.
            reverses_id, _ = others.pop(current, (None, None))
            line += [
                other
                for other, (_, superseded_by) in others.items()
                if (other == reverses_id or superseded_by == current) and other not in line
            ]
        if not others:
            alone.add(row.id)
    return alone


def _drop(session: Session, versions: Versions) -> int:
    """Delete the sides still at these versions. One a writer holds is
    skipped, never waited for."""
    if not versions:
        return 0
    uuids, bigints = ARRAY(PG_UUID(as_uuid=True)), ARRAY(BigInteger)
    read = (
        func.unnest(
            literal([row_id for row_id, _ in versions], uuids),
            literal([account_id for _, account_id in versions], uuids),
            literal(list(versions.values()), bigints),
        )
        .table_valued("transaction_id", "account_id", "version")
        .render_derived(name="read")
    )
    key = (ClearingOpen.transaction_id, ClearingOpen.account_id)
    free = (
        select(*key)
        .join(
            read,
            (ClearingOpen.transaction_id == read.c.transaction_id)
            & (ClearingOpen.account_id == read.c.account_id)
            & (ClearingOpen.version == read.c.version),
        )
        .with_for_update(of=ClearingOpen, skip_locked=True)
        .cte("free")
    )
    dropped = session.execute(
        delete(ClearingOpen)
        .where(tuple_(*key).in_(select(free.c.transaction_id, free.c.account_id)))
        .returning(ClearingOpen.version)
    )
    return len(dropped.all())
