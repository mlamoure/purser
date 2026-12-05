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

The posted row keeps the category a person, an agent or the AI chose on the
pending (decision 219, #1149): a charge categorized while it was pending is
not categorized twice; a rule's or memory's answer is asked again. The
identity move knows the pending before the posted row exists, so the
importer creates it with that category (``carried_category``); a paired
successor already exists, so ``void_pending`` gives it the category through
the ledger's own correction, before the post-sync categorization pass sees
it.
"""

import uuid
from collections import Counter
from collections.abc import Collection
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from purser import audit, balances, events, voids
from purser.db import id_in, text_in
from purser.models import Account, Event, Posting, Transaction

# A vanished pending is considered "became posted" when a posted row for the
# same account and amount lands within this many days of it either way. The
# sync's fetch reaches this far behind the oldest open pending, so a successor
# dated before its pending is fetched too (#282).
PENDING_MATCH_WINDOW_DAYS = 7


def linked_pendings(
    session: Session,
    account_ids: Collection[uuid.UUID],
    *,
    window_start: date | None = None,
    hashes: set[str] | None = None,
) -> dict[uuid.UUID, Transaction]:
    """Bank pendings that already count inside a live transfer. A merge or
    absorb records the bank row's prior status; only its pending receipts
    still await a posting. The account and window (or current payload's
    identities) limit the lookup before any event payload is read."""
    parent = aliased(Transaction)
    receipts = session.execute(
        select(Transaction.id, parent)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .join(parent, parent.id == Transaction.superseded_by)
        .where(
            id_in(Posting.account_id, account_ids),
            Transaction.status == "void",
            Transaction.origin == "import",
            Transaction.source_fetch_id.is_not(None),
            parent.status.in_(("pending", "posted")),
            parent.superseded_by.is_(None),
            *((Transaction.date >= window_start,) if window_start else ()),
            *((text_in(Transaction.content_hash, hashes),) if hashes is not None else ()),
        )
    ).all()
    if not receipts:
        return {}
    parents = dict(receipts)
    pending_ids = set()
    for transfer_id, payload in session.execute(
        select(Event.entity_id, Event.payload).where(
            id_in(Event.entity_id, {t.id for t in parents.values()}),
            Event.type.in_(("transfer.confirmed", "transfer.auto_linked", "transfer.absorbed")),
        )
    ):
        for side in ("outgoing", "incoming", "absorbed"):
            if payload.get(f"{side}_status") == "pending":
                pending_ids.add((transfer_id, uuid.UUID(payload[f"{side}_id"])))
    return {row: t for row, t in parents.items() if (t.id, row) in pending_ids}


def reconcile_vanished_pendings(
    session: Session,
    *,
    account: Account,
    still_pending_hashes: set[str],
    window_start: date,
) -> int:
    """Void this account's import pendings that no longer appear in the fetch.

    ``still_pending_hashes`` is the set of content-hashes the caller still sees
    as pending in the payload; any DB pending (import-origin, dated in-window)
    not in that set is voided — superseded_by a posted replacement when one is
    found, else flagged with a ``pending.vanished`` event.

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
                Posting.account_id == account.id,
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
    receipts = (
        list(session.scalars(select(Transaction).where(id_in(Transaction.id, linked))))
        if linked
        else []
    )
    vanished = [
        tx for tx in (*db_pendings, *receipts) if tx.content_hash not in still_pending_hashes
    ]
    converted = [tx for tx in vanished if transfers.is_transfer_shaped(tx)]
    # A transfer appears in both registers. Only its originating bank can
    # report its disappearance. Compare all possible successors before a
    # different pending can claim one and make an ambiguous pair look unique.
    sides = {tx.id: {p.account_id for p in tx.postings} for tx in converted}
    if sides:
        owned = transfers._own_sides(session, converted, sides)
        vanished = [tx for tx in vanished if tx.id not in sides or owned.get(tx.id) == {account.id}]
    options = {tx.id: _posted_replacements(session, tx, account.id) for tx in vanished}
    claimants = Counter(row.id for fits in options.values() for row in fits)
    claimed: set[uuid.UUID] = set()
    for tx in vanished:
        fits = options[tx.id]
        successor = next((row for row in fits if row.id not in claimed), None)
        if (tx.id in sides or tx.id in linked) and (len(fits) != 1 or claimants[fits[0].id] != 1):
            successor = None
        if successor is None and account.feed_start is not None and tx.date < account.feed_start:
            continue
        if void_pending(
            session,
            tx,
            successor=successor,
            account_id=account.id,
            linked_transfer=linked.get(tx.id),
        ):
            voided += 1
            if successor is not None:
                claimed.add(successor.id)
    return voided


def void_pending(
    session: Session,
    tx: Transaction,
    *,
    successor: Transaction | None,
    account_id: uuid.UUID | None = None,
    linked_transfer: Transaction | None = None,
    identity_moved: bool = False,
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
    if tx.status == "void":
        if linked_transfer is None or tx.superseded_by != linked_transfer.id:
            return False
        ledger.lock_rows(session, [linked_transfer])
        if linked_transfer.status not in matching.MATCHABLE_STATUSES:
            return False

    target = None
    posted = None
    if linked_transfer is not None or transfers.is_transfer_shaped(tx):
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
        if linked_transfer is not None or target.closed_at is None:
            posted = transfers.posting_for_pending_transfer(session, successor, own)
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
            )
            return True
    before_status = tx.status
    live = matching.live_match_on(session, tx)
    # On the identity move the importer already created the posted row with
    # the pending's category (decision 219).
    carried = (
        carried_category(session, tx) if successor is not None and not identity_moved else None
    )
    tx.status = "void"
    if successor is not None:
        tx.superseded_by = successor.id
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
        transfers.settle_pending_transfer(session, pending=tx, posted=posted, target=target)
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
    if carried is not None and successor is not None:
        _give_category(session, successor, *carried)
    return True


def carried_category(
    session: Session, pending: Transaction
) -> tuple[Account, dict[str, Any]] | None:
    """The category the bank's posted row takes from ``pending`` (decision
    219, #1149), with the provenance its categorization records, or None.

    What a person, an agent or the AI chose on the pending is kept, ahead of
    a rule, payee memory and the AI for the posted row: the charge is not
    categorized twice and the AI is never asked twice about it. What a rule
    or payee memory chose is not carried: the posted row asks them afresh,
    which costs nothing and reads them as they are now (a correction or a
    rule edit made while the charge was pending counts). The provenance keeps
    the pending's source (``hand_entries.category_source``) and names the
    pending (``pending_id``).

    None for a pending with no category, for one that is no flat categorized
    row (a transfer, a split's record, a securities trade), and for one a
    confirmed match holds: the match's own carry decides that row's category
    (decisions 69 and 177). An open proposal does not stop it."""
    # Function-local: the feed layer stays decoupled from the services.
    from purser import hand_entries, matching
    from purser.categorize import UNCATEGORIZED_PATHS

    live = matching.live_match_on(session, pending)
    if live is not None and live.match.state == "confirmed":
        return None
    legs = hand_entries.flat_category(pending)
    if legs is None or legs[1].account.path in UNCATEGORIZED_PATHS:
        return None
    source = hand_entries.category_source(session, pending)
    # A person's or an agent's choice, or the AI's; a rule's or memory's
    # answer is asked again.
    if source not in (*hand_entries.PERSON_SOURCES, "ai"):
        return None
    return legs[1].account, {
        "source": source,
        "pending_id": str(pending.id),
        "reason": f"the category of the pending row {pending.id}",
    }


def _give_category(
    session: Session, successor: Transaction, category: Account, provenance: dict[str, Any]
) -> None:
    """A paired posted successor takes its pending's ``category`` (decision
    219): the row as it stands now (the head of its correction chain), by
    the ledger's correction of a posted row (reversal and replacement, origin
    ``rule``), audited ``transaction.categorize`` with ``provenance``. A row
    that already carries the category is not corrected: the audit row alone
    records where it came from (``provenance_only``). A category a person or
    an agent chose on the posted row itself stays (the later decision about
    this row), and a row that is no flat row on an open account (a transfer,
    a split, a trade's cash) keeps what it has."""
    from purser import hand_entries, lineage
    from purser import ledger as ledger_service

    head = session.get(Transaction, lineage.current_rows(session, [successor.id])[successor.id])
    if head is None or head.status != "posted" or head.superseded_by is not None:
        return
    legs = hand_entries.flat_category(head)
    if legs is None:
        return
    real, current = legs
    if real.account.closed_at is not None or real.currency.strip() != category.currency.strip():
        return
    if hand_entries.category_chosen_by_person(session, head):
        return
    after = {"category": category.path, **provenance}
    if current.account_id == category.id:
        audit.record(
            session,
            actor_token_id=None,
            action="transaction.categorize",
            entity_type="transaction",
            entity_id=head.id,
            before={"category": category.path},
            after={**after, "provenance_only": True},
        )
        return
    ledger_service.recategorize_posted(
        session, tx=head, category_id=category.id, token=None, provenance=after
    )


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
                Transaction.status == "posted",
                Transaction.origin == "import",
                Transaction.id != pending_tx.id,
                # A voided bank row carries no pending on (decision 174).
                ~voids.voided_clause(),
                # Restoring a voided pending asks only for rows the bank
                # posted since the void (``voids._posted_twin``).
                *(() if created_after is None else (Transaction.created_at > created_after,)),
                Posting.account_id == account_id,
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
