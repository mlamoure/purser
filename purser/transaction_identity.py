"""Resolve public transaction IDs at the boundary of the revision ledger."""

import re
from collections.abc import Callable, Collection
from functools import partial
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import exists, literal, or_, select, union_all
from sqlalchemy.orm import Session, aliased

from purser import lineage
from purser.db import id_in
from purser.ledger.errors import LedgerError, NotFoundError, RowChanged
from purser.models import (
    HistoricalEdit,
    HistoricalEditFragment,
    Match,
    Transaction,
    TransactionVoid,
)

Role = Literal["transaction", "backing", "restore", "occurrence"]


def outward_id(row: Transaction) -> UUID:
    return row.stable_id


def _public_step(
    session: Session, ids: Collection[UUID], *, fragments: bool = True, settlements: bool = True
) -> dict[UUID, UUID]:
    """Prefer a released entry's continuation to its earlier settlement."""
    fragment = aliased(TransactionVoid)
    retire = select(
        Transaction.id.label("source"),
        Transaction.superseded_by.label("target"),
        literal(0).label("priority"),
    ).where(id_in(Transaction.id, ids), Transaction.superseded_by.is_not(None))
    if not settlements:
        retire = retire.where(
            ~exists().where(
                Match.expected_id == Transaction.id, Match.posted_id == Transaction.superseded_by
            )
        )
    statements = [
        retire,
        select(Transaction.reverses_id, Transaction.id, literal(2)).where(
            id_in(Transaction.reverses_id, ids)
        ),
        select(Transaction.reopened_from_id, Transaction.id, literal(3)).where(
            id_in(Transaction.reopened_from_id, ids)
        ),
    ]
    if fragments:
        # A reviewed edit's zeroed fragments use the primary until undo.
        statements.append(
            select(fragment.head_id, HistoricalEdit.anchor_id, literal(1))
            .join(HistoricalEditFragment, HistoricalEditFragment.void_id == fragment.id)
            .join(HistoricalEdit, HistoricalEdit.id == HistoricalEditFragment.edit_id)
            .where(id_in(fragment.head_id, ids), fragment.restored_at.is_(None)),
        )
    # A maintenance purge can remove the next exact link while a reversal's
    # stable ID still proves which transaction the surviving row carries.
    carrier, newer = aliased(Transaction), aliased(Transaction)
    surviving = (
        select(carrier.id)
        .where(
            carrier.stable_id == Transaction.stable_id,
            carrier.is_reversal.is_(False),
            carrier.superseded_by.is_(None),
            ~exists().where(newer.reverses_id == carrier.id),
        )
        .order_by(carrier.created_at.desc(), carrier.id.desc())
        .limit(1)
        .correlate(Transaction)
        .scalar_subquery()
    )
    statements.append(
        select(Transaction.id, surviving, literal(-1)).where(
            id_in(Transaction.id, ids), Transaction.is_reversal.is_(True)
        )
    )
    edges = union_all(*statements).subquery()
    return {
        old: new
        for old, new in session.execute(
            select(edges.c.source, edges.c.target).order_by(edges.c.priority)
        )
        if old is not None and new is not None
    }


def resolve_many(
    session: Session,
    ids: Collection[UUID],
    *,
    role: Role = "transaction",
) -> dict[UUID, UUID]:
    """Find the live exact revision for each caller ID that still exists.

    The supplied row is the starting point, even if another transaction
    temporarily bears its stable ID. This is what makes unlink reversible.
    A current carrier can still be found when maintenance purged the first row.
    """
    if not ids:
        return {}
    rows = session.execute(
        select(Transaction.id, Transaction.stable_id)
        .where(or_(id_in(Transaction.id, ids), id_in(Transaction.stable_id, ids)))
        .order_by(Transaction.is_reversal, Transaction.created_at, Transaction.id)
    ).all()
    starts = {row_id: row_id for row_id, _ in rows if row_id in ids}
    for row_id, stable_id in rows:
        if stable_id in ids:
            starts.setdefault(stable_id, row_id)
    advance = (
        lineage._forward
        if role == "backing"
        else partial(_public_step, fragments=role != "restore", settlements=role != "occurrence")
    )
    current = lineage.current_rows(session, set(starts.values()), advance=advance, cap=None)
    return {supplied: current[start] for supplied, start in starts.items()}


def resolve(
    session: Session,
    supplied: UUID,
    *,
    role: Role = "transaction",
) -> UUID:
    row_id = resolve_many(session, [supplied], role=role).get(supplied)
    if row_id is None:
        raise NotFoundError(f"transaction {supplied} not found")
    return row_id


def resolve_reference(session: Session, supplied: UUID | None) -> UUID | None:
    """Resolve an optional related row and let its service validate a missing reference."""
    if supplied is None:
        return None
    return resolve_many(session, [supplied]).get(supplied, supplied)


def confirm_target(session: Session, supplied: UUID, locked: UUID) -> None:
    """Recheck the caller's ID while holding the service's write locks."""
    if resolve(session, supplied) != locked:
        raise RowChanged(f"transaction {supplied} moved while the change was being checked")


def write[T](
    session: Session, supplied: UUID, operation: Callable[[UUID], T], *, role: Role = "transaction"
) -> T:
    """Replay a stale exact-row attempt from the caller's original ID.

    The service keeps its lock order. Rolling back the attempted savepoint
    releases those locks before choosing the new target.
    """
    while True:
        exact = resolve(session, supplied, role=role)
        try:
            with session.begin_nested():
                return operation(exact)
        except LedgerError:
            if resolve(session, supplied, role=role) == exact:
                raise


def references(session: Session, ids: Collection[UUID]) -> dict[UUID, UUID]:
    """Map exact references in already-built results or event snapshots."""
    if not ids:
        return {}
    return dict(
        session.execute(
            select(Transaction.id, Transaction.stable_id).where(id_in(Transaction.id, ids))
        ).all()
    )


# Public record keys shared by the REST, tool and event envelopes. A UUID
# is mapped only if it actually names a ledger row; account, posting, event,
# match and schedule IDs occupy their own spaces.
_FIELDS = frozenset(
    [
        "id",
        "transaction_id",
        "transaction_ids",
        "current_id",
        "tx_id",
        "tx_ids",
        "adjustment_tx_id",
        "cash_transaction_id",
        "expected_id",
        "posted_id",
        "proposed_posted_id",
        "voided_pending_id",
        "original_id",
        "voided_id",
        "restored_id",
        "outgoing_id",
        "incoming_id",
        "transfer_id",
        "absorbed_id",
        "retained_transfer_id",
        "merged_transaction_id",
        "merged_id",
        "split_transaction_id",
        "split_id",
        "split_ids",
        "row_id",
        "row_ids",
        "record_ids",
        "backing_id",
        "backing_ids",
        "backing_added",
        "backing_restored",
        "replaces_id",
        "restored_ids",
        "resurrected_ids",
        "reopened_id",
        "recreated_expected_id",
        "to_id",
        "from_id",
        "reverses",
        "corrects",
        "bank_row_id",
        "bank_row_ids",
        "cash_id",
        "source_ids",
        "replacement_id",
        "existing_id",
        "line_id",
        "undone_by",
    ]
)
_UUID_PATTERN = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_UUID_VALUE = re.compile(_UUID_PATTERN + r"\Z")
_URL_ID = re.compile(
    r"(?<=[?&]transaction=)"
    + _UUID_PATTERN
    + r"|(?<=/transactions/)"
    + _UUID_PATTERN
    + r"|(?<=[?&]id=)"
    + _UUID_PATTERN,
)
_TRANSACTION_MENTION = re.compile(
    r"(?i)(?:(?<=transaction )|(?<=row )|(?<=split )|(?<=expected )|(?<=posted )"
    r"|(?<=pending )|(?<=transaction_id=)|(?<=/transactions/))" + _UUID_PATTERN
)
_REVERSAL = re.compile(r"Reversal of (" + _UUID_PATTERN + r")\Z")


def _walk(value: Any, visit: Callable[[UUID, str], UUID | None], key: str = "") -> Any:
    if isinstance(value, dict):
        transaction_keys = {
            name
            for name, type_name in (
                ("entity_id", "entity_type"),
                ("result_entity_id", "result_entity_type"),
            )
            if value.get(type_name) == "transaction"
        }
        if key == "resurrected":
            transaction_keys.add("id")
        return {
            name: item
            if name in {"revision_id", "original_revision_id", "reversal_revision_id"}
            else _walk(item, visit, "transaction_id" if name in transaction_keys else name)
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [_walk(item, visit, key) for item in value]
    if isinstance(value, tuple):
        return tuple(_walk(item, visit, key) for item in value)
    if key in _FIELDS:
        if isinstance(value, UUID):
            return visit(value, key)
        if isinstance(value, str) and _UUID_VALUE.fullmatch(value):
            mapped = visit(UUID(value), key)
            return str(mapped) if mapped is not None else None

    if isinstance(value, str):
        pattern = None
        if key in {"url", "href", "link", "uri"}:
            pattern = _URL_ID
        elif key in {"detail", "reason", "error", "message"}:
            pattern = _TRANSACTION_MENTION
        elif key == "description" and (reversal := _REVERSAL.fullmatch(value)):
            original = visit(UUID(reversal[1]), key)
            return f"Reversal of {original}" if original else "Reversal"
        if pattern is not None:
            return pattern.sub(lambda match: str(visit(UUID(match[0]), key) or ""), value)
        if key == "pair_key":
            parts = value.split(":")
            if len(parts) == 2 and all(_UUID_VALUE.fullmatch(part) for part in parts):
                pair = [visit(UUID(part), key) for part in parts]
                return ":".join(sorted(map(str, pair))) if None not in pair else None
    return value


def projected[T](
    session: Session,
    data: T,
    *,
    known: dict[UUID, UUID] | None = None,
    omit_missing: bool = False,
) -> T:
    """Apply the outward mapping in one batch, after exact-row decisions.

    Event snapshots can supply identities captured before a ledger purge.
    Their raw transaction references become null if the exact row is gone
    and the event predates stable IDs.
    """
    ids: set[UUID] = set()

    def collect(row_id: UUID, _key: str) -> UUID:
        ids.add(row_id)
        return row_id

    _walk(data, collect)
    identities = dict(known or {})
    identities.update(references(session, ids - identities.keys()))

    def map_id(row_id: UUID, key: str) -> UUID | None:
        if row_id in identities:
            return identities[row_id]
        if omit_missing and (
            key in {"description", "pair_key"}
            or key in _FIELDS - {"id", "to_id", "from_id", "line_id", "existing_id"}
        ):
            return None
        return row_id

    return cast(T, _walk(data, map_id))


def capture_refs(
    session: Session, data: Any, known: dict[UUID, UUID] | None = None
) -> dict[str, str]:
    ids: set[UUID] = set()

    def collect(row_id: UUID, _key: str) -> UUID:
        ids.add(row_id)
        return row_id

    _walk(data, collect)
    mapped = dict(known or {})
    mapped.update(references(session, ids - mapped.keys()))
    return {str(exact): str(stable) for exact, stable in mapped.items()}


def supplied_refs(session: Session, values: Collection[str]) -> dict[str, str]:
    """Resolve valid UUIDs together; leave validation of missing/bad inputs
    to the caller's existing per-item contract."""
    parsed: dict[str, UUID] = {}
    for value in values:
        try:
            parsed[value] = UUID(value)
        except ValueError:
            continue
    exact = resolve_many(session, set(parsed.values()))
    return {value: str(exact[row_id]) for value, row_id in parsed.items() if row_id in exact}
