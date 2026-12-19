"""Where a position's share count comes from (#1324, decisions 364 and 365).

On an account whose holdings are entered in Purser the count is the history
of the position's events, and every check runs on that timeline. On an
account whose holdings come from the feed the feed is the count: a position
there (opened by the first lot capture of a symbol) holds what the account's
holdings set in effect holds of its symbol, the feed's rows on the feed's
days and the hand-tracked projection's rows on a manual period behind it.
Lots are checked against Purser's own count only on the days Purser's
events are the count (``own_days``); on a feed day a capture is reconciled
with the feed's count on its as-of day, and reads show the difference.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from purser.holdings import overlay, projection
from purser.models import Account, Position


def feeds_count(account: Account) -> bool:
    """Whether the feed is the account's share count: holdings from the
    feed, so a capture never recounts and events are not the count."""
    return account.holdings_source == "feed"


def quantity_on(session: Session, position: Position, day: date) -> Decimal:
    """What the account's holdings set in effect on ``day`` holds of the
    position's symbol (``symbol_quantity_on``)."""
    return symbol_quantity_on(session, position.account_id, position.symbol, day)


def symbol_quantity_on(session: Session, account_id: uuid.UUID, symbol: str, day: date) -> Decimal:
    """What the account's holdings set in effect on ``day`` holds of
    ``symbol``: the rows whose symbol reads as that ticker, summed (a feed
    that spells the symbol two ways is one holding; a set that does not
    list it holds none)."""
    from purser.networth import holdings_set_on

    return sum(
        (
            row.quantity or Decimal(0)
            for row in holdings_set_on(session, account_id, day)
            if overlay.normalized(row.symbol) == symbol
        ),
        Decimal(0),
    )


@dataclass(frozen=True)
class OwnDays:
    """The days whose share count is the position's events: an account's
    manual periods (``projection.manual_spans``; the current one only while
    the account is hand-tracked or its hand-tracked set is still in effect),
    each range's first day named so a check reaches it whatever the events
    are dated (a switch to manual starts holding nothing until the count is
    recorded)."""

    ranges: tuple[tuple[date | None, date | None], ...]

    def __call__(self, day: date) -> bool:
        return any(
            (lo is None or lo <= day) and (hi is None or day <= hi) for lo, hi in self.ranges
        )

    @property
    def firsts(self) -> tuple[date, ...]:
        return tuple(lo for lo, _hi in self.ranges if lo is not None)


def own_days(session: Session, account: Account) -> OwnDays | None:
    """The days ``account``'s events are its count; None when that is every
    day (an account the feed never snapshotted and that is hand-tracked)."""
    gaps = projection.manual_spans(session, account.id).gaps
    if feeds_count(account) and not account.manual_period_open:
        gaps = gaps[:-1]  # the current period is the feed's
    if gaps == ((None, None),):
        return None
    return OwnDays(gaps)


_MEMO = "held_own_days"


@contextmanager
def memo(session: Session) -> Iterator[None]:
    """Read each account's own days once for the block: a capture or a batch
    checks many positions or events of one account, and nothing in it
    changes the account's holdings sets' dates."""
    outer = _MEMO in session.info
    if not outer:
        session.info[_MEMO] = {}
    try:
        yield
    finally:
        if not outer:
            session.info.pop(_MEMO, None)


def own_days_of(session: Session, account_id: uuid.UUID) -> OwnDays | None:
    cache: dict[uuid.UUID, OwnDays | None] | None = session.info.get(_MEMO)
    if cache is not None and account_id in cache:
        return cache[account_id]
    account = session.get(Account, account_id)
    assert account is not None
    found = own_days(session, account)
    if cache is not None:
        cache[account_id] = found
    return found


@dataclass(frozen=True)
class FeedLine:
    """A feed symbol's line on a day, as the readers value it: the rows of
    the set in effect that read as one ticker, summed (``overlay.as_held``
    values a row the feed values at 0). ``market_value`` and ``cost_basis``
    are None when any row's is. ``price`` is the value per share."""

    as_of: date
    quantity: Decimal
    market_value: Decimal | None
    cost_basis: Decimal | None
    price: Decimal | None


def feed_lines(session: Session, account_id: uuid.UUID, day: date) -> dict[str, FeedLine]:
    """Each ticker's line in the account's holdings set in effect on ``day``
    (a description the feed sent for a symbol is no ticker and is left out)."""
    from purser.core import holdings as core
    from purser.networth import holdings_set_on

    grouped: dict[str, list[overlay.Holding]] = {}
    for row in overlay.as_held(session, holdings_set_on(session, account_id, day)):
        symbol = overlay.normalized(row.symbol)
        if symbol is not None:
            grouped.setdefault(symbol, []).append(row)
    out: dict[str, FeedLine] = {}
    for symbol, rows in grouped.items():
        quantity = sum((r.quantity or Decimal(0) for r in rows), Decimal(0))
        market = _sum([r.market_value for r in rows])
        cost = _sum([r.cost_basis for r in rows])
        price = None
        if market is not None and quantity > 0:
            price = (market / quantity).quantize(core.PRICE_QUANT)
        out[symbol] = FeedLine(
            as_of=rows[0].as_of,
            quantity=quantity,
            market_value=market,
            cost_basis=cost,
            price=price,
        )
    return out


def _sum(values: list[Decimal | None]) -> Decimal | None:
    """The sum, or None when any figure is unknown (decision 121's rule)."""
    total = Decimal(0)
    for value in values:
        if value is None:
            return None
        total += value
    return total
