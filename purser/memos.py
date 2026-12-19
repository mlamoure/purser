"""A person's or an agent's memo on a transaction (issue #1487, decision 413).

The memo is the person's own note on a register row (Quicken's "Memo"); the
description stays the bank's text ("bank text"). It is an annotation, kept in
``transaction_memos`` by the row's public identity (``stable_id``) outside the
posted guard: setting, changing or removing it writes no correction, and every
writer that carries a row's identity (a correction, a staged posted successor,
a conversion, an unlink clone, an undone match's reopened entry) carries its
memo with it.

Where a row is superseded by a row of another identity, the survivor takes
the superseded row's memo when it has none (``carry``): a pending row's posted
successor that did not take its identity, a one-sided bank row absorbed into a
transfer, the incoming side of a linked pair, a matched entry and its bank row
(decision 248), Purser's trade cash handed to the bank's row. An undo (unmatch,
unlink) gives a carried memo back while it is still the carried text
(``give_back``).

A schedule's occurrence starts with its schedule's memo as its own
(``from_schedule``) and follows a change of it while unchanged (``relabel``).
"""

import uuid
from collections.abc import Collection
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from purser.db import id_in
from purser.ledger.errors import LedgerError
from purser.models import AuditLog, Transaction, TransactionMemo

MAX_LENGTH = 500
ACTION = "transaction.memo"
# What a carry records so its undo can find it: the match, the transfer, or
# the pending row a successor took it from.
PROVENANCE = ("match_id", "transfer_id")


def normalized(memo: str | None) -> str | None:
    """The stored form: trimmed; empty means no memo. Over ``MAX_LENGTH``
    characters is refused (422)."""
    text = (memo or "").strip()
    if len(text) > MAX_LENGTH:
        raise LedgerError(f"a memo is at most {MAX_LENGTH} characters; this one is {len(text)}")
    return text or None


def own(session: Session, stable_id: uuid.UUID, *, lock: bool = False) -> str | None:
    """The memo stored for ``stable_id`` (``lock``: FOR UPDATE, always the
    last lock a writer takes)."""
    stmt = select(TransactionMemo.memo).where(TransactionMemo.stable_id == stable_id)
    return session.scalar(stmt.with_for_update() if lock else stmt)


def memos_for(session: Session, rows: Collection[Transaction]) -> dict[uuid.UUID, str]:
    """The memo of each row, by stable id, in one query for a page."""
    if not rows:
        return {}
    return dict(
        session.execute(
            select(TransactionMemo.stable_id, TransactionMemo.memo).where(
                id_in(TransactionMemo.stable_id, list({t.stable_id for t in rows}))
            )
        ).all()
    )


def effective(session: Session, tx: Transaction) -> str | None:
    """The memo ``tx`` shows."""
    return own(session, tx.stable_id)


def from_schedule(session: Session, tx: Transaction, memo: str | None) -> None:
    """A new occurrence starts with its schedule's memo as its own (decision
    413): the person can change or clear it there, and search finds it."""
    text = (memo or "").strip()[:MAX_LENGTH] or None
    if text is None:
        return
    _store(session, tx.stable_id, text)
    _record(
        session,
        token_id=None,
        row_id=tx.id,
        old=None,
        after={"memo": text, "source": "schedule"},
    )


def relabel(
    session: Session, rows: Collection[Transaction], *, old: str | None, new: str | None
) -> None:
    """A schedule's memo changed: its live occurrences whose memo is still
    the old one take the new one (labels follow the rule, decision 79); one
    a person changed is kept."""
    old_text = (old or "").strip()[:MAX_LENGTH] or None
    new_text = (new or "").strip()[:MAX_LENGTH] or None
    if old_text == new_text:
        return
    current = memos_for(session, rows)
    for tx in rows:
        if current.get(tx.stable_id) != old_text:
            continue
        _store(session, tx.stable_id, new_text)
        _record(
            session,
            token_id=None,
            row_id=tx.id,
            old=old_text,
            after={"memo": new_text, "source": "schedule"},
        )


def _store(session: Session, stable_id: uuid.UUID, memo: str | None) -> None:
    if memo is None:
        session.execute(delete(TransactionMemo).where(TransactionMemo.stable_id == stable_id))
        return
    stmt = pg_insert(TransactionMemo).values(stable_id=stable_id, memo=memo)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[TransactionMemo.stable_id],
            set_={"memo_enc": stmt.excluded.memo_enc, "updated_at": func.now()},
        )
    )


def _latest(session: Session, stable_id: uuid.UUID) -> tuple[uuid.UUID | None, dict[str, Any]]:
    """The newest memo audit row of any revision of ``stable_id``: (the
    revision it names, its ``after``)."""
    revisions = list(
        session.scalars(select(Transaction.id).where(Transaction.stable_id == stable_id))
    )
    if not revisions:
        return None, {}
    from purser import audit

    row = session.scalars(
        select(AuditLog)
        .where(
            AuditLog.action == ACTION,
            AuditLog.entity_type == "transaction",
            id_in(AuditLog.entity_id, revisions),
        )
        .order_by(*audit.latest_first())
        .limit(1)
    ).first()
    if row is None:
        return revisions[-1], {}
    return row.entity_id, dict((row.before_after or {}).get("after") or {})


def _record(
    session: Session,
    *,
    token_id: uuid.UUID | None,
    row_id: uuid.UUID,
    old: str | None,
    after: dict[str, Any],
) -> None:
    from purser import audit

    audit.record(
        session,
        actor_token_id=token_id,
        action=ACTION,
        entity_type="transaction",
        entity_id=row_id,
        before={"memo": old},
        after=after,
    )


def set_memo(
    session: Session, *, tx: Transaction, memo: str | None, token_id: uuid.UUID | None
) -> bool:
    """Set, change or remove (``None`` or blank) the memo of the live row
    ``tx``. No correction, whatever the row's status. A call that changes
    nothing writes nothing; a change is audited ``transaction.memo`` on the
    row. Returns whether it changed."""
    if tx.status == "void" or tx.superseded_by is not None:
        raise LedgerError(
            f"transaction {tx.stable_id} is no longer live; set the memo on the row it became"
        )
    new = normalized(memo)
    old = own(session, tx.stable_id, lock=True)
    if new == old:
        return False
    _store(session, tx.stable_id, new)
    _record(session, token_id=token_id, row_id=tx.id, old=old, after={"memo": new})
    return True


def carry(
    session: Session,
    *,
    source: Transaction,
    survivor: Transaction,
    token_id: uuid.UUID | None,
    reason: dict[str, str],
) -> None:
    """``survivor`` (the row that superseded ``source``) takes ``source``'s
    memo when it has none. ``reason`` names
    what carried it (``match_id``, ``transfer_id`` or ``pending_id``); a
    carried memo carried on keeps the provenance its undo looks for."""
    if source.stable_id == survivor.stable_id:
        return
    memo = effective(session, source)
    if memo is None:
        return
    inserted = session.execute(
        pg_insert(TransactionMemo)
        .values(stable_id=survivor.stable_id, memo=memo)
        .on_conflict_do_nothing()
        .returning(TransactionMemo.stable_id)
    ).first()
    if inserted is None:
        return  # the survivor has a memo of its own
    _, before = _latest(session, source.stable_id)
    provenance = (
        {k: before[k] for k in PROVENANCE if k in before} if before.get("carried_from") else {}
    )
    _record(
        session,
        token_id=token_id,
        row_id=survivor.id,
        old=None,
        after={"memo": memo, "carried_from": str(source.stable_id), **provenance, **reason},
    )


def give_back(
    session: Session, *, stable_id: uuid.UUID, token_id: uuid.UUID | None, reason: dict[str, str]
) -> None:
    """Undo a ``carry``: remove the memo of ``stable_id`` when its latest
    memo change, across every revision, is still the carry ``reason`` names
    (a person or an agent who changed it since keeps theirs)."""
    row_id, after = _latest(session, stable_id)
    if row_id is None or not after.get("carried_from"):
        return
    if any(after.get(key) != value for key, value in reason.items()):
        return
    if own(session, stable_id, lock=True) != after.get("memo"):
        return
    _store(session, stable_id, None)
    _record(
        session,
        token_id=token_id,
        row_id=row_id,
        old=after.get("memo"),
        after={"memo": None, "given_back": True, **reason},
    )


def forget(session: Session, stable_ids: Collection[uuid.UUID]) -> None:
    """After a guarded purge: the memos no surviving row carries go with
    the rows (a replay re-creates the rows under new identities)."""
    if not stable_ids:
        return
    session.execute(
        delete(TransactionMemo).where(
            id_in(TransactionMemo.stable_id, list(set(stable_ids))),
            ~select(Transaction.id)
            .where(Transaction.stable_id == TransactionMemo.stable_id)
            .exists(),
        )
    )
