"""What a selection of register rows adds up to (#1590)."""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, and_, case, cast, distinct, func, not_, null, or_, select
from sqlalchemy.orm import Session

from purser.db import id_in, id_not_in
from purser.ledger.accounts import resolve_account
from purser.ledger.tx_read import _cold_ids, _selected
from purser.models import Account, Posting, Transaction


@dataclass(frozen=True)
class SelectionTotals:
    count: int
    # (currency, total) of the rows that have an amount, by currency code.
    totals: list[tuple[str, Decimal]]
    # Rows counted but not added: void ones, and those with no flat amount.
    without_amount: int


def totals_of_rows(
    session: Session, row_ids: Collection[uuid.UUID], *, account_ref: str | None = None
) -> SelectionTotals:
    """The totals of these exact rows (current revisions: the caller resolves
    public ids), as ``account_ref``'s register shows their amounts."""
    perspective = resolve_account(session, account_ref) if account_ref is not None else None
    stmt = select(Transaction).where(id_in(Transaction.id, row_ids))
    return _totals(session, stmt, perspective)


def totals_of_filter(
    session: Session, *, excluded: Collection[uuid.UUID] = (), **filters: Any
) -> SelectionTotals:
    """The totals of every row ``search_transactions`` lists for the same
    ``filters`` (its keywords, but for paging), less the ``excluded`` rows."""
    found = _filtered(session, excluded, filters)
    return SelectionTotals(0, [], 0) if found is None else _totals(session, *found)


def rows_of_filter(
    session: Session, *, excluded: Collection[uuid.UUID] = (), **filters: Any
) -> list[uuid.UUID]:
    """The rows ``totals_of_filter`` adds up, by exact id."""
    found = _filtered(session, excluded, filters)
    return (
        [] if found is None else list(session.scalars(found[0].with_only_columns(Transaction.id)))
    )


def _filtered(
    session: Session, excluded: Collection[uuid.UUID], filters: dict[str, Any]
) -> tuple[Select[Transaction], Account | None] | None:
    """The rows ``filters`` list but for the ``excluded`` ones, and the
    account they are seen from. None selects nothing."""
    selected = _selected(session, **filters)
    if selected is None:
        return None
    stmt = selected.stmt
    if selected.text:
        if selected.store is not None:
            ids, left_out = selected.store.match(session, selected.text)
        else:
            ids, left_out = _cold_ids(session, stmt, selected.text), []
        if ids is not None:
            stmt = stmt.where(id_in(Transaction.id, ids))
        elif left_out:
            stmt = stmt.where(id_not_in(Transaction.id, left_out))
    if excluded:
        stmt = stmt.where(id_not_in(Transaction.id, excluded))
    return stmt, selected.perspective


def _totals(
    session: Session, stmt: Select[Transaction], perspective: Account | None
) -> SelectionTotals:
    """Count and add ``stmt``'s rows in the database.

    A row's amount is the one ``TransactionOut.from_model`` gives it (DESIGN
    §3.3): the perspective account's net movement; else a split's own leg;
    else the only real leg; else a transfer's outgoing side; else none. With
    no account named that side is money out, as every app lists it
    (``acrossAccountsRow`` in ``frontend/src/lib/transfers.ts``), where the
    API's row carries its size. ``tests/test_selection_totals.py`` holds the
    three to the same answer for every shape of postings. A void row moves nothing, so what a
    voided pending still shows is not added."""
    from purser.voids import voided_clause

    rows = stmt.with_only_columns(
        Transaction.id, Transaction.status, Transaction.split_account_id
    ).subquery("selected")
    real, virtual = not_(Account.is_virtual), Account.is_virtual
    own = and_(real, Posting.account_id == rows.c.split_account_id)
    amount, currency = Posting.amount, Posting.currency
    legs = (
        select(
            rows.c.id,
            rows.c.split_account_id,
            or_(rows.c.status == "void", voided_clause(rows.c.id)).label("void"),
            func.count().filter(real).label("reals"),
            func.count(distinct(Posting.account_id)).filter(real).label("real_accounts"),
            func.count().filter(virtual).label("virtuals"),
            func.min(amount).filter(real).label("low"),
            func.max(amount).filter(real).label("high"),
            func.sum(amount).filter(virtual).label("remainder"),
            func.sum(amount).filter(own).label("own"),
            # An account's postings are in its currency, and legs that make a
            # transfer balance in one, so any real leg's currency is the row's
            # unless the amount is one account's.
            func.min(currency).filter(real).label("currency"),
            func.min(currency).filter(own).label("own_currency"),
            *_side(perspective),
        )
        .select_from(rows)
        .outerjoin(Posting, Posting.transaction_id == rows.c.id)
        .outerjoin(Account, Account.id == Posting.account_id)
        .group_by(rows.c.id, rows.c.split_account_id, rows.c.status)
        .subquery("legs")
    )
    c = legs.c
    # core.transfer_shape: PLAIN, two real legs that cancel; SPLIT, a loan
    # payment whose one category leg carries the remainder.
    transfer = and_(
        c.split_account_id.is_(None),
        c.reals == 2,
        c.real_accounts == 2,
        or_(
            and_(c.virtuals == 0, c.low < 0, c.low + c.high == 0),
            and_(
                c.virtuals == 1,
                c.high > 0,
                c.high < -c.low,
                c.remainder == -(c.low + c.high),
            ),
        ),
    )
    flat = (
        select(
            case(
                (c.void, null()),
                (c.side.is_not(None), c.side),
                (c.own.is_not(None), c.own),
                (c.reals == 1, c.low),
                (transfer, c.low if perspective is None else -c.low),
            ).label("amount"),
            func.coalesce(c.side_currency, c.own_currency, c.currency).label("currency"),
        )
        .select_from(legs)
        .subquery("flat")
    )
    in_currency = case((flat.c.amount.is_not(None), flat.c.currency))
    totals: list[tuple[str, Decimal]] = []
    count = without = 0
    for code, rows_in, total in session.execute(
        select(in_currency, func.count(), func.sum(flat.c.amount)).group_by(in_currency)
    ):
        count += rows_in
        if code is None:
            without = rows_in
        else:
            totals.append((code.strip(), total))
    return SelectionTotals(count, sorted(totals), without)


def _side(perspective: Account | None) -> list[Any]:
    """The perspective account's net movement and its currency; a category
    has no side, as in the list."""
    if perspective is None or perspective.is_virtual:
        # Typed: a bare NULL is text to Postgres.
        return [
            cast(null(), Posting.amount.type).label("side"),
            cast(null(), Posting.currency.type).label("side_currency"),
        ]
    mine = Posting.account_id == perspective.id
    return [
        func.sum(Posting.amount).filter(mine).label("side"),
        func.min(Posting.currency).filter(mine).label("side_currency"),
    ]
