"""Share movements a provider states (issue #688 slice 2, DESIGN §7.7).

A Plaid investment transaction that moves shares becomes one row of the
append-only ``share_movements`` table: its kind (``buy``, ``sell``,
``transfer_in``, ``transfer_out``, ``split``, ``adjustment``), the signed
quantity, the price, the provider's cash amount and its fees as separate
evidence (the Sandbox spike saw a trade's amount without its fee), both dates
and the security. They are facts, not ``position_events`` (decision 88), and
no balance or share count reads them. Investment performance reads the
transfers in and out, and the cancellations, to count shares that moved with
no cash as money added or withdrawn (``investments.series``, decision 343).

Identity is the keyed hash of ``plaid-movement|<Plaid's row id>``, UNIQUE, so
a re-import, a repeated full-window pull or an archive replay adds nothing.

Cancellations: a Plaid ``cancel`` row is recorded as Plaid states it, like
any row (decision 193): ``kind = 'cancel'``, the quantity Plaid states (0
when none) and ``cancels_ref``, Plaid's ``cancel_transaction_id``. The link
to the movement it cancels is not stored as an id: a reader finds it by
``identity(cancels_ref)`` on the same account. Its cash row imports as
stated, like any row. The Sandbox could not produce a cancellation (DESIGN
§7.7).
"""

import hashlib
import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from purser import crypto
from purser.core import ledger as core
from purser.models import Account, RawFetch, ShareMovement

SOURCE = "plaid"
QUANTITY_PLACES = Decimal("0.0000000001")  # share_movements.quantity, NUMERIC(24,10)
PRICE_PLACES = Decimal("0.0000000001")  # share_movements.price, NUMERIC(24,10)
MONEY_PLACES = Decimal("0.0001")  # amount and fees, NUMERIC(20,4)
CANCEL = "cancel"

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


def record(
    session: Session,
    *,
    account: Account,
    raw_fetch: RawFetch,
    spec: dict[str, Any],
) -> str:
    """Record the movement ``spec`` (the account set's ``movement`` row key)
    once: ``created``, or ``exists`` when its identity is already stored.
    A cancellation keeps the quantity Plaid states (0 when none) and the
    Plaid id it names (``cancels_ref``). An append-only insert; a concurrent
    import of the same row loses quietly to the unique identity."""
    provider_id = str(spec["provider_id"])
    kind = str(spec["kind"])
    quantity = _stored(spec.get("quantity"), QUANTITY_PLACES) or Decimal(0)
    if kind != CANCEL and quantity == 0:
        # Rounding a tiny quantity to the column's ten places leaves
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
        "cancels_ref": spec.get("cancels") if kind == CANCEL else None,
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
    from purser.feed import envelope

    return envelope.stated_identity(f"{SOURCE}|{provider_id}")


def cash_row_id(session: Session, movement: ShareMovement) -> uuid.UUID | None:
    """The row that carries ``movement``'s cash now: the live head of the
    bank line Plaid's id gives (followed through corrections, a void's
    successor and a purge and replay, which re-land the line under the same
    identity), or None when no cash row was imported (none carried cash, it
    waits) or the line is voided. Nothing outside the tests
    reads it."""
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
