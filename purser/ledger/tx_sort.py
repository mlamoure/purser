"""The order of a register or search page (#1589, DESIGN §5 "Register order").

The default is decision 37's order, newest first. ``sort`` puts another
column first, by the value the flat row shows for it, and breaks its ties
newest first in either direction, so pages never overlap or skip a row. A row
with no value in the column comes last in either direction.

The database sorts: a row's amount and its category are read per selected row
by the sort key's own subquery. What SQL cannot order as a person reads it (a
payee's name, encrypted at rest; a category's name, folded as search folds it;
the cleared state, which is worked out, not stored) is handed to it as a rank
per payee, per category or per row. Only the page's rows are loaded.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date as date_type
from typing import Any, Literal

from sqlalchemy import (
    Integer,
    Select,
    and_,
    any_,
    bindparam,
    case,
    func,
    not_,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Session

from purser import balances
from purser.core import search_query
from purser.ledger.accounts import SYSTEM_TYPES
from purser.ledger.payees import displayed_names
from purser.models import Account, Posting

SortKey = Literal["date", "amount", "category", "cleared", "payee"]
SortDirection = Literal["asc", "desc"]

# Where a cleared sort puts a row: what still waits for the bank first. Every
# other row (cleared, or with no clearing mark) follows as one group.
_CLEARED_RANK = {"not_cleared": 0, "pending": 1}
_NOT_WAITING = 2


@dataclass(frozen=True)
class RegisterOrder:
    """One read's order, applied to any FROM that carries the transaction's
    ``id``, ``date``, ``created_at``, ``payee_id`` and ``split_account_id``."""

    sort: SortKey
    direction: SortDirection
    # The real account whose register is read; None across accounts.
    account_id: uuid.UUID | None = None
    # payee id, category id or row id (cleared) -> its place in the order.
    ranks: Mapping[uuid.UUID, int] | None = None
    # Every virtual account's id, for a key that tells a row's category lines
    # from its accounts: a join would read the accounts again for every row.
    virtual_ids: Sequence[uuid.UUID] = ()
    # The read names no account, nor a category: a transfer is money out.
    across: bool = False

    @property
    def is_default(self) -> bool:
        return self.sort == "date" and self.direction == "desc"

    def apply(self, stmt: Select[Any], row: Any, *, history: Any = None) -> Select[Any]:
        if self.sort == "date":
            if history is not None:
                stmt = stmt.order_by(history.asc() if self.direction == "desc" else history.desc())
            if self.direction == "desc":
                return stmt.order_by(*balances.transaction_order_desc(row))
            return stmt.order_by(*balances.transaction_order_asc(row))
        key: Any
        if self.sort == "amount":
            key = _amount(row, self.account_id, self._virtual(), across=self.across)
        else:
            on = {
                "payee": row.payee_id,
                "category": _category(row, self._virtual()),
                "cleared": row.id,
            }[self.sort]
            ranks = _rank_table(self.ranks or {})
            stmt = stmt.outerjoin(ranks, ranks.c.id == on)
            key = ranks.c.rank
            if self.sort == "cleared":
                key = func.coalesce(key, _NOT_WAITING)
        key = key.desc() if self.direction == "desc" else key.asc()
        return stmt.order_by(key.nulls_last(), *balances.transaction_order_desc(row))

    def _virtual(self) -> Any:
        ids = bindparam("sort_virtual", list(self.virtual_ids), type_=ARRAY(PG_UUID(as_uuid=True)))
        return Posting.account_id == any_(ids)


def register_order(
    session: Session,
    sort: SortKey,
    direction: SortDirection,
    *,
    perspective: Account | None,
    today: date_type,
) -> RegisterOrder:
    """The order, with the ranks it needs read once. ``perspective`` is the
    account the read names; a category shows no side of its own."""
    account = None if perspective is None or perspective.is_virtual else perspective
    ranks: Mapping[uuid.UUID, int] | None = None
    virtual_ids: Sequence[uuid.UUID] = ()
    if sort == "payee":
        ranks = _payee_ranks(session)
    elif sort == "category":
        ranks = _category_ranks(session)
    elif sort == "cleared":
        ranks = _cleared_ranks(session, account, today)
    if sort == "category" or (sort == "amount" and account is None):
        virtual_ids = session.scalars(select(Account.id).where(Account.is_virtual)).all()
    return RegisterOrder(
        sort,
        direction,
        account.id if account is not None else None,
        ranks,
        virtual_ids,
        across=perspective is None,
    )


def _rank_table(ranks: Mapping[uuid.UUID, int]) -> Any:
    return (
        func.unnest(
            bindparam("sort_ids", list(ranks), type_=ARRAY(PG_UUID(as_uuid=True))),
            bindparam("sort_ranks", list(ranks.values()), type_=ARRAY(Integer)),
        )
        .table_valued("id", "rank")
        .render_derived(name="sort_ranks")
    )


def _payee_ranks(session: Session) -> dict[uuid.UUID, int]:
    """Every payee's place by name, as search folds it (case and accents
    aside), then by the name as written. Names are encrypted at rest, so they
    are ordered here; a ledger has far fewer payees than rows."""
    names = {
        payee_id: (search_query.fold(name), name)
        for payee_id, name in session.execute(displayed_names())
    }
    place = {name: rank for rank, name in enumerate(sorted(set(names.values())))}
    return {payee_id: place[name] for payee_id, name in names.items()}


def _category_ranks(session: Session) -> dict[uuid.UUID, int]:
    """Every category's place by the name a client shows, folded as a payee's
    is, then by path: a rename changes the name and never the path, and two
    categories may share a name. A system account (``is_system_account``) has
    no place: a client labels its rows ("Value change", "Money put in") and
    never shows its name, so they sort with the rows that have no category."""
    names = sorted(
        (search_query.fold(name), path, category_id)
        for category_id, name, path in session.execute(
            select(Account.id, Account.name, Account.path).where(
                Account.is_virtual, Account.type.not_in(SYSTEM_TYPES)
            )
        )
    )
    return {category_id: rank for rank, (_, _, category_id) in enumerate(names)}


def _cleared_ranks(
    session: Session, account: Account | None, today: date_type
) -> dict[uuid.UUID, int]:
    """The rows whose shown side is not cleared or pending at the bank, from
    the one not-cleared set (``clearing.balance_sides``)."""
    from purser import clearing

    scope = (
        [account]
        if account is not None
        else session.scalars(select(Account).where(clearing.keeps_marks_clause()))
    )
    sides = clearing.balance_sides(session, [a for a in scope if clearing.keeps_marks(a)], today)
    if account is not None:
        return {row_id: _CLEARED_RANK[side.mark.status] for (row_id, _), side in sides.items()}
    # Across accounts a row shows one side: a transfer waiting on its other
    # side only does not read as waiting.
    rows = clearing._rows(session, {row_id for row_id, _ in sides})
    return {
        row_id: _CLEARED_RANK[mark.status]
        for row_id, row in rows.items()
        if (mark := clearing.from_perspective(row, None, sides)) is not None
    }


def _transfer(row: Any, virtual: Any) -> Any:
    """Whether the row is a transfer, over its grouped postings
    (``transfers.transfer_shape``): two real legs on different accounts that
    cancel, or a loan payment's with its one remainder line; never a split."""
    real = ~virtual
    outgoing = func.min(Posting.amount).filter(real)
    incoming = func.max(Posting.amount).filter(real)
    lines = func.count().filter(virtual)
    return and_(
        row.split_account_id.is_(None),
        func.count().filter(real) == 2,
        func.count(Posting.account_id.distinct()).filter(real) == 2,
        or_(
            and_(lines == 0, outgoing < 0, outgoing + incoming == 0),
            and_(
                lines == 1,
                incoming > 0,
                incoming < -outgoing,
                func.sum(Posting.amount).filter(virtual) == -(outgoing + incoming),
            ),
        ),
    )


def _amount(row: Any, account_id: uuid.UUID | None, virtual: Any, *, across: bool) -> Any:
    """The amount a client shows: the flat row's (``TransactionOut.from_model``)
    but, with no account named, a transfer as money out, by the rule a
    selection's totals add it (decision 437, ``tx_totals._totals``)."""
    if account_id is not None:
        return (
            select(func.sum(Posting.amount))
            .where(Posting.transaction_id == row.id, Posting.account_id == account_id)
            .scalar_subquery()
        )
    real = ~virtual
    own = func.min(Posting.amount).filter(real, Posting.account_id == row.split_account_id)
    outgoing = func.min(Posting.amount).filter(real)
    return (
        select(
            case(
                (own.is_not(None), own),
                (func.count().filter(real) == 1, outgoing),
                (_transfer(row, virtual), outgoing if across else -outgoing),
            )
        )
        .select_from(Posting)
        .where(Posting.transaction_id == row.id)
        .scalar_subquery()
    )


def _category(row: Any, virtual: Any) -> Any:
    """The id of the one category a client shows for the row. A split and a
    transfer have none: a loan payment carries its interest category
    (``category_path``), but clients show the other account."""
    category = func.array_agg(Posting.account_id).filter(virtual)[1]
    return (
        select(
            case((and_(func.count().filter(virtual) == 1, not_(_transfer(row, virtual))), category))
        )
        .select_from(Posting)
        .where(Posting.transaction_id == row.id, row.split_account_id.is_(None))
        .scalar_subquery()
    )
