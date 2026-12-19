"""Daily value and external-flow series of investment accounts (issue #1344,
decisions 342 and 343).

For each investment (brokerage) account in a scope and each day of a period,
the account's end-of-day value and the flows dated that day, as
``core.performance.Day`` rows a scope sums:

- **value**: what net worth gives the account (its postings summed over every
  row, plus the market value of its holdings set in effect), read through
  ``networth._postings_by_day`` and valued by ``networth._set_market_value``,
  the two rules net worth itself uses. A feed set is carried to the next.
- **start and leave**: an account with any feed snapshot starts on its first
  holdings set (before it, its holdings are unknown); a hand-tracked account
  on its first running balance or set. On its start day its money-added cash
  is ``added`` and the rest of its value ``joined``; share events that day
  are part of ``joined``. From its close date it is out of the scope: its
  value the day before leaves as a negative ``joined``.
- **cash flows**: each row's legs other than the account's, classed by the
  leg's account (``classify``): a real account (a transfer) or a category
  that means money from outside is ``added``; income ``income``; fees
  ``fees``; trades, true-ups, adjustments and uncategorized rows are inside
  (market gain); an opening balance after the start is ``joined``. Legs on
  another account of the same scope net out when the scope sums them.
- **a change of source**: the day an account's holdings set switches from
  the feed's to the hand-tracked projection (or back), the step between the
  two records' values, less what that day's share events explain, is
  ``joined``: the ledger holds two counts and cannot say why they differ.
- **shares without cash**: a hand-tracked event that moves shares with no
  cash (a vest, a buy funded from outside, a sale whose proceeds went
  elsewhere, a transfer out, a recount entered by a person or an agent) is
  ``added`` at the price the projection used that day, counted only on a day
  whose set in effect is the account's own manual projection. A Plaid
  ``transfer_in`` / ``transfer_out`` is ``added`` on the first feed set on or
  after it, at that set's value per share.

Computed on read, in a fixed number of statements whatever the period's
length (#610's pattern); the days are walked in Python.
"""

import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session, aliased

from purser import clock, networth
from purser import ledger as ledger_service
from purser.categorize import UNCATEGORIZED_PATHS
from purser.core import holdings as core
from purser.core import performance as perf
from purser.feed import movements as feed_movements
from purser.holdings import projection
from purser.holdings.cash import cash_amount
from purser.models import Account, HoldingsSnapshot, Position, ShareMovement

ZERO = Decimal(0)
ONE = Decimal(1)
MONEY = Decimal("0.0001")

Class = Literal["added", "joined", "income", "fees", "inside", "uncategorized"]

# Income categories that mean money from outside, not a return on what is
# held (owner's decision 2026-12-13, decision 343): every other income
# category on an investment account is return, as Quicken's ROI counts it, so
# a reinvested distribution never reads as a loss.
OUTSIDE_INCOME = (
    "income.salary",
    "income.employer_contributions",
    "income.gifts",
    "income.retirement",
)
UNCATEGORIZED = UNCATEGORIZED_PATHS
FEES = "expenses.fees"
INCOME = "income"


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + ".")


def classify(path: str, *, is_virtual: bool) -> Class:
    """What a leg on the account at ``path`` is, seen from an investment
    account on the other side of the row (decision 343)."""
    if not is_virtual:
        return "added"  # a transfer with another real account
    if path in UNCATEGORIZED:
        return "uncategorized"
    if path == ledger_service.SECURITIES_PATH:
        return "inside"  # trade cash, a marked trade, a true-up
    if path == ledger_service.BALANCE_ADJUSTMENTS_PATH:
        return "inside"  # a correction of the account's own cash
    if path == ledger_service.OPENING_PATH:
        return "joined"
    if path == ledger_service.SPLIT_CLEARING_PATH:
        return "added"
    if _under(path, FEES):
        return "fees"
    if _under(path, INCOME):
        if any(_under(path, outside) for outside in OUTSIDE_INCOME):
            return "added"
        return "income"
    return "added"  # spending from the account: money taken out


# ---------------------------------------------------------------------------
# The result
# ---------------------------------------------------------------------------


@dataclass
class AccountSeries:
    """One account's days, the opening day (``start - 1``) through ``end``,
    zero while it is outside the scope (before it starts, from its close)."""

    account_id: uuid.UUID
    starts_on: date | None
    closed_on: date | None
    days: list[perf.Day]
    uncategorized_in: Decimal = ZERO
    uncategorized_out: Decimal = ZERO
    uncategorized_rows: int = 0


@dataclass
class ScopeSeries:
    accounts: list[AccountSeries]
    series: perf.Series
    uncategorized_in: Decimal = ZERO
    uncategorized_out: Decimal = ZERO
    uncategorized_rows: int = 0
    first_value_day: date | None = None  # the first day the scope has a value


@dataclass
class _Flows:
    added: Decimal = ZERO
    joined: Decimal = ZERO
    income: Decimal = ZERO
    fees: Decimal = ZERO

    def add(self, kind: Class, amount: Decimal) -> None:
        if kind == "added":
            self.added += amount
        elif kind == "joined":
            self.joined += amount
        elif kind == "income":
            self.income += amount
        elif kind == "fees":
            self.fees += amount


@dataclass
class _Uncategorized:
    money_in: Decimal = ZERO
    money_out: Decimal = ZERO
    rows: set[uuid.UUID] = field(default_factory=set)


# ---------------------------------------------------------------------------
# Accounts and their start days
# ---------------------------------------------------------------------------


def investment_accounts(
    session: Session, account_ids: list[uuid.UUID] | None = None
) -> list[Account]:
    """The investment accounts of a scope: every brokerage account, or the
    ones named. Closed accounts included: their history counts."""
    stmt = select(Account).where(Account.type == "brokerage", Account.is_virtual.is_(False))
    if account_ids is not None:
        stmt = stmt.where(Account.id.in_(account_ids))
    return list(session.execute(stmt.order_by(Account.path)).scalars())


def start_days(session: Session, account_ids: list[uuid.UUID]) -> dict[uuid.UUID, date]:
    """Each account's first day with a value (decision 342): its first
    holdings set when it has ever had a feed snapshot (before that its
    holdings are unknown), else its first running balance or set."""
    if not account_ids:
        return {}
    rows = session.execute(
        text(
            """
SELECT a.id,
       (SELECT min(h.as_of) FROM holdings_snapshots h WHERE h.account_id = a.id),
       EXISTS (SELECT 1 FROM holdings_snapshots h
               WHERE h.account_id = a.id AND h.source = 'feed'),
       (SELECT min(r.date) FROM account_running_balances r WHERE r.account_id = a.id)
FROM accounts a WHERE a.id = ANY(:ids)
"""
        ),
        {"ids": account_ids},
    ).all()
    out: dict[uuid.UUID, date] = {}
    for account_id, first_set, has_feed, first_balance in rows:
        if has_feed:
            if first_set is not None:
                out[account_id] = first_set
            continue
        found = [d for d in (first_set, first_balance) if d is not None]
        if found:
            out[account_id] = min(found)
    return out


def first_value_day(session: Session, accounts: list[Account]) -> date | None:
    """The first day any of the accounts has a value (decision 342)."""
    found = start_days(session, [a.id for a in accounts]).values()
    return min(found) if found else None


# ---------------------------------------------------------------------------
# Cash flows
# ---------------------------------------------------------------------------

_LEGS = text(
    """
SELECT t.id, t.date, t.split_account_id, p.account_id, p.amount, a.path::text, a.is_virtual
FROM transactions t
JOIN postings p ON p.transaction_id = t.id
JOIN accounts a ON a.id = p.account_id
WHERE t.status IN ('pending', 'posted')
  AND t.date > :opening AND t.date <= :end
  AND t.id IN (SELECT p2.transaction_id FROM postings p2 WHERE p2.account_id = ANY(:ids))
"""
)


type Leg = tuple[Class, Decimal, str | None]


def _classed_legs(
    session: Session, account_ids: list[uuid.UUID], opening: date, end: date
) -> Iterator[tuple[uuid.UUID, uuid.UUID, date, list[Leg]]]:
    """For every live row in ``(opening, end]`` with a posting on one of the
    accounts (one statement), and each such account in it: the row, the
    account, its day and its classed parts, ``(class, amount seen from the
    account, the leg's path or None for the rest)``.

    For a posting on account ``A`` in row ``T``: when ``A`` is ``T``'s only
    real leg, or ``T``'s split account, ``A`` takes each virtual leg as the
    negative of its amount, classed by that leg's account, and the rest of
    its posting (the other real legs) is ``added``; otherwise ``A`` is one
    line of a row another account owns and its whole posting is ``added``.
    Performance's flows (``_cash_flows``) and the Tax tab's income (#1346)
    read this one rule."""
    scope = set(account_ids)
    by_tx: dict[uuid.UUID, list[tuple[date, uuid.UUID | None, uuid.UUID, Decimal, str, bool]]] = (
        defaultdict(list)
    )
    for tx_id, day, split_account, account_id, amount, path, virtual in session.execute(
        _LEGS, {"opening": opening, "end": end, "ids": account_ids}
    ):
        by_tx[tx_id].append((day, split_account, account_id, Decimal(amount), path, virtual))
    for tx_id, legs in by_tx.items():
        day, split_account = legs[0][0], legs[0][1]
        mine: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        for _d, _s, account_id, amount, _p, virtual in legs:
            if not virtual and account_id in scope:
                mine[account_id] += amount
        virtual_legs = [(amount, path) for _d, _s, _a, amount, path, v in legs if v]
        for account_id, amount in mine.items():
            others_real = any(not v and a != account_id for _d, _s, a, _amount, _p, v in legs)
            if others_real and split_account != account_id:
                yield tx_id, account_id, day, [("added", amount, None)]
                continue
            parts: list[Leg] = []
            rest = amount
            for leg_amount, path in virtual_legs:
                parts.append((classify(path, is_virtual=True), -leg_amount, path))
                rest += leg_amount
            if rest:
                parts.append(("added", rest, None))
            yield tx_id, account_id, day, parts


def _cash_flows(
    session: Session, account_ids: list[uuid.UUID], opening: date, end: date
) -> tuple[dict[tuple[uuid.UUID, date], dict[Class, Decimal]], dict[uuid.UUID, _Uncategorized]]:
    """Per (account, day), the classed amounts of every live row in
    ``(opening, end]`` with a posting on one of the accounts
    (``_classed_legs``)."""
    out: dict[tuple[uuid.UUID, date], dict[Class, Decimal]] = defaultdict(
        lambda: defaultdict(lambda: ZERO)
    )
    uncategorized: dict[uuid.UUID, _Uncategorized] = defaultdict(_Uncategorized)
    for tx_id, account_id, day, parts in _classed_legs(session, account_ids, opening, end):
        classes = out[(account_id, day)]
        for kind, amount, _path in parts:
            classes[kind] += amount
            if kind == "uncategorized":
                found = uncategorized[account_id]
                if amount > 0:
                    found.money_in += amount
                else:
                    found.money_out += amount
                found.rows.add(tx_id)
    return out, uncategorized


@dataclass(frozen=True)
class Income:
    """Dividends and interest on the accounts in ``(opening, end]``
    (``income.dividends`` and ``income.interest`` and their children, by
    decision 343's leg rule), and how many rows brought money in with no
    category (they could be an unrecorded dividend; never added)."""

    dividends: Decimal
    interest: Decimal
    uncategorized_rows: int


DIVIDENDS = "income.dividends"
INTEREST = "income.interest"


def dividends_and_interest(
    session: Session, account_ids: list[uuid.UUID], opening: date, end: date
) -> Income:
    """The Tax tab's income (#1346, decision 369): one statement."""
    dividends = interest = ZERO
    uncategorized: set[uuid.UUID] = set()
    if account_ids:
        for tx_id, _account, _day, parts in _classed_legs(session, account_ids, opening, end):
            for kind, amount, path in parts:
                if kind == "income" and path is not None:
                    if _under(path, DIVIDENDS):
                        dividends += amount
                    elif _under(path, INTEREST):
                        interest += amount
                elif kind == "uncategorized" and amount > 0:
                    uncategorized.add(tx_id)
    return Income(dividends, interest, len(uncategorized))


# ---------------------------------------------------------------------------
# Shares that move without cash
# ---------------------------------------------------------------------------

_SET_QUANTITY_BEFORE = text(
    """
SELECT w.account_id, w.symbol, w.day, h.quantity
FROM unnest(CAST(:accounts AS uuid[]), CAST(:symbols AS text[]), CAST(:days AS date[]))
     AS w(account_id, symbol, day)
LEFT JOIN LATERAL (
    SELECT s.as_of FROM holdings_snapshots s
    WHERE s.account_id = w.account_id AND s.as_of < w.day
    ORDER BY s.as_of DESC LIMIT 1
) latest ON true
LEFT JOIN holdings_snapshots h
  ON h.account_id = w.account_id AND h.as_of = latest.as_of
 AND upper(btrim(h.symbol)) = w.symbol
"""
)


def _share_flows(
    session: Session,
    accounts: list[Account],
    opening: date,
    end: date,
    *,
    every_move: bool = False,
) -> dict[tuple[uuid.UUID, str, date], Decimal]:
    """Per (account, symbol, day), the value of shares that arrived (+) or
    left (-) with no cash, from hand-tracked events (decision 323). With
    ``every_move``, every event that changes the share count (trades from
    cash and imported recounts too, a split never): at a holding's scope,
    any share bought or sold is money into or out of the holding."""
    account_ids = [a.id for a in accounts]
    positions = list(
        session.execute(select(Position).where(Position.account_id.in_(account_ids))).scalars()
    )
    if not positions:
        return {}
    events = projection.position_events(session, [p.id for p in positions])
    by_id = {p.id: p for p in positions}
    # What each kept event moved, before valuing: (position, day, delta), and
    # the recounts that need the count of the set in effect the day before.
    moved: list[tuple[uuid.UUID, date, Decimal | None, Decimal]] = []
    # At a holding's scope, a trade with the account's own cash at a
    # recorded price moved what was paid or received, not its shares at the
    # close (owner, #1344 D2); shares from or to outside stay at the close.
    paid: dict[tuple[uuid.UUID, date], Decimal] = defaultdict(lambda: ZERO)
    before_needed: set[tuple[uuid.UUID, str, date]] = set()
    facts_of: dict[uuid.UUID, list[core.Event]] = {}
    for position_id, rows in events.items():
        row_of = {r.id: r for r in rows}
        facts = [projection.event_fact(r) for r in rows]
        facts_of[position_id] = facts
        try:
            effective = core.effective_events(facts)
            points = core.quantity_timeline(facts)
        except (core.NegativeQuantity, core.OutOfRange):
            continue  # never stored by the writes
        position = by_id[position_id]
        previous: tuple[date, Decimal] | None = None
        for event, point in zip(effective, points, strict=True):
            row = row_of[event.id]
            delta: Decimal | None = None
            if every_move and opening < event.occurred_on <= end and event.kind != core.SPLIT:
                same_day = previous is not None and previous[0] == event.occurred_on
                if event.kind == core.SET_QUANTITY and not same_day:
                    before_needed.add((position.account_id, position.symbol, event.occurred_on))
                    moved.append((position_id, event.occurred_on, None, point.quantity))
                    previous = (event.occurred_on, point.quantity)
                    continue
                delta = point.quantity - (previous[1] if previous is not None else ZERO)
                with_cash = (event.kind == core.BUY and row.funded_from == "cash") or (
                    event.kind == core.SELL and row.proceeds_to == "cash"
                )
                if with_cash and row.price is not None and delta:
                    amount = cash_amount(event.kind, event.quantity, row.price, row.fees)
                    paid[(position_id, event.occurred_on)] += (
                        amount if event.kind == core.BUY else -amount
                    )
                    moved.append((position_id, event.occurred_on, ZERO, point.quantity))
                    previous = (event.occurred_on, point.quantity)
                    continue
            elif opening < event.occurred_on <= end:
                arrived = event.kind == core.VEST or (
                    event.kind == core.BUY and row.funded_from == "none"
                )
                left = event.kind == core.TRANSFER_OUT or (
                    event.kind == core.SELL and row.proceeds_to == "none"
                )
                if arrived:
                    delta = event.quantity
                elif left:
                    delta = -event.quantity
                elif event.kind == core.SET_QUANTITY and row.origin in ("manual", "agent"):
                    if previous is not None and previous[0] == event.occurred_on:
                        delta = point.quantity - previous[1]
                    else:
                        before_needed.add((position.account_id, position.symbol, event.occurred_on))
                        moved.append((position_id, event.occurred_on, None, point.quantity))
                        previous = (event.occurred_on, point.quantity)
                        continue
            if delta is not None and delta != 0:
                moved.append((position_id, event.occurred_on, delta, point.quantity))
            previous = (event.occurred_on, point.quantity)
    if not moved:
        return {}
    before: dict[tuple[uuid.UUID, str, date], Decimal] = {}
    if before_needed:
        keys = sorted(before_needed)
        for account_id, symbol, day, quantity in session.execute(
            _SET_QUANTITY_BEFORE,
            {
                "accounts": [k[0] for k in keys],
                "symbols": [k[1] for k in keys],
                "days": [k[2] for k in keys],
            },
        ):
            before[(account_id, symbol, day)] = Decimal(quantity) if quantity is not None else ZERO
    # The price the projection used for each (position, day), and only where
    # that day's set is the account's own manual projection.
    # A day that leaves the position with no shares has no price, and no
    # value to price: a trade with cash then moved what it paid or received.
    days = sorted({d for _p, d, _delta, _q in moved})
    prices: dict[tuple[uuid.UUID | None, date], Decimal | None] = {}
    sold_out: set[tuple[uuid.UUID | None, date]] = set()
    for row_position, as_of, price, quantity in session.execute(
        select(
            HoldingsSnapshot.position_id,
            HoldingsSnapshot.as_of,
            HoldingsSnapshot.price,
            HoldingsSnapshot.quantity,
        ).where(
            HoldingsSnapshot.account_id.in_(account_ids),
            HoldingsSnapshot.source == "manual",
            HoldingsSnapshot.as_of.in_(days),
            HoldingsSnapshot.position_id.in_([p for p, _d, _x, _q in moved]),
        )
    ):
        prices[(row_position, as_of)] = price
        if not quantity:
            sold_out.add((row_position, as_of))
    closes = _sold_out_closes(
        session,
        {
            (p, d)
            for p, d, delta, _q in moved
            if delta != ZERO and (p, d) in sold_out and prices.get((p, d)) is None
        },
        by_id,
        facts_of,
    )
    # A sold-out row has no price: shares that left with no cash that day
    # count at the close in effect then, as on a day some remain.
    out: dict[tuple[uuid.UUID, str, date], Decimal] = defaultdict(lambda: ZERO)
    for position_id, day, delta, quantity in moved:
        if (position_id, day) not in prices:
            continue  # a feed period's day: the feed's set is the value
        price = prices[(position_id, day)]
        if price is None and (position_id, day) in sold_out:
            price = closes.get((position_id, day))
        if price is None:
            continue  # unpriced: it added no value, so no flow
        position = by_id[position_id]
        if delta == ZERO:
            continue  # a priced trade: what was paid, below
        if delta is None:
            delta = quantity - before.get((position.account_id, position.symbol, day), ZERO)
        if delta:
            out[(position.account_id, position.symbol, day)] += (delta * Decimal(price)).quantize(
                MONEY
            )
    for (position_id, day), amount in paid.items():
        if (position_id, day) not in prices:
            continue  # a feed period's day, as above
        if prices[(position_id, day)] is None and (position_id, day) not in sold_out:
            continue  # unpriced shares, as above
        position = by_id[position_id]
        out[(position.account_id, position.symbol, day)] += amount
    return out


def _sold_out_closes(
    session: Session,
    wanted: set[tuple[uuid.UUID, date]],
    by_id: dict[uuid.UUID, Position],
    facts_of: dict[uuid.UUID, list[core.Event]],
) -> dict[tuple[uuid.UUID, date], Decimal]:
    """Each (position, day)'s close by the projection's own rule for a held
    row (``core.adjusted_close`` over ``projection.price_books``: stored and
    feed-implied closes, in the shares held after the position's splits),
    for a day its set row holds no shares and so carries no price. Nothing
    is read when nothing is wanted."""
    if not wanted:
        return {}
    days = [d for _p, d in wanted]
    books = projection.price_books(
        session, {by_id[p].symbol for p, _d in wanted}, upper=max(days), start=min(days)
    )
    out: dict[tuple[uuid.UUID, date], Decimal] = {}
    for position_id, day in wanted:
        book = books.get(by_id[position_id].symbol)
        point = core.adjusted_close(
            book.on(day) if book is not None else None,
            core.split_points(facts_of[position_id]),
            day,
        )
        if point is not None:
            out[(position_id, day)] = point.close
    return out


def _movement_flows(
    session: Session, accounts: list[Account], opening: date, end: date
) -> dict[tuple[uuid.UUID, date], Decimal]:
    """Per (account, day), Plaid's shares moved in or out with no cash
    (decision 343).

    Dated on the first feed set on or after the movement that shows the
    count it leaves (the count before a holding's first movement plus every
    movement up to it; or a later movement's, when one set dated on or after
    both shows two), else
    on the first set after it whose count changed, never before the movement
    ahead of it (a set the bank sent the same day may still show the old
    count). A set without the symbol counts zero, so a transfer that moves a
    whole position out is dated on the first set that lacks it. Valued at
    that set's value per share; when the symbol is gone, at the last set
    that held it. A zero-valued row is valued as net
    worth values it (decision 92). A movement and the cancellation naming it
    both count for nothing; a movement no set reflects yet waits.

    A vest recorded on an account whose holdings come from the feed (it
    links a captured lot: #1324, decisions 323 and 364) is such a movement
    too: its net shares arrive with no cash, dated by the same walk, and
    valued at its fair market value (else that set's value per share), so a
    price move between the vest and the set is gain. A Plaid transfer in of
    the same symbol and shares within a week of it is the same arrival and
    the vest adds nothing more. Holdings are matched by their ticker
    (``overlay.normalized``; a description as sent)."""
    account_ids = [a.id for a in accounts]
    rows = list(
        session.execute(
            select(ShareMovement).where(
                ShareMovement.account_id.in_(account_ids),
                ShareMovement.kind.in_(("transfer_in", "transfer_out", feed_movements.CANCEL)),
            )
        ).scalars()
    )
    cancelled = {
        (r.account_id, feed_movements.identity(r.cancels_ref))
        for r in rows
        if r.kind == feed_movements.CANCEL and r.cancels_ref
    }
    kept: list[Any] = [
        r
        for r in rows
        if r.kind != feed_movements.CANCEL and (r.account_id, r.identity_hash) not in cancelled
    ]
    # Vests after the cancellations: a cancelled transfer in brings nothing.
    kept.extend(_feed_vests(session, accounts, kept))
    if not kept:
        return {}
    first_day = min(r.occurred_on for r in kept) - timedelta(days=366)
    accounts_moved = list({r.account_id for r in kept})
    dates: dict[uuid.UUID, set[date]] = defaultdict(set)
    raw: list[tuple[uuid.UUID, date, str, Decimal, Decimal | None]] = []
    zero: set[tuple[uuid.UUID, date, str]] = set()
    for account_id, as_of, symbol, quantity, market in session.execute(
        select(
            HoldingsSnapshot.account_id,
            HoldingsSnapshot.as_of,
            HoldingsSnapshot.symbol,
            HoldingsSnapshot.quantity,
            HoldingsSnapshot.market_value,
        ).where(
            HoldingsSnapshot.account_id.in_(accounts_moved),
            HoldingsSnapshot.source == "feed",
            HoldingsSnapshot.as_of >= first_day,
            HoldingsSnapshot.as_of <= end,
        )
    ):
        dates[account_id].add(as_of)
        q = Decimal(quantity or 0)
        raw.append((account_id, as_of, symbol, q, Decimal(market) if market is not None else None))
        if q > 0 and not market:
            zero.add((account_id, as_of, symbol))
    # Each row valued as net worth values it (a zero-valued one by the
    # overlay), then summed per ticker: a feed spelling one ticker two ways
    # is one holding, worth both rows.
    overlay_values = _overlaid(session, accounts_moved, zero)
    held: dict[tuple[uuid.UUID, date, str], tuple[Decimal, Decimal | None]] = {}
    for account_id, as_of, symbol, q, market in raw:
        row = (account_id, as_of, symbol)
        value = overlay_values.get(row) if row in zero else market
        key = (account_id, as_of, _ticker(symbol))
        before_q, before_value = held.get(key, (ZERO, ZERO))
        held[key] = (
            before_q + q,
            None if value is None or before_value is None else before_value + value,
        )
    ordered = {account_id: sorted(found) for account_id, found in dates.items()}

    def count(account_id: uuid.UUID, on: date, symbol: str) -> Decimal:
        return held.get((account_id, on, symbol), (ZERO, None))[0]

    def per_share(account_id: uuid.UUID, on: date, symbol: str) -> Decimal | None:
        q, market = held.get((account_id, on, symbol), (ZERO, None))
        return market / q if q > 0 and market else None

    out: dict[tuple[uuid.UUID, date], Decimal] = defaultdict(lambda: ZERO)
    by_holding: dict[tuple[uuid.UUID, str], list[Any]] = defaultdict(list)
    for movement in kept:
        by_holding[(movement.account_id, _ticker(movement.symbol))].append(movement)
    for (account_id, symbol), moves in by_holding.items():
        days = ordered.get(account_id, [])
        moves.sort(key=lambda m: (m.occurred_on, m.created_at))
        first = [i for i, d in enumerate(days) if d >= moves[0].occurred_on]
        if not first:
            continue
        # The count before the first movement, and what each movement
        # leaves it at: a movement is dated on the first set on or after
        # it that shows its count (or a later movement's: two shown in one
        # set), else on the first set after it whose count changed; never
        # before the movement dated ahead of it.
        expected = count(account_id, days[first[0] - 1], symbol) if first[0] else ZERO
        targets = []
        for movement in moves:
            expected += Decimal(movement.quantity)
            targets.append(expected)
        floor = 0
        for k, movement in enumerate(moves):
            later = [i for i, d in enumerate(days) if d >= movement.occurred_on and i >= floor]
            shown: int | None = None
            for i in later:
                # A later movement's count only once that movement has
                # happened: a set showing the count from before this one
                # may be a later movement's undoing it, not this one.
                c = count(account_id, days[i], symbol)
                if any(
                    targets[j] == c and days[i] >= moves[j].occurred_on
                    for j in range(k, len(moves))
                ):
                    shown = i
                    break
            if shown is None:
                for i in later:
                    before = count(account_id, days[i - 1], symbol) if i else ZERO
                    if count(account_id, days[i], symbol) != before:
                        shown = i
                        break
            if shown is None:
                continue  # no set reflects it yet
            floor = shown
            day = days[shown]
            if not opening < day <= end:
                continue
            price = getattr(movement, "fmv", None) or per_share(account_id, day, symbol)
            if price is None:
                for i in range(shown - 1, -1, -1):  # gone: the last set that held it
                    price = per_share(account_id, days[i], symbol)
                    if price is not None:
                        break
            if price is None:
                continue
            out[(account_id, day)] += (Decimal(movement.quantity) * price).quantize(MONEY)
    return out


def _ticker(symbol: str) -> str:
    """A holding's key across feed rows, movements and vests: its ticker, or
    the description as sent (``overlay.normalized``)."""
    from purser.holdings import overlay

    return overlay.normalized(symbol) or symbol


@dataclass(frozen=True)
class _Vest:
    """A vest on a feed account, walked as a movement of its net shares."""

    account_id: uuid.UUID
    symbol: str
    occurred_on: date
    quantity: Decimal
    created_at: Any
    fmv: Decimal | None


def _feed_vests(session: Session, accounts: list[Account], movements: list[Any]) -> list[_Vest]:
    """The vests recorded on these accounts' feed days that link a lot (no
    event: the feed's count holds the shares), less those a Plaid transfer
    in of the same symbol and shares within a week already brings."""
    from purser.models import AwardVest, Lot

    feed_ids = [a.id for a in accounts if a.holdings_source == "feed"]
    if not feed_ids:
        return []
    first_feed = dict(
        session.execute(
            select(HoldingsSnapshot.account_id, func.min(HoldingsSnapshot.as_of))
            .where(HoldingsSnapshot.account_id.in_(feed_ids), HoldingsSnapshot.source == "feed")
            .group_by(HoldingsSnapshot.account_id)
        ).all()
    )
    from purser.holdings import held

    own = {a.id: held.own_days(session, a) for a in accounts if a.id in feed_ids}
    arrived = [
        (m.account_id, _ticker(m.symbol), Decimal(m.quantity), m.occurred_on)
        for m in movements
        if m.kind == "transfer_in"
    ]
    taken: set[int] = set()  # one transfer in brings one vest's shares
    out: list[_Vest] = []
    for vest, account_id, symbol in session.execute(
        select(AwardVest, Position.account_id, Position.symbol)
        .join(Lot, Lot.id == AwardVest.lot_id)
        .join(Position, Position.id == Lot.position_id)
        .where(
            Position.account_id.in_(feed_ids),
            AwardVest.status == "vested",
            AwardVest.vest_event_id.is_(None),
            AwardVest.vested_net > 0,
        )
    ).all():
        start = first_feed.get(account_id)
        days = own.get(account_id)
        if start is None or vest.vest_date < start or (days is not None and days(vest.vest_date)):
            continue  # not a feed day: the hand-tracked history counts it
        net = Decimal(vest.vested_net or 0)
        same = next(
            (
                i
                for i, (a, s, q, d) in enumerate(arrived)
                if i not in taken
                and a == account_id
                and s == symbol
                and q == net
                and abs((d - vest.vest_date).days) <= 7
            ),
            None,
        )
        if same is not None:
            taken.add(same)
            continue
        out.append(
            _Vest(
                account_id,
                symbol,
                vest.vest_date,
                net,
                vest.created_at,
                Decimal(vest.vested_fmv) if vest.vested_fmv is not None else None,
            )
        )
    return out


def _overlaid(
    session: Session, account_ids: list[uuid.UUID], wanted: set[tuple[uuid.UUID, date, str]]
) -> dict[tuple[uuid.UUID, date, str], Decimal | None]:
    """The values the overlay gives feed rows the feed values at 0 (decision
    92), read through ``overlay.as_held``, as net worth reads them."""
    if not wanted:
        return {}
    from purser.holdings import overlay

    days = {d for _a, d, _s in wanted}
    found = list(
        session.execute(
            select(HoldingsSnapshot).where(
                HoldingsSnapshot.account_id.in_(account_ids),
                HoldingsSnapshot.as_of.in_(days),
                overlay.zero_valued_clause(),
            )
        ).scalars()
    )
    return {
        (h.account_id, h.as_of, h.symbol): h.market_value
        for h in overlay.as_held(session, found)
        if (h.account_id, h.as_of, h.symbol) in wanted
    }


def _holding_sets(
    session: Session, account_ids: list[uuid.UUID], opening: date, end: date
) -> dict[uuid.UUID, list[tuple[date, Decimal, bool]]]:
    """Per account, each holdings set from the one in effect on ``opening``
    through ``end``: its date, its market value by ``networth``'s own rule
    (``_set_market_value``, so a set is valued as net worth values it), and
    whether it is the feed's. One statement."""
    floors = (
        select(
            HoldingsSnapshot.account_id.label("account_id"),
            func.max(HoldingsSnapshot.as_of).label("floor"),
        )
        .where(HoldingsSnapshot.account_id.in_(account_ids), HoldingsSnapshot.as_of <= opening)
        .group_by(HoldingsSnapshot.account_id)
        .cte("holdings_floors")
    )
    h = aliased(HoldingsSnapshot, name="h")
    rows = session.execute(
        select(
            h.account_id,
            h.as_of,
            networth._set_market_value(h),
            func.bool_or(h.source == "feed"),
        )
        .select_from(h)
        .outerjoin(floors, floors.c.account_id == h.account_id)
        .where(
            h.account_id.in_(account_ids),
            h.as_of <= end,
            or_(floors.c.floor.is_(None), h.as_of >= floors.c.floor),
        )
        .group_by(h.account_id, h.as_of)
        .order_by(h.account_id, h.as_of)
    )
    out: dict[uuid.UUID, list[tuple[date, Decimal, bool]]] = defaultdict(list)
    for account_id, as_of, market, feed in rows:
        out[account_id].append((as_of, Decimal(market), bool(feed)))
    return out


class _SetCursor:
    """The holdings set in effect on a day, walking days in order: its value
    and whether it is the feed's (None, None before any)."""

    def __init__(self, entries: list[tuple[date, Decimal, bool]]) -> None:
        self._entries = entries
        self._next = 0
        self.value: Decimal | None = None
        self.feed: bool | None = None

    def at(self, day: date) -> tuple[Decimal | None, bool | None]:
        while self._next < len(self._entries) and self._entries[self._next][0] <= day:
            _on, self.value, self.feed = self._entries[self._next]
            self._next += 1
        return self.value, self.feed


# ---------------------------------------------------------------------------
# The series
# ---------------------------------------------------------------------------


def account_series(
    session: Session, accounts: list[Account], start: date, end: date
) -> tuple[list[AccountSeries], date | None]:
    """Each account's days over ``[start, end]`` (the opening day first)."""
    opening = start - timedelta(days=1)
    ids = [a.id for a in accounts]
    starts = start_days(session, ids)
    postings = networth._postings_by_day(session, opening, end, account_ids=ids)
    sets = _holding_sets(session, ids, opening, end)
    cash, uncategorized = _cash_flows(session, ids, opening, end)
    shares = _share_flows(session, accounts, opening, end)
    moved = _movement_flows(session, accounts, opening, end)
    cash_of: dict[uuid.UUID, dict[date, dict[Class, Decimal]]] = defaultdict(dict)
    for (account_id, on), classes in cash.items():
        cash_of[account_id][on] = classes
    in_kind_of: dict[uuid.UUID, dict[date, Decimal]] = defaultdict(dict)
    for (account_id, _symbol, on), amount in shares.items():
        mine = in_kind_of[account_id]
        mine[on] = mine.get(on, ZERO) + amount
    for (account_id, on), amount in moved.items():
        mine = in_kind_of[account_id]
        mine[on] = mine.get(on, ZERO) + amount
    out: list[AccountSeries] = []
    first_value: date | None = None
    for account in accounts:
        starts_on = starts.get(account.id)
        closed_on = clock.ledger_date(account.closed_at) if account.closed_at is not None else None
        basis = networth._RunningSum(postings.get(account.id, []))
        holding_set = _SetCursor(sets.get(account.id, []))
        my_cash = cash_of.get(account.id, {})
        my_in_kind = in_kind_of.get(account.id, {})
        days: list[perf.Day] = []
        before = ZERO
        set_before: Decimal | None = None
        feed_before: bool | None = None
        day = opening
        while day <= end:
            posted = basis.at(day)
            set_value, feed_now = holding_set.at(day)
            in_scope = (
                starts_on is not None
                and day >= starts_on
                and (closed_on is None or day < closed_on)
            )
            value = posted + (set_value or ZERO) if in_scope else ZERO
            if in_scope and (first_value is None or day < first_value):
                first_value = day
            leaving = closed_on is not None and day == closed_on
            if not in_scope and not before and not (leaving and my_cash.get(day)):
                # Outside the scope with nothing to leave: an empty day.
                days.append(perf.Day(day, ZERO))
                before = value
                set_before, feed_before = set_value, feed_now
                day += timedelta(days=1)
                continue
            flows = _Flows()
            if day > opening:
                classes = my_cash.get(day, {})
                if starts_on is not None and day == starts_on:
                    # Joining: its money added that day stays money added
                    # (a rollover that opens the account); the rest of its
                    # value is joined, share events included.
                    flows.added = classes.get("added", ZERO)
                    flows.joined = value - flows.added
                elif in_scope:
                    for kind, amount in classes.items():
                        flows.add(kind, amount)
                    in_kind = my_in_kind.get(day, ZERO)
                    flows.added += in_kind
                    if feed_before is not None and feed_now != feed_before:
                        # The holdings' source changed (to hand tracking, or
                        # to the feed). What that day's share events explain
                        # (a recount measured against the feed's count) is
                        # money added; the rest of the step between the two
                        # records is the account joining tracking again: the
                        # ledger cannot say why they differ, and it is no gain.
                        step = (set_value or ZERO) - (set_before or ZERO)
                        flows.joined += step - in_kind
                elif closed_on is not None and day == closed_on:
                    # Leaving: its money-added legs that day stay money added
                    # (a last transfer out); the rest of its value leaves.
                    flows.added = classes.get("added", ZERO)
                    flows.joined = -(before + flows.added)
            days.append(
                perf.Day(
                    day,
                    value,
                    added=flows.added,
                    joined=flows.joined,
                    income=flows.income,
                    fees=flows.fees,
                )
            )
            before = value
            set_before, feed_before = set_value, feed_now
            day += timedelta(days=1)
        found = uncategorized.get(account.id)
        out.append(
            AccountSeries(
                account_id=account.id,
                starts_on=starts_on,
                closed_on=closed_on,
                days=days,
                uncategorized_in=found.money_in if found else ZERO,
                uncategorized_out=found.money_out if found else ZERO,
                uncategorized_rows=len(found.rows) if found else 0,
            )
        )
    return out, first_value


def scope_series(session: Session, accounts: list[Account], start: date, end: date) -> ScopeSeries:
    """The scope's days: the sum of its accounts' (transfers between two of
    them net out, one row carrying both legs on one date)."""
    per_account, first_value = account_series(session, accounts, start, end)
    return ScopeSeries(
        accounts=per_account,
        series=sum_series(per_account, start, end),
        uncategorized_in=sum((a.uncategorized_in for a in per_account), ZERO),
        uncategorized_out=sum((a.uncategorized_out for a in per_account), ZERO),
        uncategorized_rows=sum(a.uncategorized_rows for a in per_account),
        first_value_day=first_value,
    )


def sum_series(per_account: list[AccountSeries], start: date, end: date) -> perf.Series:
    """The accounts' days added up, field by field (zeros skipped)."""
    opening = start - timedelta(days=1)
    n = (end - opening).days + 1
    value = [ZERO] * n
    added = [ZERO] * n
    joined = [ZERO] * n
    income = [ZERO] * n
    fees = [ZERO] * n
    for account in per_account:
        for i, d in enumerate(account.days):
            if d.value:
                value[i] += d.value
            if d.added:
                added[i] += d.added
            if d.joined:
                joined[i] += d.joined
            if d.income:
                income[i] += d.income
            if d.fees:
                fees[i] += d.fees
    return perf.Series(
        [
            perf.Day(opening + timedelta(days=i), value[i], added[i], joined[i], income[i], fees[i])
            for i in range(n)
        ]
    )


# ---------------------------------------------------------------------------
# A holding's series (decision 344, review B3)
# ---------------------------------------------------------------------------


@dataclass
class HoldingSeries:
    """One security across the scope's accounts over a period.

    Its value is its row in each account's set in effect (so a holding's
    rows add up to the account's holdings). ``flows``: the money put in or
    taken out on the days its share count changed (and the steps of an
    account joining or leaving, or switching source), by day.
    ``paid_out``: what the shares paid out to the account's cash on the
    other days (positive: the value the security's own total return says
    they earned and the holding no longer carries), None without
    total-return data. ``reason``: why the money put in is unknown on a day
    the count changed (``no_total_return``), else None. ``series``: the
    daily series, only when asked for (a holding's own page, its chart)."""

    symbol: str
    opening_value: Decimal
    end_value: Decimal
    flows: list[tuple[date, Decimal]]
    added: Decimal
    joined: Decimal
    paid_out: Decimal | None
    price_only: bool
    reason: str | None
    series: perf.Series | None = None
    # Each account's part (a portfolio line is one account's holding).
    parts: dict[uuid.UUID, "_Walked"] = field(default_factory=dict)

    @property
    def gain(self) -> Decimal:
        return self.end_value - self.opening_value - self.added - self.joined


IndexOf = Callable[[list[str]], Callable[[str], tuple[perf.ReturnIndex | None, bool]]]

_HOLDING_ROWS = text(
    """
WITH floors AS (
    SELECT account_id, max(as_of) AS floor FROM holdings_snapshots
    WHERE account_id = ANY(:ids) AND as_of <= :opening GROUP BY account_id
)
SELECT h.account_id, h.as_of, h.symbol, h.source, h.quantity, h.market_value,
       (h.source = 'feed' AND h.quantity > 0
        AND (h.market_value IS NULL OR h.market_value = 0)) AS zero_valued
FROM holdings_snapshots h
LEFT JOIN floors f ON f.account_id = h.account_id
WHERE h.account_id = ANY(:ids) AND h.as_of <= :end
  AND (f.floor IS NULL OR h.as_of >= f.floor)
  AND (CAST(:symbol AS text) IS NULL OR h.symbol = :symbol)
ORDER BY h.account_id, h.as_of
"""
)


@dataclass
class _Walked:
    """What one account adds to a holding over the period."""

    opening_value: Decimal = ZERO
    end_value: Decimal = ZERO
    added: Decimal = ZERO
    joined: Decimal = ZERO
    paid_out: Decimal | None = ZERO
    reason: str | None = None
    flows: dict[date, Decimal] = field(default_factory=lambda: defaultdict(lambda: ZERO))
    changes: list[tuple[date, Decimal]] = field(default_factory=list)  # (day, value from it)


def _walk(
    *,
    sym: str,
    account_id: uuid.UUID,
    opening: date,
    end: date,
    starts_on: date | None,
    closed_on: date | None,
    sets: list[tuple[date, Decimal, bool]],
    by_day: dict[date, dict[str, tuple[Decimal, Decimal | None]]],
    dates_held: list[date],
    overlaid: dict[tuple[uuid.UUID, date, str], Decimal | None],
    events: dict[tuple[uuid.UUID, str, date], Decimal],
    index: perf.ReturnIndex | None,
    price_only: bool,
) -> _Walked:
    """One account's part of a holding, visiting only the days it can move:
    the account's set dates from the first that holds the security to the
    first after the last that does, and the days the account joins and
    leaves. Between two visits the holding's value is flat."""
    out = _Walked()
    set_dates = [d for d, _v, _f in sets]
    feed_of = {d: f for d, _v, f in sets}
    after = next((d for d in set_dates if d > dates_held[-1]), None)
    visits = {
        d
        for d in set_dates
        if opening < d <= end and d >= dates_held[0] and (after is None or d <= after)
    }
    for joining in (starts_on, closed_on):
        if joining is not None and opening < joining <= end:
            visits.add(joining)
    visits.add(end)  # the security's return from the last change to the end
    k = 0
    in_effect: date | None = None

    def state(day: date, in_effect: date | None) -> tuple[Decimal, Decimal, bool | None]:
        feed = feed_of.get(in_effect) if in_effect is not None else None
        in_scope = (
            starts_on is not None and day >= starts_on and (closed_on is None or day < closed_on)
        )
        row = by_day.get(in_effect, {}).get(sym) if in_effect is not None else None
        if row is None or not in_scope:
            return ZERO, ZERO, feed
        market = overlaid.get((account_id, in_effect, sym), row[1]) if in_effect else row[1]
        return market or ZERO, row[0], feed

    while k < len(set_dates) and set_dates[k] <= opening:
        in_effect = set_dates[k]
        k += 1
    walker = index.walker() if index is not None else None
    v_prev, q_prev, feed_prev = state(opening, in_effect)
    level_prev = walker.at(opening) if walker is not None else None
    out.opening_value = v_prev
    out.changes.append((opening, v_prev))
    if walker is None and not price_only:
        out.paid_out = None  # no total-return data: what it paid out is unknown
    for day in sorted(visits):
        while k < len(set_dates) and set_dates[k] <= day:
            in_effect = set_dates[k]
            k += 1
        v, q, feed_now = state(day, in_effect)
        level = walker.at(day) if walker is not None else None
        moved = events.get((account_id, sym, day))
        if (
            v == v_prev
            and q == q_prev
            and feed_now == feed_prev
            and level == level_prev
            and not moved
        ):
            # Nothing moved, not even the security's own return, and no
            # trade (shares bought and sold out the same day still paid).
            continue
        out.changes.append((day, v))
        if walker is not None:
            rho = perf.IndexWalker.ratio(level_prev, level)
        elif price_only and q > 0 and q_prev > 0 and v > 0 and v_prev > 0:
            rho = (v / q) / (v_prev / q_prev)
        else:
            rho = None
        hand_tracked = feed_now is False
        if day in (starts_on, closed_on):
            out.joined += v - v_prev
            out.flows[day] += v - v_prev
        elif feed_prev is not None and feed_now != feed_prev:
            out.added += moved or ZERO
            out.joined += v - v_prev - (moved or ZERO)
            out.flows[day] += v - v_prev
        elif hand_tracked and moved is not None:
            out.added += moved  # the events' own value at the projection's price
            out.flows[day] += moved
        elif q != q_prev and (
            hand_tracked or _split(q_prev, q, v_prev, v, rho if walker is not None else None)
        ):
            # A split (hand-tracked: a count change with no event; a feed's:
            # the count moved while the value moved as the security did): the
            # residual against the security's own return is what was put in
            # or taken out (a plan fund's own price moved with the split, so
            # its value is taken as flat across it).
            market = rho if walker is not None else None
            put = v - v_prev * market if market is not None else v - v_prev
            if market is None and walker is not None:
                out.reason = perf.NO_TOTAL_RETURN
            out.added += put
            out.flows[day] += put
        elif q != q_prev:
            # A feed's count change: the shares that arrived or left, at the
            # day's price per share (the gone price when none are left), so
            # whatever the market did while the bank's figures stood still is
            # not money added; the rest of the day's residual is paid out as
            # on any other day.
            if q > 0:
                price = v / q
            elif q_prev > 0:
                price = (v_prev / q_prev) * (rho if rho is not None else ONE)
            else:
                price = ZERO
            put = (q - q_prev) * price
            out.added += put
            out.flows[day] += put
            if rho is None:
                out.paid_out = None
            elif out.paid_out is not None:
                out.paid_out -= (v - v_prev * rho) - put
        elif v_prev:
            if rho is None:
                out.paid_out = None
            elif out.paid_out is not None:
                out.paid_out -= v - v_prev * rho
        v_prev, q_prev, feed_prev, level_prev = v, q, feed_now, level
    out.end_value = v_prev
    return out


def _split(q_prev: Decimal, q: Decimal, v_prev: Decimal, v: Decimal, rho: Decimal | None) -> bool:
    """Whether a feed holding's count change is a split, read from the
    bank's own figures, which arrive with the count (a provider's close for
    the split day may come later, and a plan fund has none): the count moved
    by over a tenth while the holding's value moved as the security did
    (within 2% of its total return that day; within 5% of flat when that is
    unknown). A purchase or a sale moves the value with the count."""
    if q_prev <= 0 or q <= 0 or v_prev <= 0:
        return False
    if abs(q / q_prev - ONE) <= Decimal("0.1"):
        return False
    moved = v / v_prev
    if rho is not None:
        return abs(moved / rho - ONE) < Decimal("0.02")
    return abs(moved - ONE) < Decimal("0.05")


def holding_series(
    session: Session,
    accounts: list[Account],
    start: date,
    end: date,
    *,
    index_of: IndexOf,
    symbol: str | None = None,
    daily: bool = False,
) -> dict[str, HoldingSeries]:
    """Each security's figures across ``accounts`` over ``[start, end]`` (one
    security when ``symbol`` is given; with ``daily``, its daily series too).

    ``index_of(symbols)`` is called once with every security found and gives
    each one's total-return index (read once per symbol for every holder)
    and whether it is price only (a plan fund with no ticker, valued by the
    feed's own price per share).

    Each account's part is walked over the days the holding can move
    (``_walk``): a hand-tracked position's share-moving events count at the
    projection's price (a split moves no value); a feed holding whose count
    changed puts in or takes out ``V(d) - V(prev) * rho``, rho the
    security's total return since the previous visit (split-neutral);
    otherwise that residual is what the shares paid out. The day an account
    joins or leaves, or its holdings switch source, the step is joined."""
    opening = start - timedelta(days=1)
    ids = [a.id for a in accounts]
    starts = start_days(session, ids)
    rows: dict[uuid.UUID, dict[date, dict[str, tuple[Decimal, Decimal | None]]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    zero: set[tuple[uuid.UUID, date, str]] = set()
    held_on: dict[tuple[uuid.UUID, str], list[date]] = defaultdict(list)
    # The sets themselves (their dates and source) come from the same rows:
    # every set is its rows. Without a symbol filter, that is every set.
    set_source: dict[uuid.UUID, dict[date, bool]] = defaultdict(dict)
    for account_id, as_of, sym, source, quantity, market, zero_valued in session.execute(
        _HOLDING_ROWS, {"ids": ids, "opening": opening, "end": end, "symbol": symbol}
    ):
        rows[account_id][as_of][sym] = (
            Decimal(quantity) if quantity is not None else ZERO,
            Decimal(market) if market is not None else None,
        )
        held_on[(account_id, sym)].append(as_of)  # the rows come in date order
        feed = source == "feed"
        known = set_source[account_id]
        known[as_of] = known.get(as_of, False) or feed
        if zero_valued:
            zero.add((account_id, as_of, sym))
    if symbol is None:
        sets = {
            account_id: [(d, ZERO, feed) for d, feed in sorted(found.items())]
            for account_id, found in set_source.items()
        }
    else:
        # One security's rows do not carry the dates of sets without it.
        sets = _holding_sets(session, ids, opening, end)
    overlaid = _overlaid(session, ids, zero)
    events = _share_flows(session, accounts, opening, end, every_move=True)
    symbols = sorted({sym for _a, sym in held_on})
    indexes = index_of(symbols)
    n = (end - opening).days + 1
    out: dict[str, HoldingSeries] = {}
    for sym in symbols:
        index, price_only = indexes(sym)
        walked = {
            account.id: _walk(
                sym=sym,
                account_id=account.id,
                opening=opening,
                end=end,
                starts_on=starts.get(account.id),
                closed_on=clock.ledger_date(account.closed_at) if account.closed_at else None,
                sets=sets.get(account.id, []),
                by_day=rows[account.id],
                dates_held=held_on[(account.id, sym)],
                overlaid=overlaid,
                events=events,
                index=index,
                price_only=price_only,
            )
            for account in accounts
            if (account.id, sym) in held_on
        }
        parts = list(walked.values())
        flows: dict[date, Decimal] = defaultdict(lambda: ZERO)
        for part in parts:
            for day, amount in part.flows.items():
                flows[day] += amount
        paid = [p.paid_out for p in parts]
        series = _daily(parts, flows, opening, n) if daily else None
        out[sym] = HoldingSeries(
            symbol=sym,
            opening_value=sum((p.opening_value for p in parts), ZERO),
            end_value=sum((p.end_value for p in parts), ZERO),
            flows=sorted((d, f) for d, f in flows.items() if f),
            added=sum((p.added for p in parts), ZERO),
            joined=sum((p.joined for p in parts), ZERO),
            paid_out=None
            if any(x is None for x in paid)
            else sum((x for x in paid if x is not None), ZERO).quantize(MONEY),
            price_only=price_only,
            reason=next((p.reason for p in parts if p.reason), None),
            series=series,
            parts=walked,
        )
    return out


def _daily(parts: list[_Walked], flows: dict[date, Decimal], opening: date, n: int) -> perf.Series:
    """The holding's daily series from its accounts' value changes."""
    values = [ZERO] * n
    for part in parts:
        changes = part.changes
        for (day, value), nxt in zip(changes, [*changes[1:], None], strict=True):
            first = (day - opening).days
            last = (nxt[0] - opening).days if nxt is not None else n
            for i in range(first, last):
                values[i] += value
    return perf.Series(
        [
            perf.Day(
                opening + timedelta(days=i), values[i], flows.get(opening + timedelta(days=i), ZERO)
            )
            for i in range(n)
        ]
    )
