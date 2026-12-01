"""What an admin webhook knows about an event, and the filters it applies
(issue #1014, decision 184).

``build`` is the ``data`` object an admin webhook body carries beside the
stored ``payload``: for a type the MCP Events catalog serves, that type's
projection (``event_catalog``), read from the ledger as it is when the event
is served, so an admin webhook and an agent's subscription cannot disagree
about what "account" or "amount" means; for an event about a transaction,
the transaction's own facts beside it, payee and description included (an
admin chose the destination). A type the catalog does not serve has no
facts: ``data`` is empty.

``correction`` says, from plaintext ledger columns only, whether a
``transaction.posted`` event restates money that was already announced: a
correction pair's reversal or replacement (``reverses_id``: an edit, a void
of a posted row, a split or unsplit of one, a restore), or a row that
supersedes one whose own posting was announced (a backing row an unsplit or
an unlink brings back, a feed row that posts a pending someone had already
posted by hand). A pending row the bank posts under a new identity is not
one: its first posting is news.

``Filters`` are a subscription's conditions; ``matches`` applies them to
``data``. An event that does not carry the fact a filter tests does not
match. This module reads; it never writes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from purser import event_catalog
from purser.core import search_query
from purser.models import Account, Event, Payee, Posting, Transaction

# Bounds on what a subscription may hold (#1014): checked on create and edit.
MAX_TEXT_TERMS = 10
MAX_TEXT_TERM_CHARS = 100
MAX_PATH_CHARS = 255
MAX_AMOUNT = Decimal("1000000000000")  # NUMERIC(20,4) holds 16 integer digits

DIRECTIONS = ("in", "out")
CORRECTION_PARTS = ("reversal", "replacement", "restatement")
_MAX_HOPS = 64  # a correction chain is a handful of rows long


@dataclass(frozen=True)
class Filters:
    """A subscription's conditions; every one given must hold."""

    account: str | None = None
    category: str | None = None
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    direction: str | None = None
    text: tuple[str, ...] = ()

    def empty(self) -> bool:
        return self == Filters()

    def as_json(self) -> dict[str, Any]:
        """The stored and returned shape: only what is set, amounts as
        decimal strings."""
        out: dict[str, Any] = {}
        if self.account is not None:
            out["account"] = self.account
        if self.category is not None:
            out["category"] = self.category
        if self.min_amount is not None:
            out["min_amount"] = str(self.min_amount)
        if self.max_amount is not None:
            out["max_amount"] = str(self.max_amount)
        if self.direction is not None:
            out["direction"] = self.direction
        if self.text:
            out["text"] = list(self.text)
        return out

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Filters:
        """The stored shape back (it was validated when it was written)."""
        return cls(
            account=raw.get("account"),
            category=raw.get("category"),
            min_amount=Decimal(raw["min_amount"]) if raw.get("min_amount") is not None else None,
            max_amount=Decimal(raw["max_amount"]) if raw.get("max_amount") is not None else None,
            direction=raw.get("direction"),
            text=tuple(raw.get("text") or ()),
        )


# -- the facts -----------------------------------------------------------------


# The rows of a correction chain, newest first, from a row's reverses_id
# back to the chain's first row: one query, at most _MAX_HOPS deep.
_CHAIN = text(
    """
    WITH RECURSIVE chain(id, depth) AS (
      SELECT reverses_id, 1 FROM transactions WHERE id = :tx AND reverses_id IS NOT NULL
      UNION ALL
      SELECT t.reverses_id, c.depth + 1 FROM chain c JOIN transactions t ON t.id = c.id
      WHERE t.reverses_id IS NOT NULL AND c.depth < :hops
    )
    SELECT id FROM chain ORDER BY depth
    """
)

# Every earlier row of a bank line's lineage: back along reverses_id (a
# correction's reversal and the row it corrected) and along superseded_by
# (rows this one replaced: a pending the bank posted, a merged original), at
# most _MAX_HOPS deep; the outer LIMIT stops the walk one row past
# _MAX_LINEAGE, so a cut is seen.
_LINEAGE = text(
    """
    WITH RECURSIVE lineage(id, depth) AS (
      SELECT CAST(:tx AS uuid), 0
      UNION
      SELECT x.id, l.depth + 1 FROM lineage l
      CROSS JOIN LATERAL (
        SELECT t.reverses_id AS id FROM transactions t
         WHERE t.id = l.id AND t.reverses_id IS NOT NULL
        UNION
        SELECT p.id FROM transactions p WHERE p.superseded_by = l.id
      ) x
      WHERE l.depth < :hops
    )
    SELECT id, depth FROM lineage WHERE id <> CAST(:tx AS uuid) LIMIT :rows
    """
)

# For the earlier rows: whether this subscription has a delivery row (any
# status: sent, waiting or given up) for a transaction.posted event of any
# of them, and when the first of them posted. Probes events by
# (entity_id, type), then the (subscription_id, event_id) unique.
_HISTORY = text(
    """
    SELECT
      EXISTS (
        SELECT 1 FROM events e
        JOIN webhook_deliveries d ON d.event_id = e.id AND d.subscription_id = :sub
        WHERE e.entity_id = ANY(:ids) AND e.type = 'transaction.posted'
      ),
      (SELECT min(e.at) FROM events e
        WHERE e.entity_id = ANY(:ids) AND e.type = 'transaction.posted'),
      now()
    """
)
_MAX_LINEAGE = 256
# A correction is news only for a row first posted this recently: no longer
# than the delivery log's retention floor (PURSER_DELIVERY_RETENTION_DAYS,
# at least 7), so the log can still say whether the webhook was told.
NEWS_WINDOW = timedelta(days=7)

_ALL_ZERO = text(
    "SELECT coalesce(bool_and(amount = 0), true) FROM postings WHERE transaction_id = :tx"
)


def correction(session: Session, tx_id: uuid.UUID | None) -> dict[str, str] | None:
    """Whether the transaction ``tx_id`` restates money already announced,
    and how: ``{"part": reversal | replacement | restatement, "corrects":
    <the row it corrects>}``, or None. Reads ``reverses_id``,
    ``superseded_by`` and event ids only, never an encrypted column, so it
    cannot fail on a value that does not decrypt. Two or three indexed
    queries."""
    if tx_id is None:
        return None
    chain = list(session.execute(_CHAIN, {"tx": tx_id, "hops": _MAX_HOPS}).scalars())
    if chain:
        # original <- reversal <- replacement <- reversal ... (the only writer
        # is ledger.reverse_and_replace_with_specs): a row an odd number of
        # hops from the chain's first row is a reversal (voids._is_reversal_leg).
        if len(chain) % 2 == 1:
            return {"part": "reversal", "corrects": str(chain[0])}
        # A replacement points at its reversal, the reversal at the row the
        # correction replaced.
        return {"part": "replacement", "corrects": str(chain[1])}
    predecessors = list(
        session.execute(
            select(Transaction.id)
            .where(Transaction.superseded_by == tx_id)
            .order_by(Transaction.id)
        ).scalars()
    )
    if predecessors:
        announced = session.execute(
            select(Event.entity_id)
            .where(
                Event.entity_id.in_(predecessors),
                Event.type == "transaction.posted",
            )
            .order_by(Event.entity_id)
            .limit(1)
        ).scalar_one_or_none()
        if announced is not None:
            return {"part": "restatement", "corrects": str(announced)}
    return None


def correction_is_news(
    session: Session,
    *,
    subscription_id: uuid.UUID,
    watching_since: datetime,
    tx_id: uuid.UUID,
    part: str,
) -> bool:
    """Whether a correction of a row is news to a webhook that does not take
    every correction (#1014 review). A webhook announces a row once, when it
    first matches, if the row was first posted after the webhook started
    watching and within the last NEWS_WINDOW:

    - a reversal never is (it takes the old version back);
    - a replacement whose amounts are all zero (a void's) never is:
      ``transaction.voided`` says it;
    - a replacement or restatement is news only when this webhook has no
      delivery row for an earlier row of the lineage, the lineage's first
      ``transaction.posted`` is at or after ``watching_since``, and that
      first posting is within NEWS_WINDOW of now;
    - a lineage the walk cannot finish (past _MAX_HOPS steps or
      _MAX_LINEAGE rows) is an old or much-edited row: not news.

    Three queries at most, plaintext columns only."""
    if part == "reversal":
        return False
    if session.execute(_ALL_ZERO, {"tx": tx_id}).scalar_one():
        return False
    rows = session.execute(
        _LINEAGE, {"tx": tx_id, "hops": _MAX_HOPS, "rows": _MAX_LINEAGE + 1}
    ).all()
    if len(rows) > _MAX_LINEAGE or any(depth >= _MAX_HOPS for _id, depth in rows):
        return False
    earlier = list({row_id for row_id, _depth in rows})
    if not earlier:
        return False  # nothing earlier: then it is no correction to judge
    told, first, now = session.execute(_HISTORY, {"sub": subscription_id, "ids": earlier}).one()
    if told or first is None:
        return False
    return bool(first >= watching_since and first >= now - NEWS_WINDOW)


def real_legs(session: Session, tx_id: uuid.UUID | None) -> list[tuple[str, Decimal]]:
    """The transaction's postings on real accounts, as (path, amount), summed
    per account: what direction and the amount bounds read when the event's
    account is a filter's (plaintext columns only)."""
    if tx_id is None:
        return []
    rows = session.execute(
        select(Account.path, func.sum(Posting.amount))
        .join(Account, Account.id == Posting.account_id)
        .where(Posting.transaction_id == tx_id, Account.is_virtual.is_(False))
        .group_by(Account.path)
        .order_by(Account.path)
    ).all()
    return [(str(path), Decimal(amount)) for path, amount in rows]


def _transaction_text(session: Session, tx_id: uuid.UUID | None) -> tuple[str | None, str | None]:
    """The row's payee name and description as stored now (both encrypted:
    a value that does not decrypt raises here, in the caller's savepoint)."""
    if tx_id is None:
        return None, None
    row = session.execute(
        select(Transaction.description, Payee.name)
        .outerjoin(Payee, Payee.id == Transaction.payee_id)
        .where(Transaction.id == tx_id)
    ).first()
    if row is None:
        return None, None
    return row[1], row[0]


_UNSET: Any = object()


def build(session: Session, event: Event, *, marked: Any = _UNSET) -> dict[str, Any]:
    """The ``data`` object of an admin webhook body for ``event``, as the
    ledger is now. Raises what reading raises (a value that does not
    decrypt): the caller decides what that means for the delivery.
    ``marked`` is ``correction`` already computed for this event."""
    event_type = event_catalog.get(event.type)
    if event_type is None:
        return {}
    data = dict(event_type.project(session, event))
    if event.entity_type == "transaction":
        facts = event_catalog.tx_facts(session, event.entity_id)
        payee, description = _transaction_text(session, event.entity_id)
        tx_date = session.execute(
            select(Transaction.date).where(Transaction.id == event.entity_id)
        ).scalar_one_or_none()
        additions: dict[str, Any] = {
            "transaction_id": str(event.entity_id) if event.entity_id else None,
            "date": tx_date.isoformat() if tx_date is not None else None,
            **facts,
            "payee": payee,
            "description": description,
        }
        for key, value in additions.items():
            # The projection's own value wins (a late bill's amount falls back
            # to the stored one when the row is gone, say).
            if data.get(key) is None:
                data[key] = value
    if event.type == "transaction.posted":
        data["correction"] = correction(session, event.entity_id) if marked is _UNSET else marked
    return data


# -- the filters --------------------------------------------------------------


def _catalog_filter(event_type: str, name: str) -> event_catalog.Filter | None:
    found = event_catalog.get(event_type)
    if found is None:
        return None
    return next((f for f in found.filters if f.name == name), None)


def _under(value: Any, path: str) -> bool:
    return isinstance(value, str) and (value == path or value.startswith(path + "."))


def amount_of_key(event_type: str) -> str:
    """The key the MCP Events ``min_amount`` filter reads for the type (a
    drift's difference, a variance), else ``amount``."""
    found = _catalog_filter(event_type, "min_amount")
    return found.keys[0] if found is not None and found.keys else "amount"


def amount_of(event_type: str, data: dict[str, Any]) -> Decimal | None:
    """The event's amount, under ``amount_of_key``."""
    value = data.get(amount_of_key(event_type))
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _signed_amount(
    filters: Filters,
    event_type: str,
    data: dict[str, Any],
    legs: list[tuple[str, Decimal]] | None,
) -> tuple[Decimal | None, bool]:
    """The amount direction and the bounds read, and whether the money only
    moved between the person's own accounts (then it is neither in nor out).

    With the transaction's real legs (an event about a transaction): under
    an account filter, the sum of the legs on that path or beneath it, so a
    transfer into checking is money in for ``account: assets.checking``; a
    transfer with every leg under the filter's path (``account: assets``),
    or any transfer with no account filter, is internal and its size is its
    amount's. Otherwise the event's own amount."""
    amount = amount_of(event_type, data)
    if not legs or amount_of_key(event_type) != "amount":
        return amount, False
    under = (
        legs
        if filters.account is None
        else [(path, value) for path, value in legs if _under(path, filters.account)]
    )
    if not under:
        return amount, False
    if len(under) == len(legs):
        # The legs the filter looks at are all the real legs: a transfer
        # between the person's own accounts nets to zero across them.
        internal = len(legs) > 1 and sum((v for _, v in legs), Decimal(0)) == 0
        return amount, internal
    return sum((v for _, v in under), Decimal(0)), False


def matches(
    filters: Filters,
    event_type: str,
    data: dict[str, Any],
    legs: list[tuple[str, Decimal]] | None = None,
) -> bool:
    """Whether an event with ``data`` passes every filter given. A filter the
    event carries no fact for does not match. ``legs`` are the transaction's
    real legs (``real_legs``) for an event about one."""
    if filters.account is not None:
        found = _catalog_filter(event_type, "account")
        if found is not None:
            if not found.matches(data, filters.account):
                return False
        elif not _under(data.get("account"), filters.account):
            return False
    if filters.category is not None:
        found = _catalog_filter(event_type, "category")
        if found is not None:
            if not found.matches(data, filters.category):
                return False
        elif not _under(data.get("category"), filters.category):
            return False
    if (
        filters.min_amount is not None
        or filters.max_amount is not None
        or filters.direction is not None
    ):
        amount, internal = _signed_amount(filters, event_type, data, legs)
        if amount is None:
            return False
        if filters.min_amount is not None and abs(amount) < filters.min_amount:
            return False
        if filters.max_amount is not None and abs(amount) > filters.max_amount:
            return False
        if filters.direction is not None and internal:
            return False
        if filters.direction == "in" and not amount > 0:
            return False
        if filters.direction == "out" and not amount < 0:
            return False
    if filters.text:
        haystack = [
            search_query.fold(value)
            for value in (data.get("payee"), data.get("description"))
            if isinstance(value, str) and value
        ]
        if not haystack:
            return False
        terms = [search_query.fold(term) for term in filters.text]
        if not any(term and term in text for term in terms for text in haystack):
            return False
    return True
