"""Guarded hard-delete of a duplicate account (DESIGN §3.4, decision 33).

This is a remediation tool, never an API endpoint: hard delete FREES the
``qif:``-namespaced content hashes of the account's imported rows (voiding
would squat them forever — decision 29 hash semantics), so a mis-imported QIF
can be re-imported onto the right account. It is dry-run by default and prints
a pre-flight report; ``--yes`` executes inside ONE DB transaction.

``raw_fetches`` is NEVER touched — the archive stays whole and re-derivable.

Refuses (exit 1) on: account not found, virtual (category), SimpleFIN-attached
(``connection_id`` set — close unmaps, so close first), or an
account with child accounts.
"""

import uuid
from collections.abc import Collection
from datetime import date
from typing import Any

import typer
from sqlalchemy import ColumnElement, and_, delete, func, or_, select, text, update
from sqlalchemy.orm import Session, selectinload

from purser import audit, balances, events, locks, matching, splits, transfers
from purser import ledger as ledger_service
from purser.db import id_in, id_not_in
from purser.models import (
    Account,
    AccountReconciliation,
    Award,
    AwardVest,
    HoldingsCapture,
    HoldingsSnapshot,
    InstanceCertainty,
    Lot,
    LotDisposition,
    Match,
    Position,
    PositionEvent,
    Posting,
    Rule,
    Schedule,
    ScheduleLine,
    ShareMovement,
    Suggestion,
    Transaction,
)

# Triggers guarding posted immutability; disabled only inside the delete
# transaction (steps 3-4) and re-enabled before commit (they are catalog
# changes, rolled back on any error).
_POSTED_GUARD_TRIGGERS = (
    ("transactions", "transactions_posted_immutable"),
    ("transactions", "transactions_posted_undeletable"),
    ("postings", "postings_posted_immutable"),
    ("position_events", "position_events_immutable"),
    # Lots, their dispositions and capture evidence (#393): append-only /
    # never-deleted rows that go only with their account.
    ("lots", "lots_guard"),
    ("lot_dispositions", "lot_dispositions_immutable"),
    ("holdings_captures", "holdings_captures_immutable"),
)


class DeleteRefused(Exception):
    """A structural precondition rejects the delete (-> exit 1)."""


def resolve_and_check(session: Session, ref: str) -> Account:
    """Resolve the account and enforce the refusal preconditions."""
    account = ledger_service.resolve_account(session, ref)  # LedgerError -> caller
    if account.is_virtual:
        raise DeleteRefused(f"{account.path} is a category, not a real account")
    # Feed attachment = a live connection mapping. A bare external_id with no
    # connection is import provenance (QIF-created accounts carry the file's
    # account id) and must not block deletion — those are the exact accounts
    # this tool exists to remove.
    if account.connection_id is not None:
        raise DeleteRefused(
            f"{account.path} is attached to a SimpleFIN feed; close it first "
            "(closing unmaps) or unmap it before deleting"
        )
    child = session.execute(
        select(Account.id).where(Account.parent_id == account.id).limit(1)
    ).scalar_one_or_none()
    if child is not None:
        raise DeleteRefused(f"{account.path} has child accounts; delete or re-parent them first")
    return account


def _doomed_tx_ids(session: Session, account_id: uuid.UUID) -> list[uuid.UUID]:
    """Every transaction with >=1 posting on the account — ANY status, void
    lineage included (a duplicate account's whole footprint goes)."""
    return list(
        session.execute(
            select(Posting.transaction_id).where(Posting.account_id == account_id).distinct()
        ).scalars()
    )


def _live_linked_transfers_touching(session: Session, account_id: uuid.UUID) -> list[Transaction]:
    """Live merge/absorb-created transfers with a leg on the account — the rows
    whose voided originals must be resurrected (so the counterpart's bank line
    survives on its own account) before the account's footprint is deleted.
    Split loan payments included (decision 62): their counterpart bank row
    must survive just the same."""
    rows = session.execute(
        select(Transaction)
        .options(selectinload(Transaction.postings).selectinload(Posting.account))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Transaction.status.in_(matching.MATCHABLE_STATUSES),
            Transaction.superseded_by.is_(None),
            Posting.account_id == account_id,
        )
        .distinct()
    ).scalars()
    return [
        t
        for t in rows
        if transfers.is_transfer(t) and transfers.has_linked_originals(session, t.id)
    ]


# The rows a delete would leave behind on other accounts with nothing standing
# for them. A correction is ``original <- reversal <- replacement``; when the
# replacement goes with the account (a bank row changed into a transfer there),
# its reversal is left cancelling the original, and being the newest of its
# line it reads as a transaction that never cleared (#1635). Walked back from
# every line whose current row goes, to the rows that stay: the newest of them
# is that reversal, and without it the original counts again. A line that must
# not count again goes whole: one a person voided, and one whose transfer a bank
# row took over (``replaced``), because unlinking gives that row back. A split is
# not read here: it is removed first, and the preview runs before that.
_LEFTOVERS = text(
    """
WITH RECURSIVE line AS (
    SELECT t.id, t.reverses_id, t.date, FALSE AS stays, 0 AS kept,
           t.status <> 'posted'
           OR t.id = ANY(CAST(:replaced AS uuid[]))
           OR EXISTS (SELECT 1 FROM transaction_voids v
                      WHERE v.head_id = t.id AND v.restored_at IS NULL) AS whole
    FROM transactions t
    WHERE t.id = ANY(CAST(:doomed AS uuid[]))
      AND t.split_account_id IS NULL
      AND NOT EXISTS (SELECT 1 FROM transactions later WHERE later.reverses_id = t.id)
    UNION ALL
    SELECT t.id, t.reverses_id, t.date, here.stays,
           line.kept + here.stays::int, line.whole
    FROM line
    JOIN transactions t ON t.id = line.reverses_id
    CROSS JOIN LATERAL (SELECT t.id <> ALL(CAST(:doomed AS uuid[])) AS stays) here
)
SELECT id, date, whole FROM line WHERE stays AND (kept = 1 OR whole)
"""
)

# The surviving row each surviving replacement now corrects, where the rows
# between the two go: removing a split corrects twice (the split, then the flat
# row again), and the two rows that touch the deleted account are the middle of
# that line.
_RELINKS = text(
    """
WITH RECURSIVE line AS (
    SELECT t.id AS survivor, t.reverses_id AS at
    FROM transactions t
    WHERE t.reverses_id = ANY(CAST(:doomed AS uuid[]))
      AND t.id <> ALL(CAST(:doomed AS uuid[]))
    UNION ALL
    SELECT line.survivor, gone.reverses_id
    FROM line
    JOIN transactions gone ON gone.id = line.at
    WHERE gone.id = ANY(CAST(:doomed AS uuid[]))
)
SELECT survivor, at FROM line WHERE at <> ALL(CAST(:doomed AS uuid[]))
"""
)


def _replaced_elsewhere(
    session: Session, account_id: uuid.UUID, linked: list[Transaction]
) -> list[uuid.UUID]:
    """Those of the ``linked`` transfers whose side on another account is a
    bank row's that unlinking gives back there."""
    return list(
        session.scalars(
            select(Transaction.superseded_by)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                id_in(Transaction.superseded_by, [t.id for t in linked]),
                Transaction.status == "void",
                transfers.linked_original_clause(),
                Account.is_virtual.is_(False),
                Account.id != account_id,
            )
            .distinct()
        )
    )


def _leftovers(
    session: Session, doomed: list[uuid.UUID], replaced: list[uuid.UUID]
) -> tuple[list[uuid.UUID], int, date | None]:
    """The rows on other accounts that go too, how many transactions count
    again once they have (as they were before they were changed into a
    transfer with the account), and the earliest date among them."""
    rows = session.execute(_LEFTOVERS, {"doomed": doomed, "replaced": replaced}).all()
    return (
        [row.id for row in rows],
        sum(not row.whole for row in rows),
        min((row.date for row in rows), default=None),
    )


def _schedules_of(account_id: uuid.UUID) -> ColumnElement[bool]:
    """The schedules that pay from the account or into it: neither kind can
    stand without it (#1768). One that only has a split line to it stays, and
    the line loses its target (``schedule_lines``, ON DELETE SET NULL)."""
    return or_(Schedule.account_id == account_id, Schedule.counterparty_account_id == account_id)


def _schedules_going(session: Session, account: Account) -> list[str]:
    """Each schedule the delete removes, and which way it pays."""
    lines = []
    for schedule in session.scalars(select(Schedule).where(_schedules_of(account.id))):
        if schedule.account_id == account.id:
            lines.append(f"{schedule.name}: pays from this account")
        else:
            payer = session.get_one(Account, schedule.account_id)
            lines.append(f"{schedule.name}: pays into this account from {payer.path}")
    return sorted(lines)


def _schedules_losing_a_line(session: Session, account: Account) -> list[str]:
    """The schedules that stay, with a split line that loses its account."""
    return sorted(
        schedule.name
        for schedule in session.scalars(
            select(Schedule).where(
                Schedule.id.in_(
                    select(ScheduleLine.schedule_id).where(ScheduleLine.account_id == account.id)
                ),
                Schedule.id.not_in(select(Schedule.id).where(_schedules_of(account.id))),
            )
        )
    )


def _planned_elsewhere(
    session: Session, account_id: uuid.UUID, doomed: list[uuid.UUID]
) -> tuple[list[uuid.UUID], int]:
    """The planned payments of the schedules that go, where a person gave one a
    category and it left the account: the ids of those that go with their
    schedule, as they do when it ends, and how many are the person's own and
    stay."""
    from purser import schedules as schedules_service

    there = set(doomed)
    going: list[uuid.UUID] = []
    staying = 0
    for schedule in session.scalars(select(Schedule).where(_schedules_of(account_id))).all():
        planned, own = schedules_service.planned_payments(session, schedule)
        going += [tx.id for tx in planned if tx.id not in there]
        staying += sum(tx.id not in there for tx in own)
    return going, staying


def _rules_naming(account_id: uuid.UUID) -> ColumnElement[bool]:
    """The rules that cannot stand without the account, in any state: a
    transfer rule with it on either side, a category rule that files to it. One
    that only filters on it (``account_ids``) stays and matches nothing."""
    return or_(
        Rule.category_id == account_id,
        Rule.pair_account_a == account_id,
        Rule.pair_account_b == account_id,
    )


def _rules_going(session: Session, account: Account) -> list[str]:
    """Each rule the delete removes, in words, and its state."""
    from purser import rules as rules_service

    states = {
        rule_id: state
        for rule_id, state in session.execute(
            select(Rule.id, Rule.state).where(_rules_naming(account.id))
        )
    }
    names = rules_service.rule_names(session, states)
    return sorted(f"{names[rule_id][1]} ({state})" for rule_id, state in states.items())


def preflight(session: Session, account: Account) -> dict[str, Any]:
    """Read-only plan: what the execute step WOULD touch. The doomed set here
    is pre-unlink; unlinking resurrects a clone on the account that joins it."""
    doomed = _doomed_tx_ids(session, account.id)
    linked = _live_linked_transfers_touching(session, account.id)
    replaced = _replaced_elsewhere(session, account.id, linked)
    leftovers, returned, _ = _leftovers(session, doomed, replaced)
    doomed += leftovers
    planned, planned_staying = _planned_elsewhere(session, account.id, doomed)
    doomed += planned
    status_counts: dict[str, int] = {}
    matches = lineage = 0
    if doomed:
        status_counts = {
            status: count
            for status, count in session.execute(
                select(Transaction.status, func.count())
                .where(id_in(Transaction.id, doomed))
                .group_by(Transaction.status)
            )
        }
        # The delete's own clauses (issue #924): what the dry run binds, the
        # apply binds.
        preview = delete_preview(session, doomed)
        matches, lineage = preview["matches_deleted"], preview["lineage_nulled"]
    return {
        "path": account.path,
        "doomed_count": len(doomed),
        "status_counts": status_counts,
        "merge_transfers": len(linked),
        "matches": matches,
        "lineage_pointers": lineage,
        "transactions_returned": returned,
        "schedules": _schedules_going(session, account),
        "planned_staying": planned_staying,
        "schedule_lines": _schedules_losing_a_line(session, account),
        "rules": _rules_going(session, account),
        "holdings": session.execute(
            select(func.count())
            .select_from(HoldingsSnapshot)
            .where(HoldingsSnapshot.account_id == account.id)
        ).scalar_one(),
        "reconciliations": session.execute(
            select(func.count())
            .select_from(AccountReconciliation)
            .where(AccountReconciliation.account_id == account.id)
        ).scalar_one(),
        "positions": session.execute(
            select(func.count()).select_from(Position).where(Position.account_id == account.id)
        ).scalar_one(),
        "position_events": session.execute(
            select(func.count())
            .select_from(PositionEvent)
            .join(Position, Position.id == PositionEvent.position_id)
            .where(Position.account_id == account.id)
        ).scalar_one(),
        "suggestions": session.execute(
            select(func.count()).select_from(Suggestion).where(_names_account(account.id))
        ).scalar_one(),
    }


def _names_account(account_id: uuid.UUID) -> Any:
    """Suggestions naming the account as subject or counterparty: their foreign
    keys carry no ON DELETE, so the account row cannot go while any remains
    (#399)."""
    return or_(
        Suggestion.subject_account_id == account_id,
        Suggestion.counterparty_account_id == account_id,
    )


def _set_triggers(session: Session, enabled: bool) -> None:
    verb = "ENABLE" if enabled else "DISABLE"
    for table, trigger in _POSTED_GUARD_TRIGGERS:
        session.execute(text(f"ALTER TABLE {table} {verb} TRIGGER {trigger}"))


def _rowcount(result: Any) -> int:
    """DML rowcount. Session.execute() is typed ``Result`` (no rowcount);
    DELETE/UPDATE return a CursorResult at runtime — one typed seam here."""
    return int(result.rowcount or 0)


def _targets(doomed: list[uuid.UUID]) -> dict[str, tuple[Any, ColumnElement[bool]]]:
    """What each statement of the guarded delete touches: ``{count: (table,
    where)}``. The delete and its preview (:func:`delete_preview`) build
    their statements from these same clauses, so a dry run binds exactly
    the parameters the apply will (issue #924)."""
    return {
        "matches_deleted": (
            Match,
            or_(id_in(Match.expected_id, doomed), id_in(Match.posted_id, doomed)),
        ),
        "superseded_by": (
            Transaction,
            and_(id_in(Transaction.superseded_by, doomed), id_not_in(Transaction.id, doomed)),
        ),
        "reverses_id": (
            Transaction,
            and_(id_in(Transaction.reverses_id, doomed), id_not_in(Transaction.id, doomed)),
        ),
        "position_events_unlinked": (PositionEvent, id_in(PositionEvent.transaction_id, doomed)),
        "postings_deleted": (Posting, id_in(Posting.transaction_id, doomed)),
        "transactions_deleted": (Transaction, id_in(Transaction.id, doomed)),
    }


def delete_preview(session: Session, doomed: list[uuid.UUID]) -> dict[str, int]:
    """What :func:`guarded_delete` would do to ``doomed``, read through the
    very clauses its statements use, as counts (read only): the dry runs
    call it, so a removal the apply cannot bind fails in the dry run too."""
    from purser import voids

    counts = {key: 0 for key in _COUNT_KEYS}
    if not doomed:
        return counts
    for key, (table, where) in _targets(doomed).items():
        found = int(
            session.execute(select(func.count()).select_from(table).where(where)).scalar_one()
        )
        counts["lineage_nulled" if key in _LINEAGE else key] += found
    counts["voids_kept"] = voids.kept_count(session, doomed)
    return counts


_LINEAGE = ("superseded_by", "reverses_id")
_COUNT_KEYS = (
    "matches_deleted",
    "voids_kept",
    "lineage_nulled",
    "position_events_unlinked",
    "postings_deleted",
    "transactions_deleted",
)


def guarded_delete(
    session: Session, doomed: list[uuid.UUID], *, schedules: Collection[uuid.UUID] = ()
) -> dict[str, int]:
    """Hard-delete the ``doomed`` transactions and everything that points at
    them, inside the caller's transaction (the caller marks the balance
    watermark, audits and commits). The one guarded delete every admin
    remediation shares — delete-account, purge-feed-rows, purge-retired-rows.

    Order matters:

    1. match rows referencing a doomed transaction (either side), and the
       pointers of void records (decision 174) at doomed rows: a live record
       that holds a hash stays orphaned for the replay, any other goes
       (``voids.orphan_records``);
    2. with the posted-immutable guards disabled: lineage pointers
       (``superseded_by`` / ``reverses_id``) on SURVIVING transactions NULLed
       (the 0010-migration precedent), then postings, then the transactions.
       A surviving replacement whose line has an earlier surviving row is
       linked to that one instead, so its history and its bank evidence stay
       one line (#1635).
       A position event naming a doomed row as its trade's cash (decision 103)
       has that pointer NULLed too, with the append-only guard on position
       events disabled the same way; the purge only reaches a row whose trade
       was reversed, so the events it unlinks no longer count.

    ``schedules`` are about to be deleted by the caller: surviving rows that
    were occurrences of one (the payments from before it paid into the
    account) let go of it here, where the guards are off (#1768).

    Running balances follow the transactions by FK cascade. Every id list is
    bound as one array parameter, so any number of rows goes in one
    statement each (issue #924).
    """
    counts = {key: 0 for key in _COUNT_KEYS}
    if not doomed and not schedules:
        return counts
    targets = _targets(doomed)
    relinks = session.execute(_RELINKS, {"doomed": doomed}).all()
    # Memos (decision 413) and category choices are kept by identity: read
    # before the rows go.
    identities = list(
        session.scalars(select(Transaction.stable_id).where(id_in(Transaction.id, doomed)))
    )
    counts["matches_deleted"] = _rowcount(
        session.execute(delete(Match).where(targets["matches_deleted"][1]))
    )
    # Void records (decision 174) lose their pointers at doomed rows; a live
    # one that keeps its hash stays, orphaned, for the replay to re-apply.
    from purser import voids

    counts["voids_kept"] = voids.orphan_records(session, doomed)
    # Disable the posted-immutable guards for the lineage NULLs (posted
    # survivors) and the deletes, re-enabling before commit. Postgres refuses
    # ALTER TABLE while deferred constraint events are pending, so flush them
    # first (SET CONSTRAINTS ALL IMMEDIATE checks the — balanced — ledger now);
    # restore DEFERRED after so later balanced inserts in this same session
    # still work.
    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    _set_triggers(session, enabled=False)
    try:
        for column in _LINEAGE:
            counts["lineage_nulled"] += _rowcount(
                session.execute(
                    update(Transaction).where(targets[column][1]).values({column: None})
                )
            )
        counts["position_events_unlinked"] = _rowcount(
            session.execute(
                update(PositionEvent)
                .where(targets["position_events_unlinked"][1])
                .values(transaction_id=None)
            )
        )
        # Postings first (FK), then the transactions themselves.
        counts["postings_deleted"] = _rowcount(
            session.execute(delete(Posting).where(targets["postings_deleted"][1]))
        )
        counts["transactions_deleted"] = _rowcount(
            session.execute(delete(Transaction).where(targets["transactions_deleted"][1]))
        )
        # Only now: one row at most may correct another.
        for survivor, corrected in relinks:
            session.execute(
                update(Transaction).where(Transaction.id == survivor).values(reverses_id=corrected)
            )
        if schedules:
            session.execute(
                update(Transaction)
                .where(id_in(Transaction.schedule_id, schedules))
                .values(schedule_id=None, occurrence_date=None, schedule_pinned_at=None)
            )
    finally:
        _set_triggers(session, enabled=True)
        session.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    from purser import hand_entries, memos, tags

    # A memo, a tag or a category choice no surviving row carries goes with the
    # rows (a replay makes new identities, so a purge and replay loses them).
    memos.forget(session, identities)
    tags.forget(session, identities)
    hand_entries.forget_choices(session, identities)
    return counts


def execute_delete(
    session: Session, account: Account, *, actor_token_id: uuid.UUID | None
) -> dict[str, Any]:
    """Delete the account's whole footprint in ONE transaction (caller
    commits). Order matters — see the numbered steps below."""
    # Account before watermark (#403): lock the row before mark_dirty below,
    # the order every account writer keeps.
    locks.lock_account(session, account.id)
    # Capture the dirty horizon BEFORE anything is unlinked or deleted: the
    # earliest transaction/holdings date this account touches
    # (decision 38). Balance rows follow the doomed transactions via FK
    # CASCADE; the commit hook recomputes every other account from here.
    horizon_candidates = [
        session.execute(
            select(func.min(Transaction.date))
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(Posting.account_id == account.id)
        ).scalar_one_or_none(),
        session.execute(
            select(func.min(HoldingsSnapshot.as_of)).where(
                HoldingsSnapshot.account_id == account.id
            )
        ).scalar_one_or_none(),
    ]
    horizon = [d for d in horizon_candidates if d is not None]
    if horizon:
        balances.mark_dirty(session, min(horizon))

    was_closed = account.closed_at is not None
    if was_closed:
        # Reopen for the duration: unlink resurrects clones on this account, and
        # the closed-account guards would otherwise refuse those inserts. The
        # account row is deleted at the end, so this leaves no trace.
        account.closed_at = None
        session.flush()

    # 1. Unlink live merge-created transfers touching the account: the
    # counterpart's bank rows resurrect on their surviving accounts carrying
    # their content_hash; the clone landing here joins the doomed set.
    # 0. Remove live splits touching the account (decision 118): the split's
    # own bank line comes back as a flat row and every backing row comes back
    # on its account, so neither is deleted with this account's footprint.
    # Merges on the account, or settling a split that lives on it, are
    # undone first (#1042 A8): the split entries and the bank rows survive.
    from purser import merges

    merges.unmerge_for_purge(session, account_ids={account.id})
    splits_removed = 0
    for t in splits.splits_touching(session, account.id):
        splits.unsplit_transaction(session, tx_id=t.id, token=None)
        splits_removed += 1
    session.flush()

    transfers_unlinked = 0
    linked = _live_linked_transfers_touching(session, account.id)
    replaced = _replaced_elsewhere(session, account.id, linked)
    for t in linked:
        transfers.unlink_transfer(session, transfer_id=t.id, token=None)
        transfers_unlinked += 1
    session.flush()

    doomed = _doomed_tx_ids(session, account.id)  # re-query after unlinking
    leftovers, returned, earliest = _leftovers(session, doomed, replaced)
    doomed += leftovers
    if earliest is not None:
        balances.mark_dirty(session, earliest)
    doomed += _planned_elsewhere(session, account.id, doomed)[0]

    # Reconciliations reference their adjustment transaction (one of the
    # doomed rows) by FK, so they go before the account's transactions do.
    reconciliations_deleted = _rowcount(
        session.execute(
            delete(AccountReconciliation).where(AccountReconciliation.account_id == account.id)
        )
    )

    # Positions tracked by hand (#390) go before the transactions: a trade's
    # event names its cash row by FK (decision 103). Manual snapshots first
    # (they reference the positions), then the events, then the positions.
    # security_prices is global and stays.
    holdings_deleted = _rowcount(
        session.execute(delete(HoldingsSnapshot).where(HoldingsSnapshot.account_id == account.id))
    )
    position_ids = select(Position.id).where(Position.account_id == account.id)
    # Lots and awards (#393) reference the events and positions: vests (they
    # name lots and events) first, then awards, dispositions, lots, and the
    # account's capture records (the raw payloads stay, like every raw row).
    award_ids = select(Award.id).where(Award.account_id == account.id)
    award_vests_deleted = _rowcount(
        session.execute(delete(AwardVest).where(AwardVest.award_id.in_(award_ids)))
    )
    awards_deleted = _rowcount(session.execute(delete(Award).where(Award.account_id == account.id)))
    lot_dispositions_deleted = _rowcount(
        session.execute(delete(LotDisposition).where(LotDisposition.position_id.in_(position_ids)))
    )
    lots_deleted = _rowcount(session.execute(delete(Lot).where(Lot.position_id.in_(position_ids))))
    captures_deleted = _rowcount(
        session.execute(delete(HoldingsCapture).where(HoldingsCapture.account_id == account.id))
    )
    position_events_deleted = _rowcount(
        session.execute(delete(PositionEvent).where(PositionEvent.position_id.in_(position_ids)))
    )
    positions_deleted = _rowcount(
        session.execute(delete(Position).where(Position.account_id == account.id))
    )
    # The share movements a provider stated for the account (#688 slice 2),
    # cancellations with the movements they name.
    share_movements_deleted = _rowcount(
        session.execute(delete(ShareMovement).where(ShareMovement.account_id == account.id))
    )

    # 2-4. Matches, lineage pointers on survivors, postings and
    # the transactions themselves — the shared guarded delete.
    schedule_ids = list(session.scalars(select(Schedule.id).where(_schedules_of(account.id))))
    deleted = guarded_delete(session, doomed, schedules=schedule_ids)
    if deleted["lineage_nulled"]:
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="transaction.relink",
            entity_type="account",
            entity_id=account.id,
            after={
                "nulled_lineage_pointers": deleted["lineage_nulled"],
                "reason": "account.delete",
            },
        )

    # The account's void records (decision 174) go with it: delete-account
    # frees its hashes for a re-import elsewhere (decision 34).
    from purser import voids

    voids.delete_for_account(session, account.id)

    # 5. Schedules that pay from the account or into it, with what was noted
    # about occurrences of theirs that stay.
    session.execute(
        delete(InstanceCertainty).where(id_in(InstanceCertainty.schedule_id, schedule_ids))
    )
    schedules_deleted = _rowcount(
        session.execute(delete(Schedule).where(id_in(Schedule.id, schedule_ids)))
    )
    rules_deleted = _rowcount(session.execute(delete(Rule).where(_rules_naming(account.id))))
    # A loan this asset secured keeps its own history; only the link goes
    # (#567). asset_details and asset_value_changes cascade with their rows.
    loans_unsecured = _rowcount(
        session.execute(
            update(Account).where(Account.secured_by_id == account.id).values(secured_by_id=None)
        )
    )
    # Inbox rows naming the account, open or decided: derived state, like its
    # schedules, and their FKs would otherwise refuse the account row (#399).
    suggestions_deleted = _rowcount(
        session.execute(delete(Suggestion).where(_names_account(account.id)))
    )

    # 6. Audit + event, then the account row. raw_fetches is untouched.
    summary = {
        "path": account.path,
        "name": account.name,
        "was_closed": was_closed,
        "transfers_unlinked": transfers_unlinked,
        "splits_removed": splits_removed,
        **deleted,
        "transactions_returned": returned,
        "schedules_deleted": schedules_deleted,
        "rules_deleted": rules_deleted,
        "loans_unsecured": loans_unsecured,
        "holdings_deleted": holdings_deleted,
        "reconciliations_deleted": reconciliations_deleted,
        "positions_deleted": positions_deleted,
        "position_events_deleted": position_events_deleted,
        **({"share_movements_deleted": share_movements_deleted} if share_movements_deleted else {}),
        "lots_deleted": lots_deleted,
        "lot_dispositions_deleted": lot_dispositions_deleted,
        "awards_deleted": awards_deleted,
        "award_vests_deleted": award_vests_deleted,
        "captures_deleted": captures_deleted,
        "suggestions_deleted": suggestions_deleted,
    }
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="account.delete",
        entity_type="account",
        entity_id=account.id,
        before=summary,
    )
    events.emit(
        session,
        type_="account.deleted",
        entity_type="account",
        entity_id=account.id,
        payload={"path": account.path},
    )
    session.delete(account)
    session.flush()
    return summary


# --------------------------------------------------------------------------
# CLI orchestration (thin shell around the service functions above)
# --------------------------------------------------------------------------

_PGDUMP_BANNER = "⚠  This hard-deletes ledger rows and is IRREVERSIBLE. Run `pg_dump` first.\n"


def _print_report(plan: dict[str, Any], *, execute: bool) -> None:
    typer.echo(f"Account: {plan['path']}")
    typer.echo(f"  transactions to delete: {plan['doomed_count']}")
    if plan["status_counts"]:
        by_status = ", ".join(f"{s}={n}" for s, n in sorted(plan["status_counts"].items()))
        typer.echo(f"    by status: {by_status}")
    typer.echo(f"  linked transfers to unlink first: {plan['merge_transfers']}")
    typer.echo(f"  matches to delete: {plan['matches']}")
    typer.echo(f"  lineage pointers to NULL or relink on survivors: {plan['lineage_pointers']}")
    typer.echo(
        "  transactions on other accounts that go back to what they were before they became "
        f"transfers with this account: {plan['transactions_returned']}"
    )
    typer.echo(f"  schedules to delete: {len(plan['schedules'])}")
    for line in plan["schedules"]:
        typer.echo(f"    {line}")
    if plan["planned_staying"]:
        typer.echo(
            "  planned payments you changed yourself that stay on other accounts: "
            f"{plan['planned_staying']}"
        )
    if plan["schedule_lines"]:
        typer.echo(
            "  schedules that stay, with a split line that loses its account: "
            f"{len(plan['schedule_lines'])}"
        )
        for name in plan["schedule_lines"]:
            typer.echo(f"    {name}")
    typer.echo(f"  rules to delete: {len(plan['rules'])}")
    for line in plan["rules"]:
        typer.echo(f"    {line}")
    typer.echo(f"  holdings snapshots to delete: {plan['holdings']}")
    typer.echo(f"  reconciliations to delete: {plan['reconciliations']}")
    typer.echo(
        f"  positions to delete: {plan['positions']} "
        f"({plan['position_events']} position events); security prices stay"
    )
    typer.echo(f"  suggestions to delete: {plan['suggestions']}")
    typer.echo("  raw_fetches: UNTOUCHED (append-only archive stays whole)")
    typer.echo(
        "  NOTE: re-importing the freed QIF hashes into another account needs a "
        "date cutoff to avoid duplicating any SimpleFIN rows that overlap the "
        "same dates."
    )


def run_delete(ref: str, *, execute: bool) -> None:
    """Entry point for `purser admin delete-account`."""
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        try:
            account = resolve_and_check(session, ref)
        except ledger_service.LedgerError as exc:  # not found, or a malformed path (#214)
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        except DeleteRefused as exc:
            typer.echo(f"refused: {exc}", err=True)
            raise typer.Exit(1) from exc

        plan = preflight(session, account)
        _print_report(plan, execute=execute)
        if not execute:
            typer.echo("\nDry run — nothing changed. Re-run with --yes to execute.")
            return

        typer.echo(f"\n{_PGDUMP_BANNER}")
        summary = execute_delete(session, account, actor_token_id=None)
        session.commit()
        # The commit hook already recomputed running balances; net worth is
        # the async consumer — run it inline so the CLI leaves nothing stale.
        from purser import networth

        networth.consume_watermark()
        typer.echo(
            f"Deleted {summary['path']}: {summary['transactions_deleted']} transactions, "
            f"{summary['postings_deleted']} postings, {summary['matches_deleted']} matches, "
            f"{summary['schedules_deleted']} schedules, {summary['rules_deleted']} rules "
            f"({summary['transfers_unlinked']} transfers unlinked first)."
        )
