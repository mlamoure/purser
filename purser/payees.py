"""Completing a payee from the ones the ledger has (#1591, decision 431, DESIGN §9).

Payee names are encrypted at rest (decision 36), so the names come from the
search text cache; until it is built (and in a process that never builds one)
each call decrypts them. Counts, dates and categories are SQL's, read on
every call, so a void or a correction shows at once.

A **use** is a row the register shows today: pending, posted, or a manual
transaction waiting for its bank row, dated on or before the ledger day. A
plan is not a use, and neither is a voided, corrected or replaced row, nor
one still under the name Purser gave it (:func:`_named_by_purser`). A payee
with no use is not offered.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import ColumnElement, and_, exists, func, select, union_all
from sqlalchemy.orm import Session

from purser import categorize, clock, hand_entries, voids
from purser.core.search_query import fold, word_start
from purser.db import id_in
from purser.ledger import CAPITAL_PATH, OPENING_PATH, REVALUATION_PATH, resolve_account
from purser.lineage import chain_head_clause
from purser.models import (
    Account,
    AccountReconciliation,
    BrokerageTrueUp,
    Payee,
    Posting,
    Transaction,
)
from purser.search import textcache


@dataclass
class Completion:
    """One payee and its uses across the ledger."""

    payee: str
    starts_at: int  # 0: the text starts the name, else a later word of it
    ids: list[uuid.UUID] = field(default_factory=list)  # the payee and those merged into it
    count: int = 0
    in_account: int = 0
    last_used: date = date.min
    category: str | None = None


def _names(session: Session, typed: str) -> dict[uuid.UUID, tuple[str, int]]:
    """``{payee id: (name, where the text starts it)}`` of every match."""
    store = textcache.ready()
    if store is not None:
        return store.payee_starts(session, typed)
    return {
        payee_id: (name, at)
        for payee_id, name in session.execute(select(Payee.id, Payee.name))
        if (at := word_start(fold(name), typed)) is not None
    }


def _survivors(session: Session) -> dict[uuid.UUID, uuid.UUID]:
    """``{merged payee: the payee it now is}`` (a retroactive rename)."""
    into: dict[uuid.UUID, uuid.UUID] = {
        payee_id: target
        for payee_id, target in session.execute(
            select(Payee.id, Payee.merged_into_id).where(Payee.merged_into_id.is_not(None))
        )
        if target is not None
    }

    def last(payee_id: uuid.UUID) -> uuid.UUID:
        seen = {payee_id}
        while (target := into.get(payee_id)) is not None and target not in seen:
            seen.add(target)
            payee_id = target
        return payee_id

    return {payee_id: last(payee_id) for payee_id in into}


# Rows Purser makes itself, with the name it gave them. Those on the three
# system accounts are changes in value, money put in, starting balances and a
# file's opening balances, and their payee cannot be edited. A reconciliation's
# or a brokerage's balance adjustment is known by its record.
_NAMED = select(Transaction.stable_id, Transaction.payee_id)
_GENERATED = union_all(
    _NAMED.join(Posting, Posting.transaction_id == Transaction.id)
    .join(Account, Account.id == Posting.account_id)
    .where(Account.is_virtual, Account.path.in_((REVALUATION_PATH, CAPITAL_PATH, OPENING_PATH))),
    _NAMED.join(AccountReconciliation, AccountReconciliation.adjustment_tx_id == Transaction.id),
    _NAMED.join(BrokerageTrueUp, BrokerageTrueUp.transaction_id == Transaction.id),
).subquery()


def _named_by_purser() -> ColumnElement[bool]:
    """SQL: the enclosing query's row is a generated one, or a correction of
    one, still under the name Purser gave it. A person who gives an adjustment
    another payee makes it a use of theirs."""
    return exists().where(
        _GENERATED.c.stable_id == Transaction.stable_id,
        _GENERATED.c.payee_id == Transaction.payee_id,
    )


def _count_uses(
    session: Session, offered: dict[uuid.UUID, Completion], account: Account | None
) -> None:
    """Fill in the counts and the last day; ``offered`` is by payee id, a
    merged payee's id naming its survivor's completion."""
    uses = select(Transaction.payee_id, func.count(), func.max(Transaction.date)).where(
        # Past this many, counting every payee is faster than sending their ids.
        id_in(Transaction.payee_id, offered)
        if len(offered) <= 500
        else Transaction.payee_id.is_not(None),
        Transaction.date <= clock.ledger_today(),
        Transaction.superseded_by.is_(None),
        Transaction.is_reversal.is_(False),
        chain_head_clause(),
        ~voids.voided_clause(),
        ~_named_by_purser(),
    )
    # Two reads, not one OR: with it Postgres gives up the parallel scan and
    # counting every payee takes three times as long.
    for status in (
        Transaction.status.in_(("pending", "posted")),
        and_(Transaction.status == "expected", hand_entries.hand_entry_clause()),
    ):
        rows = uses.where(status).group_by(Transaction.payee_id)
        for payee_id, count, last_used in session.execute(rows):
            if payee_id in offered:
                completion = offered[payee_id]
                completion.count += count
                completion.last_used = max(completion.last_used, last_used)
        if account is None:
            continue
        # Joined on its legs, so a row with two legs there weighs twice: this
        # only orders the list.
        here = rows.join(Posting, Posting.transaction_id == Transaction.id).where(
            Posting.account_id == account.id
        )
        for payee_id, count, _ in session.execute(here):
            if payee_id in offered:
                offered[payee_id].in_account += count


def complete(
    session: Session, *, q: str = "", account_ref: str | None = None, limit: int = 8
) -> list[Completion]:
    """The payees whose name, or a word of it, starts with ``q``, folded as
    search folds text; with no ``q``, every payee. With an account, the
    payees used there come first. Then the names ``q`` starts, the most used
    (in the account, then anywhere), the latest and the name."""
    account = resolve_account(session, account_ref) if account_ref is not None else None
    typed = fold(q)
    if q.strip() and not typed:
        return []  # punctuation alone starts no word
    survivors = _survivors(session)
    offered: dict[uuid.UUID, Completion] = {
        payee_id: Completion(name, at, [payee_id])
        for payee_id, (name, at) in _names(session, typed).items()
        if payee_id not in survivors  # offered under the name it was given
    }
    for merged, survivor in survivors.items():
        if survivor in offered:
            offered[merged] = offered[survivor]
            offered[survivor].ids.append(merged)
    if not offered:
        return []
    _count_uses(session, offered, account)

    used = {id(c): c for c in offered.values() if c.count}.values()
    page = sorted(
        used,
        key=lambda c: (
            not c.in_account,
            c.starts_at > 0,
            -c.in_account,
            -c.count,
            -c.last_used.toordinal(),
            c.payee.casefold(),
        ),
    )[:limit]
    if account is not None and not account.is_virtual:
        chosen = categorize.last_categories(session, [i for c in page for i in c.ids], account)
        for completion in page:
            latest = [chosen[i] for i in completion.ids if i in chosen]
            completion.category = max(latest)[1] if latest else None
    return page
