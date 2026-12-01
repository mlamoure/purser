"""Share movements a provider states (issue #688 slice 2, DESIGN §7.7).

A Plaid investment transaction that moves shares becomes one row of the
append-only ``share_movements`` table: its kind (``buy``, ``sell``,
``transfer_in``, ``transfer_out``, ``split``, ``adjustment``), the signed
quantity, the price, the provider's cash amount and its fees as separate
evidence (the Sandbox spike saw a trade's amount without its fee), both dates
and the security. They are facts, not ``position_events`` (decision 88), and
nothing in this slice reads them for a balance: the rebuilt history of slice 3
does.

Identity is the keyed hash of ``plaid-movement|<Plaid's row id>``, UNIQUE, so
a re-import, a repeated full-window pull or an archive replay adds nothing.

Cancellations: a Plaid ``cancel`` row names the row it cancels
(``cancel_transaction_id``). It is applied only when that movement is found on
the same account and the economics agree (the cancel's cash is the opposite
of the movement's, its quantity, when stated, the same size, the security the
same); it is then a new row (``kind = 'cancel'``, ``cancels_id``) whose
quantity is the negation of the movement's, so the two sum to nothing, and
its cash row imports as an ordinary row of the opposite sign. Otherwise it is
recorded **unresolved** (``review = 'unresolved_cancel'``, quantity 0, no
``cancels_id``), its cash is not imported, and it is surfaced for a person:
nothing is guessed. The Sandbox could not produce a cancellation, so this rule
is unverified against real data (DESIGN §7.7).
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from purser import crypto
from purser.core import ledger as core
from purser.models import Account, RawFetch, ShareMovement, ShareMovementResolution

SOURCE = "plaid"
QUANTITY_PLACES = Decimal("0.000001")  # share_movements.quantity, NUMERIC(20,6)
PRICE_PLACES = Decimal("0.000001")  # share_movements.price, NUMERIC(20,6)
MONEY_PLACES = Decimal("0.0001")  # amount and fees, NUMERIC(20,4)
CANCEL = "cancel"
UNRESOLVED = "unresolved_cancel"
TRADES = ("buy", "sell")
# A person's resolutions (``share_movement_resolutions.action``).
RESOLVE_CANCELS = "cancels"
RESOLVE_CASH_ONLY = "cash_only"
RESOLVE_ACKNOWLEDGED = "acknowledged"

# Outcomes of ``record``.
CREATED = "created"
EXISTS = "exists"


def identity(provider_id: str) -> str:
    """The stored identity of the movement of Plaid row ``provider_id``."""
    digest = hashlib.sha256(f"{SOURCE}-movement|{provider_id}".encode()).hexdigest()
    return crypto.keyed_hash(digest)


def _stored(value: Any, places: Decimal) -> Decimal | None:
    """A decimal string rounded half-even to the column's scale: the only
    place a provider's figure is rounded (the spike saw 18 fractional digits
    in quantities)."""
    if value is None:
        return None
    return Decimal(str(value)).quantize(places, rounding=ROUND_HALF_EVEN)


def _day(value: Any) -> date:
    return date.fromisoformat(str(value))


def _instant(value: Any) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


def stored(session: Session, provider_id: str) -> ShareMovement | None:
    """The movement already recorded for Plaid row ``provider_id``, if any."""
    return session.execute(
        select(ShareMovement).where(ShareMovement.identity_hash == identity(provider_id))
    ).scalar_one_or_none()


@dataclass(frozen=True)
class CancelTarget:
    """The movement a cancellation takes back."""

    movement: ShareMovement


def resolve_cancel(session: Session, account: Account, spec: dict[str, Any]) -> CancelTarget | None:
    """The movement a cancel row cancels, when it is on ``account``, not
    itself a cancellation, not cancelled already, and the economics agree;
    None otherwise (the cancellation stays unresolved)."""
    cancels = spec.get("cancels")
    if not isinstance(cancels, str) or not cancels:
        return None
    target = session.execute(
        select(ShareMovement).where(
            ShareMovement.identity_hash == identity(cancels),
            ShareMovement.account_id == account.id,
        )
    ).scalar_one_or_none()
    if target is None or target.kind == CANCEL:
        return None
    if cancelled(session, target.id):
        return None
    amount = _stored(spec.get("amount"), MONEY_PLACES)
    if (
        amount is not None
        and amount != 0
        and (target.amount is None or amount != -Decimal(target.amount))
    ):
        return None
    quantity = _stored(spec.get("quantity"), QUANTITY_PLACES)
    if quantity is not None and quantity != 0 and abs(quantity) != abs(Decimal(target.quantity)):
        return None
    ref = spec.get("security_ref")
    if ref is not None and target.security_ref is not None and ref != target.security_ref:
        return None
    return CancelTarget(target)


def record(
    session: Session,
    *,
    account: Account,
    raw_fetch: RawFetch,
    spec: dict[str, Any],
    cancel: CancelTarget | None = None,
) -> str:
    """Record the movement ``spec`` (the account set's ``movement`` row key)
    once: ``created``, or ``exists`` when its identity is already stored.
    A cancellation is recorded resolved (``cancel`` given) or unresolved.
    An append-only insert; a concurrent import of the same row loses quietly
    to the unique identity."""
    provider_id = str(spec["provider_id"])
    kind = str(spec["kind"])
    review = spec.get("review")
    cancels_id = None
    if kind == CANCEL:
        if cancel is not None:
            quantity = -Decimal(cancel.movement.quantity)
            cancels_id = cancel.movement.id
            review = None
        else:
            quantity = Decimal(0)
            review = UNRESOLVED
    else:
        stored = _stored(spec["quantity"], QUANTITY_PLACES)
        assert stored is not None
        quantity = stored
        if quantity == 0:
            # Rounding a tiny quantity to the column's six places leaves
            # nothing: no movement (the share count does not change at the
            # stored scale), and no row that would break the sign CHECK.
            return EXISTS
    amount = _stored(spec.get("amount"), MONEY_PLACES)
    values = {
        "account_id": account.id,
        "kind": kind,
        "occurred_on": _day(spec["occurred_on"]),
        "occurred_at": _instant(spec.get("occurred_at")),
        "posted_on": _day(spec["posted_on"]),
        "symbol": str(spec.get("symbol") or "UNKNOWN"),
        "security_ref": spec.get("security_ref"),
        "quantity": quantity,
        "price": _stored(spec.get("price"), PRICE_PLACES)
        if spec.get("price") is not None and Decimal(str(spec["price"])) >= 0
        else None,
        "amount": core.quantize(amount) if amount is not None else None,
        "fees": _stored(spec.get("fees"), MONEY_PLACES),
        "currency": spec.get("currency"),
        "provider_type": spec.get("type"),
        "provider_subtype": spec.get("subtype"),
        "cash_identity": cash_identity(provider_id),
        "cancels_id": cancels_id,
        "review": review,
        "source": SOURCE,
        "identity_hash": identity(provider_id),
        "raw_fetch_id": raw_fetch.id,
    }
    inserted = session.execute(
        insert(ShareMovement)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["identity_hash"])
        .returning(ShareMovement.id)
    ).first()
    return CREATED if inserted is not None else EXISTS


def cash_identity(provider_id: str) -> str:
    """The stored identity of the cash row Plaid row ``provider_id`` gives
    (``transactions.content_hash``): how a movement finds its cash row."""
    from purser.feed.providers import plaid as plaid_provider

    return plaid_provider.row_identity(f"{SOURCE}|{provider_id}")


def cash_row_id(session: Session, movement: ShareMovement) -> uuid.UUID | None:
    """The row that carries ``movement``'s cash now: the live head of the
    bank line Plaid's id gives (followed through corrections, a void's
    successor and a purge and replay, which re-land the line under the same
    identity), or None when no cash row was imported (none carried cash, it
    waits, or it is held) or the line is voided. What slice 3 reads."""
    from purser import lineage, voids
    from purser.models import Transaction

    original = session.execute(
        select(Transaction.id).where(Transaction.content_hash == movement.cash_identity)
    ).scalar_one_or_none()
    if original is None:
        return None
    head = lineage.current_rows(session, {original})[original]
    if voids.voided_ids(session, [head]):
        return None
    return head


def _head_clause() -> Any:
    """SQL: the enclosing resolution is the head of its chain (no later
    resolution supersedes it)."""
    from sqlalchemy import exists
    from sqlalchemy.orm import aliased

    later = aliased(ShareMovementResolution)
    return ~exists().where(later.supersedes_id == ShareMovementResolution.id)


def cancelled(session: Session, movement_id: uuid.UUID) -> bool:
    """Whether a cancellation already takes ``movement_id`` back: a resolved
    cancellation row, or a person's current resolution naming it."""
    if (
        session.execute(
            select(ShareMovement.id).where(ShareMovement.cancels_id == movement_id)
        ).first()
        is not None
    ):
        return True
    return (
        session.execute(
            select(ShareMovementResolution.id).where(
                ShareMovementResolution.cancels_id == movement_id, _head_clause()
            )
        ).first()
        is not None
    )


def resolution(session: Session, movement_id: uuid.UUID) -> ShareMovementResolution | None:
    """A movement's current resolution: the head of its chain."""
    return session.execute(
        select(ShareMovementResolution).where(
            ShareMovementResolution.movement_id == movement_id, _head_clause()
        )
    ).scalar_one_or_none()


@dataclass(frozen=True)
class HeldCash:
    """What a cancel row's cash does at import, from its recorded movement:
    ``import_it`` and whether it takes the trade mark."""

    import_it: bool
    trade: bool


def cancel_cash(session: Session, spec: dict[str, Any]) -> HeldCash:
    """A cancel row's cash: imported when its cancellation was resolved (by
    the automatic rule, marked as the trade it takes back; by a person
    naming the movement, the same; by a person accepting it as cash only,
    plainly), held while it is unresolved."""
    movement = stored(session, str(spec["provider_id"]))
    if movement is None:
        return HeldCash(import_it=False, trade=False)
    target_id = movement.cancels_id
    if target_id is None:
        decided = resolution(session, movement.id)
        if decided is None:
            return HeldCash(import_it=False, trade=False)
        if decided.action != RESOLVE_CANCELS:
            return HeldCash(import_it=True, trade=False)
        target_id = decided.cancels_id
    target = session.get(ShareMovement, target_id)
    return HeldCash(import_it=True, trade=target is not None and target.kind in TRADES)


def review_counts(
    session: Session, account_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, int]]:
    """Per account, the movements a person should see, by reason (an
    unresolved cancellation, a movement with no type or no security)."""
    if not account_ids:
        return {}
    from sqlalchemy import func

    out: dict[uuid.UUID, dict[str, int]] = {}
    for account_id, review, count in session.execute(
        select(ShareMovement.account_id, ShareMovement.review, func.count())
        .where(
            ShareMovement.account_id.in_(account_ids),
            ShareMovement.review.is_not(None),
            ~unresolved_clause_excluded(),
        )
        .group_by(ShareMovement.account_id, ShareMovement.review)
    ):
        out.setdefault(account_id, {})[str(review)] = int(count)
    return out


def unresolved_clause_excluded() -> Any:
    """SQL: the enclosing ``share_movements`` row has a person's resolution
    (it is no longer to review)."""
    from sqlalchemy import exists

    return exists().where(ShareMovementResolution.movement_id == ShareMovement.id)


# ---------------------------------------------------------------------------
# A person's resolutions (D6)
# ---------------------------------------------------------------------------


class ResolutionError(ValueError):
    """A resolution that cannot be made (422), with what to do instead."""


def _open_review(session: Session, account_id: uuid.UUID) -> list[ShareMovement]:
    return list(
        session.execute(
            select(ShareMovement)
            .where(
                ShareMovement.account_id == account_id,
                ShareMovement.review.is_not(None),
                ~unresolved_clause_excluded(),
            )
            .order_by(ShareMovement.occurred_on, ShareMovement.created_at, ShareMovement.id)
        ).scalars()
    )


def _candidates(session: Session, cancel: ShareMovement) -> list[ShareMovement]:
    """Movements an unresolved cancellation may name: on its account, no
    cancellation themselves, not cancelled already, of the same security when
    both state one, dated no later than it and at most 90 days before."""
    rows = session.execute(
        select(ShareMovement)
        .where(
            ShareMovement.account_id == cancel.account_id,
            ShareMovement.kind != CANCEL,
            ShareMovement.occurred_on <= cancel.occurred_on,
            ShareMovement.occurred_on >= core.days_before(cancel.occurred_on, 90),
        )
        .order_by(ShareMovement.occurred_on.desc(), ShareMovement.id)
        .limit(50)
    ).scalars()
    return [
        m
        for m in rows
        if not cancelled(session, m.id)
        and (
            cancel.security_ref is None
            or m.security_ref is None
            or m.security_ref == cancel.security_ref
        )
    ][:10]


def _brief(m: ShareMovement) -> dict[str, Any]:
    return {
        "id": str(m.id),
        "kind": m.kind,
        "occurred_on": m.occurred_on.isoformat(),
        "posted_on": m.posted_on.isoformat(),
        "symbol": m.symbol,
        "quantity": str(m.quantity),
        "amount": str(m.amount) if m.amount is not None else None,
        "provider_type": m.provider_type,
        "provider_subtype": m.provider_subtype,
    }


def _resolved(session: Session, account_id: uuid.UUID) -> list[ShareMovement]:
    return list(
        session.execute(
            select(ShareMovement)
            .where(
                ShareMovement.account_id == account_id,
                ShareMovement.review.is_not(None),
                unresolved_clause_excluded(),
            )
            .order_by(ShareMovement.occurred_on, ShareMovement.created_at, ShareMovement.id)
        ).scalars()
    )


def to_review(
    session: Session, account_id: uuid.UUID, *, include_resolved: bool = False
) -> list[dict[str, Any]]:
    """The account's movements a person should look at, each with what it
    may be resolved as (``actions``) and, for a cancellation, the movements
    it may name; with ``include_resolved``, the ones resolved already too,
    each with its current ``resolution`` (a person may change it)."""
    out = []
    held = _open_review(session, account_id)
    done = _resolved(session, account_id) if include_resolved else []
    for movement in sorted([*held, *done], key=lambda m: (m.occurred_on, m.created_at, str(m.id))):
        item = {**_brief(movement), "review": movement.review}
        current = resolution(session, movement.id)
        if current is not None:
            item["resolution"] = {
                "action": current.action,
                "cancels_id": str(current.cancels_id) if current.cancels_id else None,
            }
        if movement.review == UNRESOLVED:
            item["actions"] = [RESOLVE_CANCELS, RESOLVE_CASH_ONLY]
            item["candidates"] = [
                _brief(m)
                for m in _candidates(session, movement)
                if current is None or m.id != current.cancels_id
            ]
            if current is not None and current.cancels_id is not None:
                named = session.get(ShareMovement, current.cancels_id)
                if named is not None:
                    item["candidates"].insert(0, _brief(named))
        else:
            item["actions"] = [RESOLVE_ACKNOWLEDGED]
            item["candidates"] = []
        out.append(item)
    return out


def resolve(
    session: Session,
    *,
    account_id: uuid.UUID,
    movement_id: uuid.UUID,
    action: str,
    cancels_id: uuid.UUID | None,
    note: str | None,
    actor_token_id: uuid.UUID | None,
    change: bool = False,
) -> dict[str, Any]:
    """Record a person's resolution of a movement held for review: a new row,
    never an edit (append-only). An unresolved cancellation either names the
    movement it cancels (``cancels``: then neither counts, and its cash row
    imports as the opposite-sign row, marked as the trade it takes back) or
    is accepted as cash only (``cash_only``: its cash row imports as
    stated). Any other movement held for review is ``acknowledged``. A held
    cash row lands at once on an account whose opening cash is set (or with
    the account's history, later), from the fetch the movement came in.

    ``change``: the movement is resolved already and this resolution
    supersedes the current one (a person changed their mind): the same
    refusals, and nothing in the ledger moves (the cash row is the same row
    whichever way a cancellation is resolved). Audited
    ``share_movement.resolve``."""
    from purser import audit
    from purser.feed import importer, opening_cash
    from purser.holdings import projection

    account = projection.lock_account(session, account_id)
    movement = session.execute(
        select(ShareMovement).where(
            ShareMovement.id == movement_id, ShareMovement.account_id == account.id
        )
    ).scalar_one_or_none()
    if movement is None:
        raise ResolutionError(f"no share movement {movement_id} on {account.path}")
    if movement.review is None:
        raise ResolutionError("this movement is not held for review")
    current = resolution(session, movement.id)
    if current is not None and not change:
        raise ResolutionError("this movement was already resolved; pass change to change it")
    if current is None and change:
        raise ResolutionError("this movement is not resolved yet: resolve it first")
    allowed = (
        (RESOLVE_CANCELS, RESOLVE_CASH_ONLY)
        if movement.review == UNRESOLVED
        else (RESOLVE_ACKNOWLEDGED,)
    )
    if action not in allowed:
        raise ResolutionError(f"a {movement.review} movement is resolved as {' or '.join(allowed)}")
    target = None
    if action == RESOLVE_CANCELS:
        if cancels_id is None:
            raise ResolutionError("name the movement it cancels (cancels_id)")
        target = session.get(ShareMovement, cancels_id)
        named_now = current is not None and current.cancels_id == cancels_id
        if (
            target is None
            or target.account_id != account.id
            or target.kind == CANCEL
            or target.id == movement.id
            or (cancelled(session, target.id) and not named_now)
        ):
            raise ResolutionError(
                "cancels_id must name a movement on the same account that is no "
                "cancellation and is not cancelled already"
            )
    elif cancels_id is not None:
        raise ResolutionError("cancels_id goes only with action cancels")
    row = ShareMovementResolution(
        movement_id=movement.id,
        action=action,
        cancels_id=target.id if target is not None else None,
        supersedes_id=current.id if current is not None else None,
        note=note,
        actor_token_id=actor_token_id,
    )
    session.add(row)
    session.flush()
    landed = 0
    if (
        current is None
        and movement.kind == CANCEL
        and opening_cash.get(session, account.id) is not None
    ):
        landed = importer.import_one_row(session, account, movement)
        opening_cash.reseat(session, account.id, skip_locked=False)
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="share_movement.resolve",
        entity_type="account",
        entity_id=account.id,
        after={
            "movement_id": str(movement.id),
            "review": movement.review,
            "action": action,
            "cancels_id": str(target.id) if target is not None else None,
            "supersedes_id": str(current.id) if current is not None else None,
            "cash_rows_imported": landed,
        },
    )
    return {
        "movement_id": str(movement.id),
        "action": action,
        "cancels_id": str(target.id) if target is not None else None,
        "supersedes_id": str(current.id) if current is not None else None,
        "cash_rows_imported": landed,
    }


def resolved_counts(session: Session, account_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Per account, how many held movements a person resolved (each may be
    changed: the Connections page lists them)."""
    if not account_ids:
        return {}
    from sqlalchemy import func

    return {
        account_id: int(count)
        for account_id, count in session.execute(
            select(ShareMovement.account_id, func.count())
            .where(
                ShareMovement.account_id.in_(account_ids),
                ShareMovement.review.is_not(None),
                unresolved_clause_excluded(),
            )
            .group_by(ShareMovement.account_id)
        )
    }
