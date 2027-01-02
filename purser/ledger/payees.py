"""Payee resolution through the blind index (payee names are encrypted, #137)."""

from typing import Any

from sqlalchemy import Select, case, func, or_, select, text
from sqlalchemy.orm import Session, aliased

from purser import crypto
from purser.core import ledger as core
from purser.models import Payee


def name_index(name: str) -> str:
    return crypto.blind_index(core.normalize_payee(name))


def named_payees(name: str) -> Select[Payee]:
    return _named_payees(name_index(name))


def _named_payees(bidx: str) -> Select[Payee]:
    # Prefer the original identity, including aliases, when a name matches both.
    return (
        select(Payee)
        .where(
            or_(
                Payee.name_bidx == bidx,
                (Payee.merged_into_id.is_(None) & (Payee.display_name_bidx == bidx)),
            )
        )
        .order_by((Payee.name_bidx == bidx).desc(), Payee.id)
    )


def displayed_names() -> Any:
    """Select (id, encrypted label), including the survivor's override on its aliases."""
    survivor = aliased(Payee)
    return select(
        Payee.id,
        func.coalesce(
            case((Payee.merged_into_id.is_(None), Payee.display_name), else_=survivor.display_name),
            Payee.name,
        ),
    ).outerjoin(survivor, survivor.id == Payee.merged_into_id)


def resolve_payee(session: Session, name: str) -> Payee:
    bidx = name_index(name)
    statement = _named_payees(bidx)
    payee = session.scalars(statement).first()
    if payee is not None:
        return payee
    # A display correction takes a conflicting lock while checking name ownership.
    # Recheck under the same lock used by the insert so it cannot slip between them.
    session.execute(text("LOCK TABLE payees IN ROW EXCLUSIVE MODE"))
    payee = session.scalars(statement).first()
    if payee is None:
        payee = Payee(name=name, name_bidx=bidx)
        session.add(payee)
        session.flush()
    return payee
