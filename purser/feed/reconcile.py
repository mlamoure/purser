"""Pending-lifecycle reconciliation shared by feed importers (DESIGN §4).

Shape-agnostic: the caller computes the set of content-hashes still present as
pendings in a fetch (however that payload is shaped) and this module voids the
DB pendings that
vanished, linking each to the posted row that replaced it when one exists and
emitting ``pending.vanished`` when the bank simply dropped it. Only pendings
dated on/after ``window_start`` are considered: the fetch doesn't cover anything
older, so absence there proves nothing — which is why a sync reaches its fetch
back to the oldest open pending (``service._open_pendings_start``), so every
pending is re-checked on every sync, not only those inside the resync overlap
(#282, decision 70).

A voided pending can be the bank row of a live match (the matcher pairs
expecteds with pending rows too); ``void_pending`` hands that match to
``matching.settle_voided_pending`` so it follows the posted successor or
releases its bill (#273, decision 69). The importer calls ``void_pending``
too, when the bank posts a pending under the very same identity.

Both paths — successor pairing and the identity move — supersede a pending by
its posted row here and nowhere else.

Both paths apply ``replacement.take`` before post-sync categorization. The
posted row can take the pending's split, chosen categorization and payee
under decision 248. A flat category the pending took from a rule or payee
memory is still looked up for the posted row.
"""

import uuid
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session, aliased

from purser import audit, balances, clearing, events, lineage, voids
from purser.db import id_in, text_in
from purser.ledger.tx_create import finish_feed_post as finish_feed_post
from purser.models import Account, Event, Match, Posting, Transaction

# A vanished pending is considered "became posted" when a posted row for the
# same account and amount lands within this many days of it either way. The
# sync's fetch reaches this far behind the oldest open pending, so a successor
# dated before its pending is fetched too (#282).
PENDING_MATCH_WINDOW_DAYS = 7


@dataclass(frozen=True)
class LinkedReceipt:
    transfer: Transaction
    original: Transaction
    source: Transaction
    locally_posted: bool


def linked_pendings(
    session: Session,
    account_ids: Collection[uuid.UUID],
    *,
    window_start: date | None = None,
    hashes: set[str] | None = None,
    receipt_ids: Collection[uuid.UUID] | None = None,
) -> dict[uuid.UUID, LinkedReceipt]:
    """Bank pendings that already count inside a live transfer. A merge or
    absorb records the bank row's prior status. The bank still owes a
    posting on pending receipts and pending rows posted by hand. The account
    and window (or known identities) limit the lookup before event payloads
    are read."""
    parent = aliased(Transaction)
    corrected = Transaction.reverses_id.is_not(None)
    receipts = session.execute(
        select(Transaction, parent)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(parent, parent.id == Transaction.superseded_by)
        .where(
            id_in(Posting.account_id, account_ids),
            Transaction.status == "void",
            (Transaction.origin == "import") | corrected,
            parent.status.in_(("pending", "posted")),
            parent.superseded_by.is_(None),
            *(((Transaction.date >= window_start) | corrected,) if window_start else ()),
            *(
                (text_in(Transaction.content_hash, hashes) | corrected,)
                if hashes is not None
                else ()
            ),
            *((id_in(Transaction.id, receipt_ids) | corrected,) if receipt_ids is not None else ()),
        )
    ).all()
    if not receipts:
        return {}
    histories = lineage.correction_ancestry(
        session, {original.id for original, _ in receipts if original.source_fetch_id is None}
    )
    source_ids = {ancestor for history in histories.values() for ancestor in history}
    source_ids.update(original.id for original, _ in receipts if original.source_fetch_id)
    sources = {
        source.id: (source, locally_posted)
        for source, locally_posted in session.execute(
            select(Transaction, clearing.locally_posted_clause()).where(
                id_in(Transaction.id, source_ids),
                Transaction.origin == "import",
                Transaction.source_fetch_id.is_not(None),
                Transaction.content_hash.is_not(None),
                ~bank_posted_clause(Transaction.id),
                *((Transaction.date >= window_start,) if window_start else ()),
                *((text_in(Transaction.content_hash, hashes),) if hashes is not None else ()),
                *((id_in(Transaction.id, receipt_ids),) if receipt_ids is not None else ()),
            )
        )
    }
    parents = {}
    for original, transfer in receipts:
        for source_id in (original.id, *histories.get(original.id, ())):
            if (receipt := sources.get(source_id)) is not None:
                source, locally_posted = receipt
                parents[original.id] = LinkedReceipt(transfer, original, source, locally_posted)
                break
    if not parents:
        return {}
    pending: dict[uuid.UUID, LinkedReceipt] = {}
    for transfer_id, payload in session.execute(
        select(Event.entity_id, Event.payload).where(
            id_in(Event.entity_id, {linked.transfer.id for linked in parents.values()}),
            Event.type.in_(("transfer.confirmed", "transfer.auto_linked", "transfer.absorbed")),
        )
    ):
        for side in ("outgoing", "incoming", "absorbed"):
            status = payload.get(f"{side}_status")
            if status not in ("pending", "posted"):
                continue
            receipt_id = uuid.UUID(payload[f"{side}_id"])
            linked = parents.get(receipt_id)
            if (
                linked is not None
                and linked.transfer.id == transfer_id
                and (status == "pending" or linked.locally_posted)
            ):
                pending[linked.source.id] = linked
    return pending


def bank_posted_clause(transfer_id: Any) -> ColumnElement[bool]:
    confirmed = aliased(Event)
    return (
        select(confirmed.id)
        .where(confirmed.entity_id == transfer_id, confirmed.type == "transfer.bank_posted")
        .exists()
    )


def record_bank_post(
    session: Session,
    receipt_id: uuid.UUID,
    account: Account,
    raw_fetch_id: uuid.UUID,
    posted_on: date,
) -> None:
    """Record a posted bank receipt with an exact or uniquely masked identity."""
    evidence = {
        "account_id": str(account.id),
        "raw_fetch_id": str(raw_fetch_id),
        "date": posted_on.isoformat(),
    }
    if events.emit_once(
        session,
        type_="transfer.bank_posted",
        dedup_key=str(receipt_id),
        entity_type="transaction",
        entity_id=receipt_id,
        payload=evidence,
    ):
        audit.record(
            session,
            actor_token_id=None,
            action="transfer.bank_posted",
            entity_type="transaction",
            entity_id=receipt_id,
            after=evidence,
        )


def converted_pending_receipts(
    session: Session,
    account_ids: Collection[uuid.UUID],
    *,
    window_start: date | None = None,
    include_open: bool = False,
) -> dict[uuid.UUID, Transaction]:
    """In-place bank-pending transfers waiting for the bank to post them.

    A conversion keeps the pending bank row's fetch and identity. A posted
    bank successor instead uses the reversal-and-replacement path and its
    transfer does not own the fetch. The conversion event identifies the
    originating account, even when both accounts share one connection.
    """
    if not account_ids:
        return {}
    rows = session.scalars(
        select(Transaction)
        .join(Event, Event.entity_id == Transaction.id)
        .where(
            Event.type == "transfer.converted",
            text_in(Event.dedup_key, {str(account_id) for account_id in account_ids}),
            Transaction.status.in_(("pending", "posted") if include_open else ("posted",)),
            Transaction.origin == "import",
            Transaction.source_fetch_id.is_not(None),
            Transaction.content_hash.is_not(None),
            Transaction.superseded_by.is_(None),
            ~bank_posted_clause(Transaction.id),
            *((Transaction.date >= window_start,) if window_start is not None else ()),
        )
    )
    return {row.id: row for row in rows}


def lock_pending_replacements(session: Session, account_ids: set[uuid.UUID]) -> None:
    """Lock the live scope before any page of a fetch can mark the balance watermark."""
    from purser import ledger, locks, matching, merges, splits

    transaction = session.get_transaction()
    key = (transaction, frozenset(account_ids))
    if key in session.info.get("locked_pending_replacements", set()):
        return

    def pending() -> list[Transaction]:
        return list(
            session.scalars(
                select(Transaction)
                .join(Posting, Posting.transaction_id == Transaction.id)
                .where(
                    Posting.account_id.in_(account_ids),
                    lineage.own_bank_leg_clause(),
                    Transaction.status == "pending",
                    Transaction.origin == "import",
                )
                .distinct()
            )
        )

    def scope(rows: list[Transaction]) -> tuple[set[uuid.UUID], list[Transaction]]:
        accounts = set(account_ids)
        for receipt in linked_pendings(session, account_ids).values():
            transfer = receipt.transfer
            if transfer.entry_terms is not None:
                accounts.update(p.account_id for p in transfer.postings if not p.account.is_virtual)
        records = merges.merge_of_rows(session, [row.id for row in rows])
        # Ordinary bank pendings and transfers keep their existing lock
        # point in void_pending so a manual Post can finish before the sweep.
        affected = {row.id: row for row in rows if row.split_account_id is not None}
        reopened = session.scalars(
            select(Transaction)
            .join(Match, Match.expected_id == Transaction.id)
            .where(
                Match.posted_id.in_([row.id for row in rows]),
                Match.state == "confirmed",
                Transaction.entry_terms.is_not(None),
            )
        ).all()
        for entry in reopened:
            accounts.update(p.account_id for p in entry.postings if not p.account.is_virtual)
        for row in affected.values():
            accounts.update(splits.destination_ids(session, row, [], include_own=True))
            records.update({record.id: record for record in merges.merges_of_split(session, row)})
        group = {record.id: record for record in records.values()}
        roots = [entry.split_root for record in group.values() for entry in record.entries]
        heads = lineage.current_rows(session, roots)
        affected.update({row.id: row for row in merges._load(session, heads.values())})
        for record in group.values():
            accounts.add(record.account_id)
            affected.update({row.id: row for row in merges.record_rows(session, record)})
        return accounts, list(affected.values())

    accounts, rows = scope(pending())
    while True:
        with session.begin_nested() as attempt:
            locks.lock_accounts(session, accounts)
            current_accounts, rows = scope(pending())
            if current_accounts <= accounts:
                break
            attempt.rollback()
        accounts.update(current_accounts)
    # Group member row edits and corrections can wait for the watermark.
    # Take their chains first, as well as any successor a refetch already landed.
    successors: set[uuid.UUID] = set()
    for row in rows:
        own = splits.own_leg(row)
        if own is not None and own.account_id in account_ids and row.status == "pending":
            successors.update(
                candidate.id for candidate in _posted_replacements(session, row, own.account_id)
            )
    for row_id in sorted(successors | {row.id for row in rows}):
        matching.lock_bank_line(session, row_id)
    ledger.lock_rows(session, rows)
    session.info.setdefault("locked_pending_replacements", set()).add(key)


def pending_amounts(
    session: Session,
    account_id: uuid.UUID,
    window_start: date,
    still_pending: Collection[str],
    *,
    converted_ids: Collection[uuid.UUID] = (),
) -> set[Decimal]:
    """A coarse filter for staging possible successors in a full fetch."""
    linked = linked_pendings(session, [account_id], window_start=window_start)
    pending_ids = linked.keys() | converted_ids
    return {
        Decimal(amount)
        for amount, content_hash in session.execute(
            select(Posting.amount, Transaction.content_hash)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.account_id == account_id,
                lineage.own_bank_leg_clause(),
                Transaction.origin == "import",
                Transaction.date >= window_start,
                or_(Transaction.status == "pending", id_in(Transaction.id, pending_ids)),
            )
        ).all()
        if content_hash not in still_pending
    }


def reconcile_vanished_pendings(
    session: Session,
    *,
    account: Account,
    still_pending_hashes: set[str],
    window_start: date,
    staged: dict[uuid.UUID, Transaction] | None = None,
    raw_fetch_id: uuid.UUID | None = None,
    masked_pending_ids: Collection[uuid.UUID] = (),
) -> int:
    """Void this account's import pendings that no longer appear in the fetch.

    ``still_pending_hashes`` is the set of content-hashes the caller still sees
    as pending in the payload; any DB pending (import-origin, dated in-window)
    not in that set is voided — superseded_by a posted replacement when one is
    found, else flagged with a ``pending.vanished`` event.

    ``masked_pending_ids`` identifies receipts that the bank still lists as
    pending with masked references. A receipt in that set stays in the
    register and waits for the bank to post it.

    Before the account's feed start (decision 40, amended by 207) a pending
    is never voided as vanished: rows dated then are not the feed's, so its
    absence says nothing, and it stays pending until a person voids or
    matches it. Its posted copy still replaces it when the feed brings one."""
    voided = 0
    db_pendings = (
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.status == "pending",
                Transaction.origin == "import",
                Transaction.date >= window_start,
                *([Transaction.id.not_in(staged)] if staged else []),
                Posting.account_id == account.id,
                lineage.own_bank_leg_clause(),
            )
            .distinct()
            # Deterministic: when two vanished pendings could claim the same
            # successor, the older one (then the earlier import) gets it.
            .order_by(Transaction.date, Transaction.created_at, Transaction.id)
        )
        .scalars()
        .all()
    )
    from purser import transfers

    linked = linked_pendings(session, [account.id], window_start=window_start)
    receipts = [receipt.source for receipt in linked.values()]
    manually_posted = converted_pending_receipts(session, [account.id], window_start=window_start)
    local_posts = set(manually_posted) | {
        receipt_id for receipt_id, receipt in linked.items() if receipt.locally_posted
    }
    vanished = [
        tx
        for tx in (*db_pendings, *receipts, *manually_posted.values())
        if tx.content_hash not in still_pending_hashes and tx.id not in masked_pending_ids
    ]
    converted = [tx for tx in vanished if transfers.is_transfer_shaped(tx)]
    # A transfer appears in both registers. Only its originating bank can
    # report its disappearance. Compare all possible successors before a
    # different pending can claim one and make an ambiguous pair look unique.
    sides = {tx.id: {p.account_id for p in tx.postings} for tx in converted}
    if sides:
        owned = transfers._own_sides(session, converted, sides)
        vanished = [tx for tx in vanished if tx.id not in sides or owned.get(tx.id) == {account.id}]
    # A changed identity can replace a manually posted receipt only when
    # this fetch brought its posted copy. An older independent posting of
    # the same amount stays in the register if the pending receipt vanishes.
    options = {
        tx.id: (
            _posted_replacements(
                session,
                tx,
                account.id,
                raw_fetch_id=raw_fetch_id if tx.id in local_posts else None,
                staged=staged,
            )
            if tx.id not in local_posts or raw_fetch_id is not None
            else []
        )
        for tx in vanished
    }
    claimants = Counter(row.id for fits in options.values() for row in fits)
    claimed: set[uuid.UUID] = set()
    for tx in vanished:
        fits = options[tx.id]
        successor = next((row for row in fits if row.id not in claimed), None)
        if (tx.id in sides or tx.id in linked) and (len(fits) != 1 or claimants[fits[0].id] != 1):
            successor = None
        if successor is None and (
            tx.id in local_posts
            or (account.feed_start is not None and tx.date < account.feed_start)
        ):
            continue
        fresh_fits = [
            row for row in fits if raw_fetch_id is not None and row.source_fetch_id == raw_fetch_id
        ]
        fresh_successor = fresh_fits[0] if len(fresh_fits) == 1 else None
        if fresh_successor is not None and (
            fresh_successor.id in claimed or claimants[fresh_successor.id] != 1
        ):
            fresh_successor = None
        linked_receipt = linked.get(tx.id)
        original = linked_receipt.original if linked_receipt is not None else tx
        if void_pending(
            session,
            original,
            successor=successor,
            account_id=account.id,
            linked_transfer=linked_receipt.transfer if linked_receipt is not None else None,
            raw_fetch_id=raw_fetch_id,
            fresh_successor=fresh_successor,
            staged=staged,
        ):
            voided += 1
            if original.superseded_by is not None:
                claimed.add(original.superseded_by)
    return voided


def _converted_by_its_match(session: Session, tx: Transaction) -> bool:
    """Whether settling a transfer to an account with no feed made this
    pending a transfer (#1299): its confirmed match carries to the posted
    successor and converts that row (``replacement.take``), so the
    conversion of a person's own ``[account]`` choice leaves it alone."""
    from purser import matching, replacement, transfers

    live = matching.live_match_on(session, tx)
    return (
        live is not None
        and live.match.state == "confirmed"
        and replacement.match_conversion(session, tx, live.match.id) is not None
        # A transfer that holds joined bank rows follows the existing path,
        # which checks that evidence before it carries anything.
        and not transfers.has_linked_originals(session, tx.id)
    )


def void_pending(
    session: Session,
    tx: Transaction,
    *,
    successor: Transaction | None,
    account_id: uuid.UUID | None = None,
    linked_transfer: Transaction | None = None,
    identity_moved: bool = False,
    staged: dict[uuid.UUID, Transaction] | None = None,
    raw_fetch_id: uuid.UUID | None = None,
    fresh_successor: Transaction | None = None,
) -> bool:
    """Void one import pending the feed reports gone: superseded by its posted
    ``successor`` when there is one, else flagged ``pending.vanished``.
    Returns whether it voided the row (callers count only those).
    ``identity_moved`` records that the successor carries the pending's own
    content hash (the bank posted it under the same identity, #282) — the
    importer released the hash from this row before creating the successor.

    A live match on the pending follows it (decision 69): it is captured
    BEFORE the void, so the schedule estimate it feeds can be compared across
    the change, then re-pointed to the successor or released.

    The pending's bank line is locked before its match is read (#824 round
    5): a person confirming a proposal on it holds that line, so the feed
    waits for the decision and carries what was decided, never a stale read
    of it. The feed must void the row, so this is the one place an import
    waits for a bank line, and then for the match rows on it, while it may
    hold the balance watermark (the lock order in ``matching``). Only a row
    already ``void`` once locked (voided by hand meanwhile) is left as it
    is. A row a person or an agent posted
    by hand meanwhile (``POST /transactions/{id}/post``) is still the bank's
    pending line, and the feed's posted row is its successor: it is voided
    and superseded as a pending is (#824 round 6), so the money is never
    counted twice — and on the ``identity_moved`` path the importer has
    already given the row's content hash to the successor."""
    # Function-local: the feed layer stays decoupled from the services.
    from purser import ledger, matching, transfers

    matching.lock_bank_line(session, tx.id)
    tx = ledger.lock_transaction(session, tx.id)
    # A manual Post can commit after the sweep selected a replacement. A
    # converted receipt on the posted ledger needs a bank posting from this
    # fetch, or the row already identified by the exact identity above.
    if (
        tx.status == "posted"
        and linked_transfer is None
        and not identity_moved
        and account_id is not None
        and (successor is None or raw_fetch_id is None or successor.source_fetch_id != raw_fetch_id)
        and transfers.is_transfer_shaped(tx)
        and tx.id in converted_pending_receipts(session, [account_id])
    ):
        if fresh_successor is None:
            return False
        successor = fresh_successor
    if tx.status == "void":
        if linked_transfer is None or tx.superseded_by != linked_transfer.id:
            return False
        ledger.lock_rows(session, [linked_transfer])
        if linked_transfer.status not in matching.MATCHABLE_STATUSES:
            return False

    staged_here = staged is not None and successor is not None and successor.id in staged
    target = None
    posted = None
    if linked_transfer is not None or (
        transfers.is_transfer_shaped(tx) and not _converted_by_its_match(session, tx)
    ):
        assert account_id is not None
        transfer = linked_transfer or tx
        target = next(
            p.account
            for p in transfer.postings
            if p.account_id != account_id and not p.account.is_virtual
        )
        own = next(p for p in tx.postings if p.account_id == account_id)
        # A receipt can attach to an existing transfer after its far side
        # closes. Converting a new posted row would write to that account.
        waits_for_bank = linked_transfer is None and transfers.pending_bank_side_waits(
            session, tx, target
        )
        if not waits_for_bank and (linked_transfer is not None or target.closed_at is None):
            posted = transfers.posting_for_pending_transfer(
                session, successor, own, staged=staged_here
            )
        if linked_transfer is not None or transfers.has_linked_originals(session, tx.id):
            # This transfer already holds bank evidence. If the posting did
            # not fit, leave both bank registers for the person to reconcile.
            key = f"{tx.id}:{transfer.id}"
            if posted is None:
                events.emit_once(
                    session,
                    type_="pending.vanished",
                    dedup_key=key,
                    entity_type="transaction",
                    entity_id=tx.id,
                    payload={
                        "date": tx.date.isoformat(),
                        "description": tx.description,
                        "transfer_account_id": str(account_id),
                        "transfer_destination": str(target.path),
                        "retained_transfer_id": str(transfer.id),
                    },
                )
                return False
            # A later fetch or replay cannot resolve an already flagged
            # conflict on the person's behalf. Unlinking releases its receipts.
            if session.scalar(
                select(Event.id).where(Event.type == "pending.vanished", Event.dedup_key == key)
            ):
                return False
        if linked_transfer is not None:
            assert posted is not None and successor is not None
            head, real = posted
            if staged_here:
                assert staged is not None
                finish_feed_post(session, staged.pop(successor.id), stable_id=tx.stable_id)
            tx.superseded_by = successor.id
            session.flush()
            transfers._absorb_row(
                session,
                row=head,
                transfer=linked_transfer,
                account_id=account_id,
                amount=Decimal(real.amount),
                signal="user",
                actor_token_id=None,
                replacing_receipt=True,
            )
            return True
        if waits_for_bank:
            target = None
    from contextlib import nullcontext

    from purser import hand_entries, replacement

    before_status = tx.status
    live = matching.live_match_on(session, tx)
    matched_entry = (
        session.get_one(Transaction, live.match.expected_id)
        if live is not None and live.match.state == "confirmed"
        else None
    )
    # Undo can restore a held account line even after the receipt lost its
    # live merge. Use the same rollback and review path as a merge release.
    may_restore_held_line = (
        matched_entry is not None
        and matched_entry.split_account_id is not None
        and ledger.has_clearing_leg(matched_entry.postings)
    )
    protect_closed = (
        may_restore_held_line
        or (matched_entry is not None and matched_entry.entry_terms is not None)
        or replacement.has_closed_settlement(session, tx)
    )
    try:
        with session.begin_nested() if protect_closed else nullcontext():
            if staged_here:
                assert staged is not None and successor is not None
                finish_feed_post(session, staged[successor.id], stable_id=tx.stable_id)
            if successor is not None and (
                tx.split_account_id is not None
                or live is None
                or live.match.state != "confirmed"
                or hand_entries.category_source(session, tx) == hand_entries.SOURCE_PERSON
                or hand_entries.payee_chosen_by_person(session, tx)
            ):
                replacement.take(session, entry=tx, bank_row=successor)
            replacement.release_source_merges(session, tx)
            tx.status = "void"
            if successor is not None:
                tx.superseded_by = successor.id
                from purser import memos, tags

                # A successor that did not take the pending's identity takes
                # its memo (decision 413) and its tags (decision 510).
                for kept in (memos, tags):
                    kept.carry(
                        session,
                        source=tx,
                        survivor=successor,
                        token_id=None,
                        reason={"pending_id": str(tx.stable_id)},
                    )
                clearing.carry_marks(session, source=tx, survivor=successor, token_id=None)
            session.flush()
            balances.mark_dirty(session, tx.date)
            audit.record(
                session,
                actor_token_id=None,
                action="transaction.void",
                entity_type="transaction",
                entity_id=tx.id,
                before={"status": before_status},
                after={
                    "status": "void",
                    "reason": "pending_posted" if successor else "pending_vanished",
                    "superseded_by": str(successor.id) if successor else None,
                    **({"identity_moved": True} if identity_moved else {}),
                },
            )
            if posted is not None:
                assert target is not None
                transfers.settle_pending_transfer(
                    session,
                    pending=tx,
                    posted=posted,
                    target=target,
                    carried=replacement.carried_conversion(session, tx, live),
                )
            if successor is None or (target is not None and posted is None):
                events.emit(
                    session,
                    type_="pending.vanished",
                    entity_type="transaction",
                    entity_id=tx.id,
                    payload={
                        "date": tx.date.isoformat(),
                        "description": tx.description,
                        **(
                            {
                                "transfer_account_id": str(account_id),
                                "transfer_destination": str(target.path),
                            }
                            if target is not None
                            else {}
                        ),
                    },
                )
            if live is not None:
                matching.settle_voided_pending(session, live, successor=successor)
    except replacement.ClosedSplitSettlement:
        events.emit_once(
            session,
            type_="pending.vanished",
            dedup_key=f"{tx.id}:closed-split",
            entity_type="transaction",
            entity_id=tx.id,
            payload={"date": tx.date.isoformat(), "description": tx.description},
        )
        return False
    if staged_here:
        assert staged is not None and successor is not None
        staged.pop(successor.id)
    return True


def find_posted_replacement(
    session: Session,
    pending_tx: Transaction,
    account_id: uuid.UUID,
    *,
    created_after: datetime | None = None,
) -> Transaction | None:
    rows = _posted_replacements(session, pending_tx, account_id, created_after=created_after)
    return rows[0] if rows else None


def _posted_replacements(
    session: Session,
    pending_tx: Transaction,
    account_id: uuid.UUID,
    *,
    created_after: datetime | None = None,
    staged: Collection[uuid.UUID] | None = None,
    raw_fetch_id: uuid.UUID | None = None,
) -> list[Transaction]:
    window = timedelta(days=PENDING_MATCH_WINDOW_DAYS)
    pending_amount = _real_amount(session, pending_tx, account_id)
    if pending_amount is None:
        return []
    superseder = aliased(Transaction)
    candidates = (
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                (
                    or_(Transaction.status == "posted", id_in(Transaction.id, staged))
                    if staged
                    else Transaction.status == "posted"
                ),
                Transaction.origin == "import",
                Transaction.id != pending_tx.id,
                # A voided bank row carries no pending on (decision 174).
                ~voids.voided_clause(),
                # Restoring a voided pending asks only for rows the bank
                # posted since the void (``voids._posted_twin``).
                *(() if created_after is None else (Transaction.created_at > created_after,)),
                *(() if raw_fetch_id is None else (Transaction.source_fetch_id == raw_fetch_id,)),
                Posting.account_id == account_id,
                lineage.own_bank_leg_clause(),
                Posting.amount == pending_amount,
                Transaction.date >= pending_tx.date - window,
                Transaction.date <= pending_tx.date + window,
                # A posted row already claimed as another FEED pending's
                # successor can't also replace this one. Only feed rows count
                # as claims (#282): a matched expected points superseded_by at
                # the posted row that settled it too, and that claims the
                # bill, not the bank line — it must not hide the successor
                # and void a pending that did post as "vanished".
                ~select(superseder.id)
                .where(
                    superseder.superseded_by == Transaction.id,
                    superseder.source_fetch_id.is_not(None),
                )
                .exists(),
            )
            .distinct()
        )
        .scalars()
        .all()
    )
    # Closest date to the pending, then earliest created.
    return sorted(
        candidates,
        key=lambda tx: (abs((tx.date - pending_tx.date).days), tx.created_at, tx.id),
    )


def _real_amount(session: Session, tx: Transaction, account_id: uuid.UUID) -> Decimal | None:
    row = session.execute(
        select(Posting.amount).where(
            Posting.transaction_id == tx.id, Posting.account_id == account_id
        )
    ).scalar_one_or_none()
    return Decimal(row) if row is not None else None
