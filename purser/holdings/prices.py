"""Security prices (DESIGN §8, decision 89): manual closes, the daily
provider fetch, and staleness.

Resolution is newest date first; the source order (manual, then a provider,
then feed-implied) only breaks a tie between closes of the same date
(``core.PriceBook``). Feed-implied closes are computed on read by the
projection and never stored.

Nothing calls out to a provider from an ordinary request path: closes arrive
through the daily job (``fetch_daily``, 06:40 UTC, after the 06:30 sync) or
an admin's explicit fetch-now, which runs the same body. The fetch asks
(``all_needs``) for each symbol a manual position has held (closed positions
and closed accounts included), each ticker a feed snapshot holds, the
configured benchmarks and the ETFs of the classes a stored target weights.
It asks for the dates each needs (a manual position's held span, a feed
ticker's snapshots, the days a comparison can reach, each from a week before
its first day: ``core.needed_ranges``) less the date ranges the provider has
answered for good (``price_answered``, ``core.fetch_windows``), newest first.
An answer is final for dates at least
three days old and up to the newest close it returned; an empty answer or a
not-found for such dates counts as answered too, so a range the provider has
nothing for (before a listing, a weekend after a sell-out, an unknown
ticker) is asked for once, while a gap between answered ranges still is.
"""

import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from purser import appsettings, audit, balances, clock, events, inert, scheduler
from purser.core import holdings as core
from purser.core import performance as perf
from purser.decimals import plain
from purser.holdings import overlay, projection
from purser.holdings.providers import (
    COINBASE,
    CRYPTO,
    CRYPTO_PROVIDERS,
    EODHD,
    KINDS,
    PROVIDERS,
    SECURITY,
    TIINGO,
    TWELVEDATA,
    Closes,
    CoinbaseProvider,
    EodhdProvider,
    PriceFetchError,
    PriceProvider,
    TiingoProvider,
    TwelveDataProvider,
    chain_factors,
    coinbase_pair,
)
from purser.holdings.service import checked, symbol_of
from purser.ledger import LedgerError
from purser.logging import get_logger
from purser.models import (
    Account,
    ApiToken,
    AuditLog,
    Event,
    Position,
    SecurityPrice,
    SecuritySetting,
    TargetMix,
)

log = get_logger(__name__)

STALE_EVENT = "price.stale"
FETCH_FAILED_EVENT = "price.fetch_failed"
# The daily job's time, in UTC (decision 89): after the 06:30 sync, before
# the 07:30 net-worth materialization. The scheduler registers the job from
# it, and the status reports the next run from it.
FETCH_HOUR_UTC, FETCH_MINUTE_UTC = 6, 40
UNPRICED_EVENT = "holding.unpriced"  # a feed position valued at 0 with no stored close (#392)
# A switched-back account whose manual period no fetch has ended (#422).
PERIOD_OPEN_EVENT = "holding.period_open"


@dataclass(frozen=True)
class PriceRecorded:
    symbol: str
    price_date: date
    close: Decimal
    previous: Decimal | None  # the manual close it replaced, if any
    accounts: int  # accounts with positions re-projected (decision 340)
    # Accounts holding the symbol in a feed row the feed values at 0, whose
    # net worth from price_date re-materializes (decision 92).
    feed_accounts: int = 0


def record_price(
    session: Session,
    *,
    symbol: str,
    price_date: date,
    close: Decimal,
    token: ApiToken | None,
    today: date | None = None,
) -> PriceRecorded:
    """Record (or replace) the manual close of ``symbol`` on ``price_date``,
    then re-project every account holding it from that date (a manual
    account's rows, a feed account's manual periods behind it: decision
    340). An account holding the symbol in a feed row the feed values at 0, dated
    ``price_date`` or later, is valued from the close on read (decision 92):
    nothing of it is written, and net worth is marked dirty from
    ``price_date`` so its stored days heal through the watermark."""
    today = today or clock.ledger_today()
    normalized = symbol_of(symbol)
    close = checked(core.check_price, close, "close")
    if price_date > today:
        raise LedgerError(f"a close cannot be dated in the future ({price_date.isoformat()})")
    # The symbol first (#415): no write can start holding it on a manual
    # account until this commits, and one already doing so has committed,
    # so the account set read next is complete.
    projection.lock_symbol(session, normalized)
    # Lock every account the price moves BEFORE writing (projection.lock_accounts).
    accounts = projection.lock_accounts(session, projection.accounts_holding(session, normalized))
    previous = session.execute(
        select(SecurityPrice.close).where(
            SecurityPrice.symbol == normalized,
            SecurityPrice.price_date == price_date,
            SecurityPrice.source == core.SOURCE_MANUAL,
        )
    ).scalar_one_or_none()
    stmt = pg_insert(SecurityPrice).values(
        symbol=normalized, price_date=price_date, source=core.SOURCE_MANUAL, close=close
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["symbol", "price_date", "source"],
            set_={"close": stmt.excluded.close, "fetched_at": func.now()},
        )
    )
    feed_accounts = overlay.accounts_valued_from(session, normalized, price_date)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="price.record",
        entity_type="price",
        before=(
            {"symbol": normalized, "date": price_date.isoformat(), "close": str(previous)}
            if previous is not None
            else None
        ),
        after={
            "symbol": normalized,
            "date": price_date.isoformat(),
            "close": plain(close),
            "feed_accounts_revalued": len(feed_accounts),
        },
    )
    # The closes every account reads, loaded once from the day before the
    # price (#404): each projection computes only its rows from price_date.
    books = projection.price_books(
        session,
        projection.symbols_of(session, [a.id for a in accounts]),
        upper=today,
        start=price_date,
    )
    changed = [price_date] if feed_accounts else []
    for account in accounts:
        result = projection.project_account(
            session, account, from_date=price_date, today=today, books=books, mark_dirty=False
        )
        if result.changed_from is not None:
            changed.append(result.changed_from)
    if changed:
        # Once, after every projection and the account locks
        # (projection.lock_accounts), like every holdings writer: the
        # watermark comes last and is held from here to the commit only.
        balances.mark_dirty(session, min(changed), networth_only=True)
    return PriceRecorded(
        symbol=normalized,
        price_date=price_date,
        close=close,
        previous=Decimal(previous) if previous is not None else None,
        accounts=len(accounts),
        feed_accounts=len(feed_accounts),
    )


@dataclass(frozen=True)
class ClosesRecorded:
    """What ``record_closes`` stored: closes that were new, closes that
    replaced a different manual close of the same date, the ones already
    stored as given, and per symbol the earliest date it wrote."""

    new: int
    changed: int
    unchanged: int
    earliest: dict[str, date]
    accounts: int  # accounts with positions re-projected (decision 340)


def manual_closes(session: Session, symbols: Iterable[str]) -> dict[str, dict[date, Decimal]]:
    """The manual closes stored for these (normalized) symbols, by date."""
    wanted = sorted(set(symbols))
    out: dict[str, dict[date, Decimal]] = {symbol: {} for symbol in wanted}
    if not wanted:
        return out
    for symbol, price_date, close in session.execute(
        select(SecurityPrice.symbol, SecurityPrice.price_date, SecurityPrice.close).where(
            SecurityPrice.symbol.in_(wanted), SecurityPrice.source == core.SOURCE_MANUAL
        )
    ):
        out[symbol][price_date] = Decimal(close)
    return out


def record_closes(
    session: Session,
    closes: Mapping[str, Mapping[date, Decimal]],
    *,
    token: ApiToken | None,
    source_note: str,
    today: date | None = None,
    project: bool = True,
) -> ClosesRecorded:
    """Record many manual closes at once: a price history a person brings
    (issue #811, decision 170). Each is what ``record_price`` stores, an
    upsert of that symbol and date, so a close already stored as given writes
    nothing and running it again changes nothing. One ``price.import`` audit
    row per symbol that changed says how many closes it took and over which
    dates, and ``source_note`` where they came from; the closes themselves
    are in ``security_prices``.

    Every account holding one of the symbols is re-projected once,
    from the earliest date written, and net worth is marked dirty once
    (``project=False`` leaves both to a caller that projects anyway and
    reads ``earliest``). The caller holds the lock of every account it wrote
    positions on; the symbols are locked here, in order, before the holders
    are read (#415)."""
    today = today or clock.ledger_today()
    wanted: dict[str, dict[date, Decimal]] = {}
    for raw, by_date in closes.items():
        symbol = symbol_of(raw)
        for price_date, close in by_date.items():
            if price_date > today:
                raise LedgerError(
                    f"a close cannot be dated in the future ({price_date.isoformat()})"
                )
            wanted.setdefault(symbol, {})[price_date] = checked(core.check_price, close, "close")
    for symbol in sorted(wanted):
        projection.lock_symbol(session, symbol)
    stored = manual_closes(session, wanted)
    new = changed = unchanged = 0
    earliest: dict[str, date] = {}
    for symbol in sorted(wanted):
        have = stored[symbol]
        fresh = {d: c for d, c in wanted[symbol].items() if d not in have}
        differing = {d: c for d, c in wanted[symbol].items() if d in have and have[d] != c}
        unchanged += len(wanted[symbol]) - len(fresh) - len(differing)
        rows = sorted({**fresh, **differing}.items())
        if not rows:
            continue
        new += len(fresh)
        changed += len(differing)
        earliest[symbol] = rows[0][0]
        for offset in range(0, len(rows), _INSERT_BATCH):
            stmt = pg_insert(SecurityPrice).values(
                [
                    {
                        "symbol": symbol,
                        "price_date": price_date,
                        "source": core.SOURCE_MANUAL,
                        "close": close,
                    }
                    for price_date, close in rows[offset : offset + _INSERT_BATCH]
                ]
            )
            session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["symbol", "price_date", "source"],
                    set_={"close": stmt.excluded.close, "fetched_at": func.now()},
                )
            )
        audit.record(
            session,
            actor_token_id=token.id if token else None,
            action="price.import",
            entity_type="price",
            after={
                "symbol": symbol,
                "closes": len(fresh),
                "replaced": len(differing),
                "first": rows[0][0].isoformat(),
                "last": rows[-1][0].isoformat(),
                "source_note": source_note,
            },
        )
    accounts: list[Account] = []
    if project and earliest:
        start = min(earliest.values())
        holders: set[uuid.UUID] = set()
        for symbol in sorted(earliest):
            holders.update(projection.accounts_holding(session, symbol))
        accounts = projection.lock_accounts(session, holders)
        books = projection.price_books(
            session,
            projection.symbols_of(session, [a.id for a in accounts]),
            upper=today,
            start=start,
        )
        dirty = []
        for account in accounts:
            result = projection.project_account(
                session, account, from_date=start, today=today, books=books, mark_dirty=False
            )
            if result.changed_from is not None:
                dirty.append(result.changed_from)
        # A feed row the feed values at 0 is valued from a stored close on
        # read (decision 92): net worth heals from the first such date.
        revalued = overlay.first_revalued(session, earliest)
        if revalued is not None:
            dirty.append(revalued)
        if dirty:
            balances.mark_dirty(session, min(dirty), networth_only=True)
    return ClosesRecorded(
        new=new, changed=changed, unchanged=unchanged, earliest=earliest, accounts=len(accounts)
    )


def list_prices(
    session: Session,
    *,
    symbol: str,
    start: date | None = None,
    end: date | None = None,
    limit: int = 100,
) -> list[SecurityPrice]:
    stmt = select(SecurityPrice).where(SecurityPrice.symbol == symbol_of(symbol))
    if start is not None:
        stmt = stmt.where(SecurityPrice.price_date >= start)
    if end is not None:
        stmt = stmt.where(SecurityPrice.price_date <= end)
    return list(
        session.execute(
            stmt.order_by(SecurityPrice.price_date.desc(), SecurityPrice.source).limit(limit)
        ).scalars()
    )


def open_symbols(session: Session, *, today: date | None = None) -> dict[str, date]:
    """Symbols HELD today — more than zero shares in an open position on an
    open manual account — each with the earliest ``opened_on`` among those
    positions. A position sold down to zero but not closed yet holds nothing:
    its symbol is not fetched daily, never turns stale, and is not listed in
    the status."""
    today = today or clock.ledger_today()
    positions = list(
        session.execute(
            select(Position)
            .join(Account, Account.id == Position.account_id)
            .where(
                Position.closed_at.is_(None),
                Account.holdings_source == "manual",
                Account.closed_at.is_(None),
            )
        ).scalars()
    )
    events = projection.position_events(session, [p.id for p in positions])
    held: dict[str, date] = {}
    for position in positions:
        facts = [projection.event_fact(row) for row in events.get(position.id, [])]
        try:
            holds = core.Timeline(core.quantity_timeline(facts)).quantity_on(today) > 0
        except (core.NegativeQuantity, core.OutOfRange):
            holds = True  # never stored by the writes; keep fetching, never break the job
        if holds:
            opened = held.get(position.symbol)
            held[position.symbol] = (
                position.opened_on if opened is None else min(opened, position.opened_on)
            )
    return held


def watched_books(session: Session, *, today: date) -> dict[str, core.PriceBook | None]:
    """The symbols whose close can turn stale, each with the book its value
    reads: those held today by a manual position (``open_symbols``; every
    close, feed-implied ones included), and those the overlay values from a
    stored close in a feed account's newest set (decision 92: stored closes
    only, as the overlay reads them; a lapsed weekly price must not carry an
    old close silently). Both show in ``price.stale``, ``/prices/status``
    and ``whats_new`` the same way.

    Each book answers for ``today`` only (``book.on(today)``): the newest
    closes at or before it, never the symbol's whole history (#404)."""
    manual = set(open_symbols(session, today=today))
    overlaid = overlay.overlaid_symbols(session, today=today) - manual
    books: dict[str, core.PriceBook | None] = dict.fromkeys(manual | overlaid)
    books.update(projection.latest_books(session, manual, today=today))
    books.update(
        overlay.stored_books(session, overlaid, upper=today, start=today + timedelta(days=1))
    )
    return books


def fetch_needs(session: Session, *, today: date) -> dict[str, list[core.Range]]:
    """Per symbol, the dates it needs closes for (``core.needed_ranges``):
    every position on a manual account, closed positions and closed accounts
    included (their history is valued with the closes too), adds its held
    span read from its EFFECTIVE events (``core.held_span``): from the first
    day it holds shares to the last, which is today while it still holds
    them, the account's close date for a closed account (the projection's
    ``upper_bound``), else the day before the date that sold it down to
    zero. A reversed event adds nothing; two positions' spans stay apart, so
    the dates between them are not asked for."""
    rows = session.execute(
        select(Position, Account)
        .join(Account, Account.id == Position.account_id)
        .where(Account.holdings_source == "manual")
    ).all()
    events = projection.position_events(session, [position.id for position, _a in rows])
    spans: dict[str, list[core.Range]] = {}
    for position, account in rows:
        upper = projection.upper_bound(account, today)
        facts = [projection.event_fact(row) for row in events.get(position.id, [])]
        try:
            span = core.held_span(core.quantity_timeline(facts), upper)
        except (core.NegativeQuantity, core.OutOfRange):
            # Never stored by the writes; ask for the widest range rather
            # than break the job.
            span = (position.opened_on, upper) if position.opened_on <= upper else None
        if span is not None:
            spans.setdefault(position.symbol, []).append(span)
    return {symbol: core.needed_ranges(found) for symbol, found in spans.items()}


def feed_needs(session: Session, *, today: date) -> dict[str, list[core.Range]]:
    """Per ticker, the dates the zero-valued feed rows need closes for
    (#680): each row is valued from the close in effect on its own date
    (decision 92), so each row's date is a one-day span, widened by
    ``core.needed_ranges`` to the week before it and merged."""
    return {
        symbol: core.needed_ranges((day, day) for day in days)
        for symbol, days in overlay.priced_dates(session, today=today).items()
    }


def feed_held_needs(session: Session, *, today: date) -> dict[str, list[core.Range]]:
    """Per ticker, the dates every feed snapshot holding it needs a close for
    (#1344, decision 345): from its first feed row a week before, to today
    while an open account's newest feed set still holds it, else its last
    row. Performance values a holding's own total return from these. A
    symbol that can never be a ticker is never asked (``normalized``)."""
    rows = session.execute(
        text(
            """
WITH newest AS (
    SELECT account_id, max(as_of) AS as_of FROM holdings_snapshots
    WHERE source = 'feed' AND as_of <= :today GROUP BY account_id
)
SELECT h.symbol, min(h.as_of), max(h.as_of),
       bool_or(h.as_of = n.as_of AND a.closed_at IS NULL)
FROM holdings_snapshots h
JOIN newest n ON n.account_id = h.account_id
JOIN accounts a ON a.id = h.account_id
WHERE h.source = 'feed' AND h.quantity > 0 AND h.as_of <= :today
GROUP BY h.symbol
"""
        ),
        {"today": today},
    ).all()
    spans: dict[str, list[core.Range]] = {}
    for symbol, first, last, held_now in rows:
        ticker = overlay.normalized(symbol)
        if ticker is not None:
            spans.setdefault(ticker, []).append((first, today if held_now else last))
    return {ticker: core.needed_ranges(found) for ticker, found in spans.items()}


def benchmark_needs(session: Session, *, today: date) -> dict[str, list[core.Range]]:
    """Per configured benchmark (``price_benchmarks``, #1344, decision 345),
    the dates a comparison can reach: from the earliest day an investment
    account has a value or a live lot was acquired, a week before, to today.
    None while no investment account has anything to compare, and with no
    securities provider: a benchmark nobody can fetch is not a missed
    price (its comparison answers ``no_provider``)."""
    settings = appsettings.effective()
    if settings.price_provider == "none" or not settings.price_benchmarks:
        return {}
    ranges = _comparison_ranges(session, today)
    return {symbol: list(ranges) for symbol in settings.price_benchmarks} if ranges else {}


def class_benchmark_needs(session: Session, *, today: date) -> dict[str, list[core.Range]]:
    """The class ETFs (``price_class_benchmarks``, #1347, decision 374) of
    every class a stored target weights, over the dates a comparison can
    reach (``benchmark_needs``' window). Whatever ``price_benchmarks`` holds:
    the blend needs its legs, not the benchmark list. None with no
    securities provider."""
    from purser.investments.allocation import CLASSES

    settings = appsettings.effective()
    etfs = settings.price_class_benchmarks
    if settings.price_provider == "none" or not etfs:
        return {}
    symbols = {etfs[cls] for cls in weighted_classes(session) if cls in etfs}
    if not symbols:
        return {}
    ranges = _comparison_ranges(session, today)
    ordered = [etfs[c] for c in CLASSES if c in etfs and etfs[c] in symbols]
    return {symbol: list(ranges) for symbol in dict.fromkeys(ordered)} if ranges else {}


def weighted_classes(session: Session) -> set[str]:
    """The classes any stored target gives a weight (decision 373)."""
    from purser.investments.allocation import CLASSES

    row = session.execute(
        select(*(func.bool_or(getattr(TargetMix, cls) > 0) for cls in CLASSES))
    ).one()
    return {cls for cls, weighted in zip(CLASSES, row, strict=True) if weighted}


def _comparison_ranges(session: Session, today: date) -> list[core.Range]:
    """The dates a comparison can reach: from a week before the earliest
    day an investment account has a value or a live lot was acquired, to
    today; none while nothing is there to compare."""
    first = session.execute(
        text(
            """
SELECT LEAST(
    (SELECT min(h.as_of) FROM holdings_snapshots h
       JOIN accounts a ON a.id = h.account_id WHERE a.type = 'brokerage'),
    (SELECT min(r.date) FROM account_running_balances r
       JOIN accounts a ON a.id = r.account_id WHERE a.type = 'brokerage'),
    (SELECT min(l.acquired_on) FROM lots l WHERE l.voided_at IS NULL))
"""
        )
    ).scalar_one_or_none()
    if first is None or first > today:
        return []
    return list(core.needed_ranges([(first, today)]))


@dataclass(frozen=True)
class Needs:
    """What the price job asks for. ``now``: the symbols current valuations
    need (manual positions, zero-valued feed rows), asked first; ``later``:
    the symbols only performance needs (feed-held tickers, benchmarks),
    asked after them, so a provider's limit cuts off those, never a current
    position's close (#1344). ``quiet``: the symbols only feed rows need,
    whose not-found is no failure (decision 137)."""

    ranges: dict[str, list[core.Range]]
    quiet: frozenset[str]
    later: frozenset[str]
    # The symbols a current valuation needs today: held now by a manual
    # position, or by a zero-valued feed row of today's set. Asked first,
    # before symbols whose windows are history only (#1344).
    current: frozenset[str] = frozenset()

    def order(self, symbol: str) -> tuple[int, str]:
        """Current closes first, then history, then performance's."""
        if symbol in self.current:
            return (0, symbol)
        return (2 if symbol in self.later else 1, symbol)


def all_needs(session: Session, *, today: date) -> Needs:
    """What the price job asks a provider for: the manual positions' needs
    (``fetch_needs``), the zero-valued feed rows' (``feed_needs``), every
    feed-held ticker's (``feed_held_needs``), the benchmarks'
    (``benchmark_needs``) and the class ETFs' (``class_benchmark_needs``),
    merged per symbol. A symbol set to skip the
    providers (``security_settings.price_by_hand``, #686) is never asked."""
    by_hand = {s for s, setting in symbol_settings(session).items() if setting.price_by_hand}

    def kept(found: dict[str, list[core.Range]]) -> dict[str, list[core.Range]]:
        return {s: r for s, r in found.items() if s not in by_hand}

    manual = kept(fetch_needs(session, today=today))
    feed = kept(feed_needs(session, today=today))
    held = kept(feed_held_needs(session, today=today))
    benchmarks = kept(benchmark_needs(session, today=today))
    benchmarks |= {
        s: _merge(benchmarks.get(s, []), r)
        for s, r in kept(class_benchmark_needs(session, today=today)).items()
    }
    needs: dict[str, list[core.Range]] = {}
    for found in (manual, feed, held, benchmarks):
        for symbol, ranges in found.items():
            needs[symbol] = _merge(needs.get(symbol, []), ranges)
    now = set(manual) | set(feed)
    current = {
        symbol
        for found in (manual, feed)
        for symbol, ranges in found.items()
        if any(last >= today for _first, last in ranges)
    }
    return Needs(
        ranges=needs,
        quiet=frozenset((set(feed) | set(held)) - set(manual) - set(benchmarks)),
        later=frozenset(set(needs) - now),
        current=frozenset(current),
    )


def _merge(a: list[core.Range], b: list[core.Range]) -> list[core.Range]:
    """Two symbols' needed ranges as one sorted, merged list."""
    out: list[core.Range] = []
    for first, last in sorted([*a, *b]):
        if out and first <= out[-1][1] + timedelta(days=1):
            out[-1] = (out[-1][0], max(out[-1][1], last))
        else:
            out.append((first, last))
    return out


def _answered(session: Session, source: str, symbols: list[str]) -> dict[str, list[core.Range]]:
    """Per symbol, the date ranges ``source`` has answered for good
    (inclusive; Postgres keeps a daterange half-open, so the upper bound is
    the day after)."""
    rows = session.execute(
        text(
            "SELECT a.symbol, lower(r), upper(r) - 1"
            " FROM price_answered a, unnest(a.answered) AS r"
            " WHERE a.source = :source AND a.symbol = ANY(:symbols)"
        ),
        {"source": source, "symbols": symbols},
    ).all()
    out: dict[str, list[core.Range]] = {}
    for symbol, first, last in rows:
        out.setdefault(symbol, []).append((first, last))
    return out


def _record_answered(
    session: Session, symbol: str, source: str, start: date, through: date
) -> None:
    """Add [start, through] to the ranges ``source`` has answered for good
    for ``symbol`` (a multirange union: ranges that touch merge)."""
    session.execute(
        text(
            "INSERT INTO price_answered AS a (symbol, source, answered)"
            " VALUES (:symbol, :source, datemultirange(daterange(:start, :through, '[]')))"
            " ON CONFLICT (symbol, source) DO UPDATE"
            " SET answered = a.answered + excluded.answered, updated_at = now()"
        ),
        {"symbol": symbol, "source": source, "start": start, "through": through},
    )


@dataclass(frozen=True)
class ProbeResult:
    """A provider key test (#682): whether the provider answered closes for
    its probe symbol, and if not, the HTTP status and a fixed reason phrase
    (never the key or a provider message)."""

    ok: bool
    provider: str
    status: int | None = None
    reason: str | None = None


PROBE_DAYS = 10  # a window that holds trading days whatever the calendar


def make_provider(
    name: str, key: str | None, *, client: httpx.Client | None = None
) -> PriceProvider:
    """The provider class for ``name`` with ``key`` (Coinbase takes none)."""
    if name == COINBASE:
        return CoinbaseProvider(client=client)
    assert key is not None
    if name == TIINGO:
        return TiingoProvider(key, client=client)
    if name == EODHD:
        return EodhdProvider(key, client=client)
    if name == TWELVEDATA:
        return TwelveDataProvider(key, client=client)
    raise ValueError(f"unknown price provider {name!r}")


def stored_key(name: str) -> str | None:
    """The stored key entered for provider ``name`` (#686), whichever slot
    holds it, else None: a key never reaches a provider it was not entered
    for (#698), whatever the provider settings say now."""
    return appsettings.price_key_for(name)


def probe_provider(
    name: str | None = None,
    key: str | None = None,
    *,
    client: httpx.Client | None = None,
    today: date | None = None,
) -> ProbeResult:
    """Ask a provider for its probe symbol's last ``PROBE_DAYS`` of closes
    (#682): with ``key`` (one being entered, never stored here) or the stored
    key, and ``name`` or the configured provider. Stores nothing, writes no
    audit row: it changes nothing. A refused key is a ``PriceFetchError``
    like any fetch failure, so its status and fixed reason are all that is
    reported. ``coinbase`` (the crypto provider, #1211) takes no key and
    asks for ``BTC-USD``."""
    today = today or clock.ledger_today()
    name = name or appsettings.effective().price_provider
    if name == "none":
        return ProbeResult(False, name, None, "no price provider is selected")
    if name != COINBASE:
        key = key or stored_key(name)
        if not key:
            return ProbeResult(False, name, None, "no API key is set")
    try:
        provider = make_provider(name, key, client=client)
        closes = provider.closes(provider.probe_symbol, today - timedelta(days=PROBE_DAYS), today)
    except PriceFetchError as exc:
        return ProbeResult(False, name, exc.status, exc.reason)
    except inert.InertError:
        raise  # an inert copy's refusal is no failed probe (decision 200)
    except Exception as exc:  # never the message: it could carry request data
        return ProbeResult(False, name, None, type(exc).__name__)
    if not closes:
        return ProbeResult(False, name, 200, "no closes returned")
    return ProbeResult(True, name)


def configured_provider(
    *, client: httpx.Client | None = None
) -> tuple[PriceProvider | None, str | None]:
    """The provider the config selects, or None with the reason."""
    return _provider(appsettings.effective().price_provider, "provider", client)


def configured_fallback(
    *, client: httpx.Client | None = None
) -> tuple[PriceProvider | None, str | None]:
    """The fallback provider the config selects (#686), or None with the
    reason (None, None when no fallback is selected)."""
    name = appsettings.effective().price_fallback_provider
    if name == "none":
        return None, None
    return _provider(name, "fallback provider", client)


def configured_crypto_provider(
    *, client: httpx.Client | None = None
) -> tuple[PriceProvider | None, str | None]:
    """The crypto price provider the config selects (#1211, decision 239),
    or None with the reason: crypto prices are off by default."""
    name = appsettings.effective().price_crypto_provider
    if name == "none":
        return None, "crypto prices are off (Settings, Market data)"
    if name not in CRYPTO_PROVIDERS:
        return None, f"unknown crypto price provider {name!r}"
    return make_provider(name, None, client=client), None


def _provider(
    name: str, role: str, client: httpx.Client | None
) -> tuple[PriceProvider | None, str | None]:
    if name == "none":
        return None, "no price provider is configured"
    if name not in PROVIDERS:
        return None, f"unknown price provider {name!r}"
    key = stored_key(name)
    if not key:
        return None, f"the {name} {role} has no API key (Settings, Market data)"
    return make_provider(name, key, client=client), None


def symbol_settings(session: Session) -> dict[str, SecuritySetting]:
    """Per-symbol price settings (#686): aliases and price-by-hand."""
    return {s.symbol: s for s in session.execute(select(SecuritySetting)).scalars()}


# A provider's spelling of a ticker: letters, digits and the separators
# exchanges and share classes use (VOD.LSE, BRK-B.US, RY.TO), bounded.
ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-_^=]{0,31}$")


def set_symbol_settings(
    session: Session,
    *,
    symbol: str,
    skip_providers: bool | None,
    aliases: dict[str, str] | None,
    token: ApiToken | None,
    kind: str | None = None,
    today: date | None = None,
) -> SecuritySetting | None:
    """Set one symbol's price settings (#686, decision 139): its ticker as
    each provider spells it, whether the providers are skipped for it (its
    closes are entered by hand; stored as ``price_by_hand``), and its type
    (#1211, decision 239): ``security`` or ``crypto``. A crypto symbol is
    asked only of the crypto provider (Coinbase, as its USD pair:
    ``providers.coinbase_pair``), a security never of it. A setting given as
    None keeps what is stored. A provider whose alias changed, and every
    provider when the type changed, forgets what it answered for the symbol
    (its ``price_answered`` row), so the symbol is asked again. A type change
    also deletes, in the same write, the closes the old type's providers
    stored for the symbol (the securities providers' when it becomes crypto,
    Coinbase's when it becomes a security; manual closes never), so they
    never value it again, and re-projects its holders as
    ``drop_provider_closes`` does. Settings back at their defaults delete
    the row (None is returned). Audited ``price.symbol_settings``, the
    deleted closes counted in it (``provider_closes_dropped``)."""
    normalized = symbol_of(symbol)
    row = session.get(SecuritySetting, normalized, with_for_update=True)
    previous = dict(row.aliases) if row is not None else {}
    before = (
        {
            "symbol": normalized,
            "kind": row.kind,
            "skip_providers": row.price_by_hand,
            "aliases": previous,
        }
        if row is not None
        else None
    )
    if kind is None:
        kind = row.kind if row is not None else SECURITY
    if kind not in KINDS:
        raise LedgerError(f"kind must be one of {', '.join(KINDS)}")
    if skip_providers is None:
        skip_providers = row.price_by_hand if row is not None else False
    clean: dict[str, str] = {}
    for provider, alias in (previous if aliases is None else aliases).items():
        if provider not in (*PROVIDERS, *CRYPTO_PROVIDERS):
            raise LedgerError(f"unknown price provider {provider!r}")
        alias = alias.strip()
        if not alias:
            continue
        if not ALIAS_PATTERN.match(alias):
            raise LedgerError(
                f"the {provider} ticker must be 1-32 letters, digits or . - _ ^ = (e.g. VOD.LSE)"
            )
        if provider == COINBASE:
            alias = checked(coinbase_pair, normalized, alias)
        clean[provider] = alias
    if kind == CRYPTO and COINBASE not in clean:
        checked(coinbase_pair, normalized)  # the symbol itself must read as a USD pair
    stored_kind = row.kind if row is not None else SECURITY
    every = (*PROVIDERS, *CRYPTO_PROVIDERS)
    changed = (
        set(every) if kind != stored_kind else {p for p in every if previous.get(p) != clean.get(p)}
    )
    if changed:
        session.execute(
            text("DELETE FROM price_answered WHERE symbol = :symbol AND source = ANY(:sources)"),
            {"symbol": normalized, "sources": sorted(changed)},
        )
    dropped: _Dropped | None = None
    if kind != stored_kind:
        old_providers = PROVIDERS if kind == CRYPTO else CRYPTO_PROVIDERS
        dropped = _drop_closes(
            session, normalized, old_providers, today=today or clock.ledger_today()
        )
    default = not skip_providers and not clean and kind == SECURITY
    if default:
        if row is not None:
            session.delete(row)
        result = None
    else:
        if row is None:
            row = SecuritySetting(symbol=normalized)
            session.add(row)
        if (row.price_by_hand, row.aliases, row.kind) != (skip_providers, clean, kind):
            row.price_by_hand = skip_providers
            row.aliases = clean
            row.kind = kind
            row.updated_at = datetime.now(UTC)
        result = row
    after: dict[str, Any] | None = (
        {"symbol": normalized, "kind": kind, "skip_providers": skip_providers, "aliases": clean}
        if not default
        else None
    )
    if dropped is not None:
        after = {
            **(after or {"symbol": normalized, "kind": kind}),
            "provider_closes_dropped": dropped.summary(),
        }
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="price.symbol_settings",
        entity_type="price",
        before=before,
        after=after,
    )
    session.flush()
    return result


def symbol_kind(session: Session, symbol: str) -> str:
    """A symbol's type (decision 239): ``crypto`` or ``security`` (the
    default, also for a symbol with no settings)."""
    row = session.get(SecuritySetting, symbol)
    return row.kind if row is not None else SECURITY


def set_symbol_kind(session: Session, symbol: str, kind: str, *, token: ApiToken | None) -> None:
    """Make ``symbol`` a ``kind`` (a new holding recorded as crypto, #1211):
    its other settings are kept, and nothing is written when it is that
    type already."""
    if kind not in KINDS:
        raise LedgerError(f"kind must be one of {', '.join(KINDS)}")
    if symbol_kind(session, symbol_of(symbol)) != kind:
        set_symbol_settings(
            session, symbol=symbol, skip_providers=None, aliases=None, kind=kind, token=token
        )


def crypto_symbols(session: Session) -> frozenset[str]:
    """The symbols typed crypto (decision 239)."""
    return frozenset(
        session.execute(select(SecuritySetting.symbol).where(SecuritySetting.kind == CRYPTO))
        .scalars()
        .all()
    )


@dataclass(frozen=True)
class ProviderClosesDropped:
    symbol: str
    dropped: int
    first: date | None
    last: date | None
    accounts: int  # accounts with positions re-projected (decision 340)
    feed_accounts: int  # accounts whose zero-valued feed rows are valued anew
    skip_providers: bool


@dataclass(frozen=True)
class _Dropped:
    """What ``_drop_closes`` deleted and re-projected."""

    dates: list[date]
    sources: dict[str, int]
    accounts: int
    feed_accounts: int

    @property
    def first(self) -> date | None:
        return self.dates[0] if self.dates else None

    @property
    def last(self) -> date | None:
        return self.dates[-1] if self.dates else None

    def summary(self) -> dict[str, Any]:
        return {
            "closes": len(self.dates),
            "first": self.first.isoformat() if self.first else None,
            "last": self.last.isoformat() if self.last else None,
            "sources": self.sources,
        }


def _drop_closes(
    session: Session, symbol: str, sources: Iterable[str] | None, *, today: date
) -> _Dropped:
    """Delete ``symbol``'s stored closes from ``sources`` (None: every
    provider; manual closes never), then re-project every account holding
    it from the first deleted date and mark net worth dirty from
    there, also where a feed row is valued from those closes. Takes the
    symbol's lock, then its holders', as ``record_price`` (#415)."""
    projection.lock_symbol(session, symbol)
    accounts = projection.lock_accounts(session, projection.accounts_holding(session, symbol))
    condition = (
        SecurityPrice.source != core.SOURCE_MANUAL
        if sources is None
        else SecurityPrice.source.in_(sorted(sources))
    )
    rows = session.execute(
        delete(SecurityPrice)
        .where(SecurityPrice.symbol == symbol, condition)
        .returning(SecurityPrice.price_date, SecurityPrice.source)
    ).all()
    dates = sorted(row.price_date for row in rows)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.source] = counts.get(row.source, 0) + 1
    feed_accounts: list[uuid.UUID] = []
    if dates:
        first = dates[0]
        feed_accounts = overlay.accounts_valued_from(session, symbol, first)
        books = projection.price_books(
            session,
            projection.symbols_of(session, [a.id for a in accounts]),
            upper=today,
            start=first,
        )
        changed = [first] if feed_accounts else []
        for account in accounts:
            result = projection.project_account(
                session, account, from_date=first, today=today, books=books, mark_dirty=False
            )
            if result.changed_from is not None:
                changed.append(result.changed_from)
        if changed:
            balances.mark_dirty(session, min(changed), networth_only=True)
    return _Dropped(
        dates=dates,
        sources=counts,
        accounts=len(accounts) if dates else 0,
        feed_accounts=len(feed_accounts),
    )


def drop_provider_closes(
    session: Session, *, symbol: str, token: ApiToken | None, today: date | None = None
) -> ProviderClosesDropped:
    """Delete every close the price providers stored for ``symbol`` (#1017),
    say the closes of a listed security that shares the ticker of a holding
    priced by hand. Manual closes stay. What the providers answered for the
    symbol is forgotten too (``price_answered``), so the next fetch asks
    again unless the symbol is priced by hand (``set_symbol_settings``):
    nothing is lost that a fetch cannot bring back. Every account holding
    it is re-projected from the first dropped date, and net worth
    heals from there. Audited ``price.drop_provider_closes``."""
    today = today or clock.ledger_today()
    normalized = symbol_of(symbol)
    dropped = _drop_closes(session, normalized, None, today=today)
    session.execute(
        text("DELETE FROM price_answered WHERE symbol = :symbol"), {"symbol": normalized}
    )
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="price.drop_provider_closes",
        entity_type="price",
        before={"symbol": normalized, **dropped.summary()},
        after=None,
    )
    setting = session.get(SecuritySetting, normalized)
    return ProviderClosesDropped(
        symbol=normalized,
        dropped=len(dropped.dates),
        first=dropped.first,
        last=dropped.last,
        accounts=dropped.accounts,
        feed_accounts=dropped.feed_accounts,
        skip_providers=setting is not None and setting.price_by_hand,
    )


# Rows per INSERT: a backfill of years is a few statements, well inside
# Postgres' 65,535 bind parameters (four per row).
_INSERT_BATCH = 1000


def _insert_closes(
    session: Session,
    symbol: str,
    source: str,
    closes: list[tuple[date, Decimal]],
    factors: Mapping[date, Decimal] | None = None,
) -> list[date]:
    """Insert new closes, one multi-row INSERT per batch. An existing
    (symbol, date, source) keeps its close (a close does not change once
    published) and takes the answer's total-return factor (#1344, decision
    345) when the answer has one: ``COALESCE`` keeps a stored factor when
    this answer has none (its first row), so a factor is filled, never
    erased. Returns the dates actually inserted (not the ones updated)."""
    inserted: list[date] = []
    factors = factors or {}
    # One row per date, the first close given for it, as one INSERT per close
    # kept it (a close does not change once published).
    first: dict[date, Decimal] = {}
    for day, close in closes:
        first.setdefault(day, close)
    unique = sorted(first.items())
    for start in range(0, len(unique), _INSERT_BATCH):
        batch = unique[start : start + _INSERT_BATCH]
        stmt = pg_insert(SecurityPrice).values(
            [
                {
                    "symbol": symbol,
                    "price_date": day,
                    "source": source,
                    "close": close,
                    "total_return_factor": factors.get(day),
                }
                for day, close in batch
            ]
        )
        factor_now = func.coalesce(
            stmt.excluded.total_return_factor, SecurityPrice.total_return_factor
        )
        upsert = stmt.on_conflict_do_update(
            index_elements=["symbol", "price_date", "source"],
            set_={"total_return_factor": factor_now},
            # Touch a stored row only when its factor changes.
            where=SecurityPrice.total_return_factor.is_distinct_from(factor_now),
        ).returning(SecurityPrice.price_date, text("xmax = 0"))
        # ``xmax = 0`` is a row this statement inserted, not one it updated.
        inserted.extend(day for day, fresh in session.execute(upsert) if fresh)
    return inserted


def _update_factors(
    session: Session, symbol: str, source: str, factors: Mapping[date, Decimal]
) -> None:
    """Set the factors an overlap gave on closes already stored (#1344): a
    newer answer's factor wins (a dividend applied late is corrected), and a
    day the overlap had none for keeps its own. No close is inserted."""
    if not factors:
        return
    days = sorted(factors)
    session.execute(
        text(
            """
UPDATE security_prices p SET total_return_factor = v.factor
FROM unnest(CAST(:days AS date[]), CAST(:factors AS numeric[])) AS v(day, factor)
WHERE p.symbol = :symbol AND p.source = :source AND p.price_date = v.day
  AND p.total_return_factor IS DISTINCT FROM v.factor
"""
        ),
        {"symbol": symbol, "source": source, "days": days, "factors": [factors[d] for d in days]},
    )


def _failure(exc: PriceFetchError) -> dict[str, Any]:
    """One symbol's entry in a run's ``failed`` list (and its audit row)."""
    return {"symbol": exc.symbol, "status": exc.status, "reason": exc.reason}


def _fetch_failed(
    session: Session, provider: str, exc: PriceFetchError, today: date, *, kind: str = "fetch"
) -> None:
    """One ``price.fetch_failed`` event per symbol, kind and day, however
    often the fetch runs: a refused request (``fetch``) and closes dropped as
    absurd (``dropped``) are each reported. Logged with the symbol, status
    and reason only — never the key (a reason is a fixed phrase or an
    exception's class name). Overlapping runs cannot both emit
    (``events.emit_once``, #405)."""
    log.warning(
        "price.fetch_failed",
        provider=provider,
        symbol=exc.symbol,
        status=exc.status,
        reason=exc.reason,
    )
    key = f"{exc.symbol}:{today.isoformat()}" + (":dropped" if kind == "dropped" else "")
    events.emit_once(
        session,
        type_=FETCH_FAILED_EVENT,
        dedup_key=key,
        entity_type="security",
        payload={
            "provider": provider,
            "symbol": exc.symbol,
            "status": exc.status,
            "reason": exc.reason,
        },
    )


def stale_symbols(
    books: dict[str, core.PriceBook | None], *, today: date, stale_days: int
) -> list[tuple[str, date | None]]:
    """The symbols of ``books`` (``watched_books``) whose close in effect
    today is older than ``stale_days``, or that have no close at all, with
    the date of that close."""
    out: list[tuple[str, date | None]] = []
    for symbol in sorted(books):
        book = books[symbol]
        point = book.on(today) if book is not None else None
        if point is None:
            out.append((symbol, None))
        elif core.stale(point.price_date, today, stale_days):
            out.append((symbol, point.price_date))
    return out


def emit_stale(session: Session, stale: list[tuple[str, date | None]], *, stale_days: int) -> int:
    """``price.stale`` once per symbol per stale close: the dedup key is the
    symbol and the date of the close in effect, so a symbol that turns stale
    again after a fresher close arrived is a new transition and alerts again,
    while a symbol that stays stale on the same close never repeats.
    Overlapping runs cannot both emit (``events.emit_once``, #405)."""
    emitted = 0
    for symbol, as_of in stale:
        key = f"{symbol}:{as_of.isoformat() if as_of is not None else 'none'}"
        if events.emit_once(
            session,
            type_=STALE_EVENT,
            dedup_key=key,
            entity_type="security",
            payload={
                "symbol": symbol,
                "price_as_of": as_of.isoformat() if as_of is not None else None,
                "stale_days": stale_days,
            },
        ):
            emitted += 1
    return emitted


def emit_period_open(session: Session, periods: list[Any], *, stale_days: int) -> int:
    """``holding.period_open`` once per account and switch (#422): its
    manual period has stayed open ``stale_days`` after the switch back to
    the feed. The dedup key is the account and the switch moment, so a
    later switch re-arms it."""
    emitted = 0
    for period in periods:
        if events.emit_once(
            session,
            type_=PERIOD_OPEN_EVENT,
            dedup_key=f"{period.account_id}:{period.switched_at.isoformat()}",
            entity_type="account",
            entity_id=period.account_id,
            payload={
                "account": period.account,
                "since": clock.ledger_date(period.switched_at).isoformat(),
                "stale_days": stale_days,
            },
        ):
            emitted += 1
    return emitted


def emit_unpriced(session: Session, unpriced: list[overlay.Unpriced]) -> int:
    """``holding.unpriced`` once per account and symbol when it turns
    unpriced (decision 92), however often the job runs: the dedup key is the
    account, the symbol and the newest stored close on or before the row
    (``none`` without one), so the line re-arms once the position was
    priced. Overlapping runs cannot both emit (``events.emit_once``)."""
    emitted = 0
    for u in unpriced:
        key = f"{u.account_id}:{u.symbol}:{u.last_close.isoformat() if u.last_close else 'none'}"
        if events.emit_once(
            session,
            type_=UNPRICED_EVENT,
            dedup_key=key,
            entity_type="account",
            entity_id=u.account_id,
            payload={
                "account": u.account,
                "symbol": u.symbol,
                "quantity": plain(u.quantity),
                "as_of": u.as_of.isoformat(),
                # The symbol can never be a ticker: no recorded close values it.
                "unpriceable": u.unpriceable,
            },
        ):
            emitted += 1
    return emitted


@dataclass(frozen=True)
class _Answer:
    """What the provider answered for one window: its closes, or the failure
    (whatever the call raised, as a ``PriceFetchError``)."""

    start: date
    end: date
    closes: list[tuple[date, Decimal]] | None
    failure: PriceFetchError | None


# How far before a window its provider call starts (#1344): more than a long
# weekend, so a window's first trading day has its predecessor in the answer.
OVERLAP = timedelta(days=7)


def _overlap(start: date) -> date:
    try:
        return start - OVERLAP
    except OverflowError:
        return date.min


def _within(closes: list[tuple[date, Decimal]], start: date, end: date) -> Closes:
    """The closes (and their factors) of the window ``[start, end]``; the
    overlap rows' factors ride along in ``outside_factors``, to be set on
    the closes already stored for those days (``_update_factors``)."""
    kept = Closes([(day, close) for day, close in closes if start <= day <= end])
    kept.dropped_days = [day for day in getattr(closes, "dropped_days", []) if start <= day <= end]
    kept.dropped = len(kept.dropped_days)
    factors: dict[date, Decimal] = getattr(closes, "factors", {})
    kept.factors = {day: value for day, value in factors.items() if start <= day <= end}
    kept.outside_factors = {day: value for day, value in factors.items() if not start <= day <= end}
    return kept


def precedes(window: core.Range, answered: Iterable[core.Range]) -> bool:
    """Whether an answered range starts within ``OVERLAP`` after ``window``
    (a symbol's history extended backwards, or two held spans close
    together): the call then runs a week into it, so that range's first
    stored close gets the factor it could not have (#1344)."""
    end = window[1]
    return any(end < first <= end + OVERLAP for first, _last in answered)


def _split_for(provider: PriceProvider, windows: list[core.Range]) -> list[core.Range]:
    """EODHD's free plan serves one year of history (#1344): a window
    reaching further back is asked as its last year first, then the rest,
    so a refusal of the older part never costs a held symbol its recent
    closes. Newest first, as the windows are."""
    if provider.name != EODHD:
        return windows
    out: list[core.Range] = []
    for start, end in windows:
        recent = end - timedelta(days=365)
        if start < recent:
            out.append((recent, end))
            out.append((start, recent - timedelta(days=1)))
        else:
            out.append((start, end))
    return out


def _twelvedata_windows(windows: list[core.Range]) -> list[core.Range]:
    """Twelve Data's free plan spends a few hundred credits a day, so a long
    first backfill spans several runs. Each window is cut into its newest
    ``RECENT_DAYS`` and its history, the history in spans a request can hold
    (``SPAN_DAYS``), newest first: ``_newest_first`` asks every symbol's
    newest part before any history, so the credits run out in history, never
    in a recent close."""
    recent_days = timedelta(days=TwelveDataProvider.RECENT_DAYS)
    span = timedelta(days=TwelveDataProvider.SPAN_DAYS)
    one = timedelta(days=1)
    out: list[core.Range] = []
    for start, end in windows:
        recent = end - recent_days
        if start >= recent:
            out.append((start, end))
            continue
        out.append((recent, end))
        high = recent - one
        while start <= high:
            low = max(start, high - span + one)
            out.append((low, high))
            high = low - one
    return out


_Plan = tuple[
    str, list[core.Range], PriceProvider, PriceProvider | None, list[core.Range], list[core.Range]
]


def _newest_first(plans: list[_Plan]) -> list[_Plan]:
    """Twelve Data plans split in two: each symbol's newest window (its
    recent closes) for every symbol first, then the rest of their windows,
    in the same order. Other providers' plans stay as they are."""
    first: list[_Plan] = []
    rest: list[_Plan] = []
    for plan in plans:
        symbol, windows, asked, fallback, done, history = plan
        if asked.name == TWELVEDATA and len(windows) > 1:
            first.append((symbol, windows[:1], asked, fallback, done, history))
            rest.append((symbol, windows[1:], asked, fallback, done, history))
        else:
            first.append(plan)
    return first + rest


def continues(window: core.Range, answered: Iterable[core.Range]) -> bool:
    """Whether ``window`` picks up where an answered range left off (within
    ``OVERLAP``): its first close then follows a stored one, and the call
    starts a week earlier so that close gets its factor (#1344). A window
    that opens a symbol's history needs no earlier day."""
    start = window[0]
    return any(_overlap(start) <= last < start for _first, last in answered)


def _ask(
    provider: PriceProvider,
    symbol: str,
    windows: list[core.Range],
    *,
    ticker: str | None = None,
    answered: Iterable[core.Range] = (),
) -> list[_Answer]:
    """Ask ``provider`` for each of ``symbol``'s windows, newest first, with
    no database transaction open (#404). Whatever a call raises fails that
    window only (decision 89); only the exception's class is kept, since a
    message could carry request data."""
    answers: list[_Answer] = []
    answered = list(answered)
    for start, end in _split_for(provider, windows):
        try:
            # A securities provider's window next to stored history is asked
            # a week into it (#1344, decision 345): one that continues it
            # from a week earlier, so its first close has its previous trading
            # day in the same answer; one that ends just before it, a week
            # past its end, so that history's first close gets its factor.
            # One call either way; the window's own closes are stored, and the
            # overlap rows' factors are set on the closes already stored. A
            # coin needs none: its close ratio is its total return.
            ask_from, ask_to = start, end
            if provider.name in PROVIDERS:
                if continues((start, end), answered):
                    ask_from = _overlap(start)
                if precedes((start, end), answered):
                    ask_to = end + OVERLAP
            closes: list[tuple[date, Decimal]] = provider.closes(
                symbol, ask_from, ask_to, ticker=ticker
            )
            if (ask_from, ask_to) != (start, end):
                closes = _within(closes, start, end)
            answers.append(_Answer(start, end, closes, None))
            # Windows are asked newest first: this one is answered for the
            # older ones asked after it in this call, which then reach a week
            # into it (``precedes``) so its first close gets its factor.
            answered.append((start, end))
        except inert.InertError:
            raise  # an inert copy's refusal is no failed window (decision 200)
        except Exception as exc:  # isolation is per window (decision 89)
            failure = (
                exc
                if isinstance(exc, PriceFetchError)
                else PriceFetchError(symbol, None, type(exc).__name__)
            )
            answers.append(_Answer(start, end, None, failure))
    return answers


def _store_symbol(
    session: Session,
    provider: str,
    symbol: str,
    answers: list[_Answer],
    *,
    today: date,
    failed: list[dict[str, Any]],
    feed_only: bool = False,
    not_covered: list[str] | None = None,
    handed_off: bool = False,
) -> list[date]:
    """Store what the provider answered for ``symbol``'s windows, in the
    caller's transaction. Returns the dates of the closes inserted.

    ``handed_off``: a fallback provider is asked for the windows this one
    failed (#686, decision 139). Such a window is not recorded as answered
    (some provider must answer it), and a not-found is no failure here: a
    coverage gap is what the fallback is for. Any other failure (a refused
    key, say) is still reported.

    ``feed_only``: only zero-valued feed rows need the symbol (#680). A
    not-found then is no failure: a plan-only fund no provider prices is
    what such a row usually holds, and its close is recorded by hand. The
    window counts as answered (asked once), and the symbol is reported in
    ``not_covered`` instead of ``failed`` and ``price.fetch_failed``.

    Each window is stored and recorded on its own, in its own savepoint: one
    the provider refused, or whose store fails, is reported and asked again
    on the next run, and never costs the symbol its other windows. Every
    distinct failure is reported once in ``failed`` (and as a
    ``price.fetch_failed`` event once a day), and the closes dropped as absurd
    are reported too, summed over the windows, whatever else failed."""
    inserted_dates: list[date] = []
    dropped = 0
    reported: set[tuple[int | None, str]] = set()

    def report(failure: PriceFetchError, *, kind: str = "fetch") -> None:
        if (failure.status, failure.reason) in reported:
            return
        reported.add((failure.status, failure.reason))
        failed.append(_failure(failure))
        _fetch_failed(session, provider, failure, today, kind=kind)

    for answer in answers:
        start, end = answer.start, answer.end
        if answer.failure is not None and handed_off:
            if answer.failure.status != 404:
                report(answer.failure)
            continue
        if answer.failure is not None and feed_only and answer.failure.status == 404:
            try:
                with session.begin_nested():
                    _record_answered(session, symbol, provider, start, end)
            except SQLAlchemyError:
                log.exception("price.store_failed", symbol=symbol)
                report(PriceFetchError(symbol, None, "store failed"))
            if not_covered is not None and symbol not in not_covered:
                not_covered.append(symbol)
            continue
        if answer.failure is not None:
            report(answer.failure)
            beyond_plan = (
                provider == EODHD
                and answer.failure.status == 403
                and end < today - timedelta(days=365)
            )
            if beyond_plan or (answer.failure.status == 404 and core.settled(end, today)):
                # Unknown there for good, or (EODHD refusing history older
                # than its plan's year, #1344) not to be asked every day.
                try:
                    with session.begin_nested():
                        _record_answered(session, symbol, provider, start, end)
                except SQLAlchemyError:
                    log.exception("price.store_failed", symbol=symbol)
                    report(PriceFetchError(symbol, None, "store failed"))
            continue
        closes = answer.closes or []
        try:
            with session.begin_nested():
                inserted = _insert_closes(
                    session, symbol, provider, closes, getattr(answer.closes, "factors", None)
                )
                _update_factors(
                    session, symbol, provider, getattr(answer.closes, "outside_factors", {})
                )
                # A "nothing" is final only for dates old enough to be
                # published; dates up to the newest close returned are final
                # too (the provider has published past them).
                newest = max((day for day, _close in closes), default=None)
                through = core.answered_through(start, end, newest, today)
                if through is not None:
                    _record_answered(session, symbol, provider, start, through)
        except SQLAlchemyError:
            log.exception("price.store_failed", symbol=symbol)
            report(PriceFetchError(symbol, None, "store failed"))
            continue
        inserted_dates.extend(inserted)
        dropped += getattr(answer.closes, "dropped", 0)
    if dropped:
        # The rest of each window is stored; the absurd rows are reported
        # once per symbol per day, beside any other failure of the symbol.
        report(
            PriceFetchError(symbol, 200, f"{dropped} close(s) out of range dropped"),
            kind="dropped",
        )
    return inserted_dates


@dataclass(frozen=True)
class _Store:
    """One provider's answers for one symbol, to store (``_commit_symbol``)."""

    provider: str
    answers: list[_Answer]
    handed_off: bool = False


def _commit_symbol(
    session: Session,
    symbol: str,
    stores: list[_Store],
    *,
    today: date,
    failed: list[dict[str, Any]],
    actor_token_id: uuid.UUID | None,
    feed_only: bool = False,
    not_covered: list[str] | None = None,
) -> list[date]:
    """One symbol's short write transaction (#404): each provider's closes
    (the provider, then a fallback's for what it failed, #686), a
    ``price.closes`` audit row per provider recording them (committed
    together, #405), its failures, and — last, just before the commit, so
    the watermark is held for one statement and never across a provider
    call — net worth marked dirty from its earliest new close where a feed
    row valued from stored closes holds it (decision 92,
    ``overlay.first_revalued``).

    The symbol is locked first, as ``record_price`` and
    ``drop_provider_closes`` lock it, and one marked priced by hand since the
    run read its needs stores nothing (#1017): its provider closes may just
    have been dropped, and nothing would remove them again. Nor does one
    whose type changed since (decision 239): the provider asked no longer
    prices it."""
    projection.lock_symbol(session, symbol)
    setting = session.get(SecuritySetting, symbol)
    if setting is not None and setting.price_by_hand:
        session.rollback()
        return []
    # Retyped since the run read it (decision 239): a crypto symbol stores
    # no securities provider's closes, a security no crypto provider's.
    crypto = setting is not None and setting.kind == CRYPTO
    if any((store.provider in CRYPTO_PROVIDERS) != crypto for store in stores):
        session.rollback()
        return []
    inserted: list[date] = []
    for store in stores:
        mine = _store_symbol(
            session,
            store.provider,
            symbol,
            store.answers,
            today=today,
            failed=failed,
            feed_only=feed_only,
            not_covered=not_covered,
            handed_off=store.handed_off,
        )
        if mine:
            audit.record(
                session,
                actor_token_id=actor_token_id,
                action="price.closes",
                entity_type="price",
                after={
                    "provider": store.provider,
                    "symbols": {
                        symbol: {
                            "inserted": len(mine),
                            "first": min(mine).isoformat(),
                            "last": max(mine).isoformat(),
                        }
                    },
                },
            )
        inserted.extend(mine)
    if inserted:
        dirty_from = overlay.first_revalued(session, {symbol: min(inserted)})
        if dirty_from is not None:
            balances.mark_dirty(session, dirty_from, networth_only=True)
    session.commit()
    return inserted


@dataclass
class FetchResult:
    provider: str
    fallback: str = "none"  # the fallback provider (#686)
    fallback_skipped: str | None = None  # why the fallback was not asked, when selected
    # Why the securities provider was not asked; None when no stock or fund
    # needs a price (only coins do).
    skipped: str | None = None
    crypto_provider: str = "none"  # the crypto provider (#1211)
    # Why the crypto symbols were not asked, when there are any.
    crypto_skipped: str | None = None
    symbols: int = 0
    fetched: int = 0  # closes inserted
    failed: list[dict[str, Any]] = field(default_factory=list)
    accounts_projected: int = 0
    accounts_failed: int = 0
    stale: list[dict[str, str | None]] = field(default_factory=list)
    # Feed positions the feed values at 0 with no stored close (decision 92).
    unpriced: list[dict[str, str]] = field(default_factory=list)
    # Tickers only zero-valued feed rows need that the provider does not
    # know (#680): recorded by hand, never a failure.
    not_covered: list[str] = field(default_factory=list)
    open_periods: list[str] = field(default_factory=list)


def _report_rolled_back(
    maker: Any,
    provider: str,
    symbol: str,
    answers: list[_Answer],
    *,
    today: date,
    failed: list[dict[str, Any]],
) -> None:
    """Report a symbol whose write transaction rolled back as a whole: its
    provider failures and "store failed", in a transaction of their own
    (the rolled-back one took its ``price.fetch_failed`` events with it).
    Never raises: the run goes on to the next symbol."""
    failures = [a.failure for a in answers if a.failure is not None]
    failures.append(PriceFetchError(symbol, None, "store failed"))
    seen: set[tuple[int | None, str]] = set()
    unique = []
    for failure in failures:
        if (failure.status, failure.reason) not in seen:
            seen.add((failure.status, failure.reason))
            unique.append(failure)
    failed.extend(_failure(f) for f in unique)
    try:
        with maker() as session:
            for failure in unique:
                _fetch_failed(session, provider, failure, today)
            session.commit()
    except Exception:
        log.exception("price.report_failed", symbol=symbol)


def run_fetch(
    *,
    today: date | None = None,
    client: httpx.Client | None = None,
    actor_token_id: uuid.UUID | None = None,
) -> FetchResult:
    """The daily price job's body, also run by an admin's fetch-now.

    1. Read what each symbol needs (``all_needs``: manual positions,
       feed-held tickers, benchmarks and class ETFs; the answered ranges)
       and end that transaction. Then, one symbol at a time, ask the provider
       through one shared HTTP client with no transaction open, and store
       the answers in that symbol's own short transaction
       (``_commit_symbol``, #404): no connection sits idle in a transaction
       across the provider calls, and the watermark is never held across
       one. A failing ticker records ``price.fetch_failed`` and never blocks
       the others; a symbol whose store fails as a whole is rolled back and
       reported, and the run goes on.
    2. Re-project every account with positions (a feed account's manual
       periods behind it, decision 340), each in its own transaction. Only
       rows that differ are rewritten, so this also picks up feed-implied
       prices and heals any account a missed trigger left behind.
    3. Emit ``price.stale`` for each symbol that has turned stale.
       ``holding.unpriced`` for a feed position nothing values, and
       ``holding.period_open`` for an account whose manual period no
       fetch has ended (#422).

    The run is audited as one ``price.fetch`` row (``connection.sync``'s
    shape): what was fetched, what failed, what turned stale. The closes
    themselves are audited in the transaction that stores them
    (``price.closes``, one row per symbol, #405): the summary comes after
    the per-account projections, so a run that dies before it still leaves
    every stored close audited.
    """
    from purser.db import get_sessionmaker

    today = today or clock.ledger_today()
    settings = appsettings.effective()
    result = FetchResult(
        provider=settings.price_provider,
        fallback=settings.price_fallback_provider,
        crypto_provider=settings.price_crypto_provider,
    )
    maker = get_sessionmaker()

    shared = client if client is not None else httpx.Client(timeout=TiingoProvider.TIMEOUT)
    try:
        with maker() as session:
            wanted = all_needs(session, today=today)
            needs, feed_only = wanted.ranges, wanted.quiet
            result.symbols = len(needs)
            # A symbol's type routes it (decision 239): a crypto symbol is
            # asked only of the crypto provider, a security never of it.
            # Today's closes first, then history, then performance's (#1344).
            crypto = crypto_symbols(session)
            securities = sorted((s for s in needs if s not in crypto), key=wanted.order)
            coins = sorted((s for s in needs if s in crypto), key=wanted.order)
            provider, reason = configured_provider(client=shared)
            # Said only when a stock or fund needs a price, as crypto_skipped
            # only when a coin does: an instance holding only coins misses
            # nothing for want of a securities provider.
            result.skipped = reason if securities else None
            fallback, fallback_reason = (
                configured_fallback(client=shared) if provider is not None else (None, None)
            )
            result.fallback_skipped = fallback_reason
            crypto_provider, crypto_reason = configured_crypto_provider(client=shared)
            result.crypto_skipped = crypto_reason if coins else None
            aliases = {s: dict(v.aliases or {}) for s, v in symbol_settings(session).items()}
            # Per symbol: its windows, the provider asked, the fallback asked
            # for what it fails, the ranges the fallback answered, and the
            # ranges the provider answered (a window continuing one is asked
            # with a week's overlap, #1344).
            plans: list[_Plan] = []
            if provider is not None:
                answered = _answered(session, provider.name, securities)
                answered_fallback: dict[str, list[core.Range]] = {}
                if fallback is not None:
                    # A window either provider answered is done (decision 139).
                    answered_fallback = _answered(session, fallback.name, securities)
                for symbol in securities:
                    done = answered_fallback.get(symbol, [])
                    windows = core.fetch_windows(needs[symbol], answered.get(symbol, []) + done)
                    if provider.name == TWELVEDATA:
                        windows = _twelvedata_windows(windows)
                    plans.append(
                        (
                            symbol,
                            windows,
                            provider,
                            fallback,
                            done,
                            answered.get(symbol, []),
                        )
                    )
            if crypto_provider is not None:
                answered = _answered(session, crypto_provider.name, coins)
                for symbol in coins:
                    windows = core.fetch_windows(needs[symbol], answered.get(symbol, []))
                    plans.append(
                        (symbol, windows, crypto_provider, None, [], answered.get(symbol, []))
                    )
            session.rollback()  # read only: end the transaction before any provider call

        plans = _newest_first(plans)
        for symbol, symbol_windows, asked, fallback, answered_by_fallback, history in plans:
            names = aliases.get(symbol, {})
            answers = _ask(
                asked, symbol, symbol_windows, ticker=names.get(asked.name), answered=history
            )
            if not answers:
                continue
            if asked.name == TWELVEDATA:
                # What this run just asked counts as answered for the same
                # symbol's older windows, asked later: they reach a week into
                # it, so its first close gets its factor (``precedes``).
                history += [(a.start, a.end) for a in answers if a.failure is None]
            stores = [_Store(asked.name, answers, handed_off=fallback is not None)]
            if fallback is not None:
                failed_windows = [(a.start, a.end) for a in answers if a.failure is not None]
                retry = core.fetch_windows(failed_windows, answered_by_fallback)
                if retry:
                    stores.append(
                        _Store(
                            fallback.name,
                            _ask(
                                fallback,
                                symbol,
                                retry,
                                ticker=names.get(fallback.name),
                                answered=answered_by_fallback,
                            ),
                        )
                    )
            failed_before = len(result.failed)
            try:
                with maker() as session:
                    inserted = _commit_symbol(
                        session,
                        symbol,
                        stores,
                        today=today,
                        failed=result.failed,
                        actor_token_id=actor_token_id,
                        feed_only=symbol in feed_only,
                        not_covered=result.not_covered,
                    )
            except Exception:
                # The whole symbol rolled back: nothing of it is stored,
                # and it is asked again on the next run.
                log.exception("price.store_failed", symbol=symbol)
                del result.failed[failed_before:]
                _report_rolled_back(
                    maker,
                    asked.name,
                    symbol,
                    [a for store in stores for a in store.answers],
                    today=today,
                    failed=result.failed,
                )
                continue
            result.fetched += len(inserted)
    finally:
        if client is None:
            shared.close()

    with maker() as session:
        account_ids = projection.accounts_with_positions(session)
    for account_id in account_ids:
        try:
            with maker() as session:
                account = projection.lock_account(session, account_id)
                projection.project_account(session, account, today=today)
                session.commit()
            result.accounts_projected += 1
        except Exception:
            result.accounts_failed += 1
            log.exception("price.projection_failed", account_id=str(account_id))

    with maker() as session:
        stale = stale_symbols(
            watched_books(session, today=today),
            today=today,
            stale_days=settings.price_stale_days,
        )
        emit_stale(session, stale, stale_days=settings.price_stale_days)
        result.stale = [
            {"symbol": symbol, "price_as_of": as_of.isoformat() if as_of is not None else None}
            for symbol, as_of in stale
        ]
        unpriced = overlay.unpriced_holdings(session, today=today)
        emit_unpriced(session, unpriced)
        result.unpriced = [{"account": u.account, "symbol": u.symbol} for u in unpriced]
        from purser.holdings import service as holdings_service

        open_periods = holdings_service.stale_open_periods(
            session, stale_days=settings.price_stale_days, now=datetime.now(UTC)
        )
        emit_period_open(session, open_periods, stale_days=settings.price_stale_days)
        result.open_periods = [p.account for p in open_periods]
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="price.fetch",
            entity_type="price",
            after={
                "provider": result.provider,
                "fallback": result.fallback,
                "fallback_skipped": result.fallback_skipped,
                "skipped": result.skipped,
                "crypto_provider": result.crypto_provider,
                "crypto_skipped": result.crypto_skipped,
                "symbols": result.symbols,
                "fetched": result.fetched,
                "failed": result.failed,
                "accounts_projected": result.accounts_projected,
                "accounts_failed": result.accounts_failed,
                "stale": result.stale,
                "unpriced": result.unpriced,
                "not_covered": result.not_covered,
                "open_periods": result.open_periods,
            },
        )
        session.commit()
    return result


def fetch_daily() -> None:
    """Scheduled job (06:40 UTC): ``run_fetch``, then the net-worth
    watermark the projections lowered (the 07:30 materialization would
    consume it too; consuming here keeps 06:40-07:30 reads off the live
    path)."""
    from purser import networth

    result = run_fetch()
    log.info(
        "price fetch",
        provider=result.provider,
        symbols=result.symbols,
        fetched=result.fetched,
        failed=len(result.failed),
        accounts_projected=result.accounts_projected,
        stale=len(result.stale),
    )
    networth.consume_watermark()


@dataclass(frozen=True)
class SymbolPrice:
    symbol: str
    close: Decimal | None
    price_as_of: date | None
    source: str | None
    stale: bool
    kind: str = SECURITY  # security | crypto (#1211)


def next_run_at(now: datetime) -> datetime:
    """The daily job's next run after ``now`` (FETCH_HOUR_UTC:FETCH_MINUTE_UTC UTC)."""
    now = now.astimezone(UTC)
    run = now.replace(hour=FETCH_HOUR_UTC, minute=FETCH_MINUTE_UTC, second=0, microsecond=0)
    return run if run > now else run + timedelta(days=1)


# A return index is read from a little before the period, so its first day
# has a close in effect (a weekend or a holiday) to anchor on.
INDEX_LOOKBACK = timedelta(days=10)


def index_sources(symbol_kind: str) -> list[str]:
    """The sources a total-return index chains, in order: the configured
    provider, then the fallback (decision 139); for a coin, the crypto
    provider. Manual closes carry no factor and are never chained."""
    settings = appsettings.effective()
    if symbol_kind == CRYPTO:
        names = [settings.price_crypto_provider]
    else:
        names = [settings.price_provider, settings.price_fallback_provider]
    return [name for name in names if name not in ("", "none")]


def total_return_index(session: Session, symbol: str, start: date, end: date) -> perf.ReturnIndex:
    """The symbol's total-return index over ``[start, end]`` (#1344, decision
    345), chained from the stored factors of its provider sources, the source
    chosen step by step (``core.performance.chain_index``). Days the
    providers have not chained (no provider, no closes yet, a gap) read as
    None: never a price-only stand-in."""
    return total_return_indexes(session, [symbol], start, end)[symbol]


def total_return_indexes(
    session: Session, symbols: Iterable[str], start: date, end: date
) -> dict[str, perf.ReturnIndex]:
    """``total_return_index`` for several symbols in one statement (a
    by-holding table reads every held security's)."""
    wanted = sorted(set(symbols))
    if not wanted:
        return {}
    crypto_set = crypto_symbols(session)
    sources_of = {s: index_sources(CRYPTO if s in crypto_set else SECURITY) for s in wanted}
    every_source = sorted({source for found in sources_of.values() for source in found})
    rows: dict[str, dict[str, dict[date, Decimal | None]]] = {
        s: {source: {} for source in sources_of[s]} for s in wanted
    }
    closes: dict[str, dict[str, dict[date, Decimal]]] = {s: {} for s in wanted}
    if every_source:
        try:
            since = start - INDEX_LOOKBACK
        except OverflowError:
            since = date.min
        for symbol, source, day, value, close in session.execute(
            select(
                SecurityPrice.symbol,
                SecurityPrice.source,
                SecurityPrice.price_date,
                SecurityPrice.total_return_factor,
                SecurityPrice.close,
            )
            .where(
                SecurityPrice.symbol.in_(wanted),
                SecurityPrice.source.in_(every_source),
                SecurityPrice.price_date >= since,
                SecurityPrice.price_date <= end,
            )
            .order_by(SecurityPrice.symbol, SecurityPrice.price_date)
        ):
            if source in rows[symbol]:
                # A coin pays nothing: its close is its total-return level,
                # so its step is the ratio of two stored closes.
                rows[symbol][source][day] = Decimal(close) if symbol in crypto_set else value
                closes[symbol].setdefault(source, {})[day] = Decimal(close)
    out: dict[str, perf.ReturnIndex] = {}
    for symbol in wanted:
        by_source = rows[symbol]
        if symbol in crypto_set:
            for source, levels in by_source.items():
                ratios = chain_factors(sorted((d, c) for d, c in levels.items() if c is not None))
                by_source[source] = {d: ratios.get(d) for d in levels}
        # The first stored date anchors the index; its own factor (a step
        # from before the window) is not needed.
        index = perf.chain_index(by_source, sources_of[symbol])
        for source in reversed(sources_of[symbol]):  # the preferred source wins
            index.closes.update(closes[symbol].get(source, {}))
        out[symbol] = index
    return out


def price_only(symbol: str, aliases: Mapping[str, str] | None = None) -> bool:
    """A benchmark symbol that is a market index, not a fund (#1344): its
    adjusted close is its close, so its return leaves dividends out and is
    labelled "price only". An index is a ticker on EODHD's ``INDX`` exchange
    (``GSPC.INDX``), as the symbol or its EODHD alias; Tiingo serves none."""
    names = [symbol, *(aliases or {}).values()]
    return any(n.upper().endswith(".INDX") for n in names)


def status(session: Session, *, today: date | None = None) -> dict[str, Any]:
    """What Settings, Market data shows: the provider, the newest provider
    fetch, the last and next run of the daily job, each open symbol's close
    in effect today, and the last failure. The next run is null in a process
    that runs no scheduler (#814): nothing here will fire it."""
    today = today or clock.ledger_today()
    settings = appsettings.effective()
    books = watched_books(session, today=today)
    symbols = sorted(books)
    crypto = crypto_symbols(session)
    rows: list[SymbolPrice] = []
    for symbol in symbols:
        book = books.get(symbol)
        point = book.on(today) if book is not None else None
        rows.append(
            SymbolPrice(
                symbol=symbol,
                close=point.close if point is not None else None,
                price_as_of=point.price_date if point is not None else None,
                source=point.source if point is not None else None,
                stale=point is None
                or core.stale(point.price_date, today, settings.price_stale_days),
                kind=CRYPTO if symbol in crypto else SECURITY,
            )
        )
    last_fetched: datetime | None = session.execute(
        select(func.max(SecurityPrice.fetched_at)).where(SecurityPrice.source != core.SOURCE_MANUAL)
    ).scalar_one_or_none()
    last_run: datetime | None = session.execute(
        select(func.max(AuditLog.at)).where(AuditLog.action == "price.fetch")
    ).scalar_one_or_none()
    failure = session.execute(
        select(Event).where(Event.type == FETCH_FAILED_EVENT).order_by(Event.at.desc()).limit(1)
    ).scalar_one_or_none()
    settings_by_symbol = symbol_settings(session)
    class_etfs = settings.price_class_benchmarks
    newest = dict(
        session.execute(
            select(SecurityPrice.symbol, func.max(SecurityPrice.price_date))
            .where(
                SecurityPrice.symbol.in_([*settings.price_benchmarks, *class_etfs.values()]),
                SecurityPrice.source != core.SOURCE_MANUAL,
            )
            .group_by(SecurityPrice.symbol)
        ).all()
    )
    benchmarks = [
        {
            "symbol": symbol,
            "price_as_of": newest.get(symbol),
            "price_only": price_only(
                symbol,
                settings_by_symbol[symbol].aliases if symbol in settings_by_symbol else None,
            ),
        }
        for symbol in settings.price_benchmarks
    ]
    from purser.investments.allocation import CLASSES

    # The blend's class ETFs (decision 374): whether each has closes, and
    # whether a stored target weights its class (so the job fetches it).
    weighted = weighted_classes(session) if class_etfs else set()
    class_benchmarks = [
        {
            "asset_class": cls,
            "symbol": symbol,
            "price_as_of": newest.get(symbol),
            "price_only": price_only(
                symbol,
                settings_by_symbol[symbol].aliases if symbol in settings_by_symbol else None,
            ),
            "in_use": cls in weighted,
        }
        for cls, symbol in ((c, class_etfs[c]) for c in CLASSES if c in class_etfs)
    ]
    return {
        "provider": settings.price_provider,
        "fallback_provider": settings.price_fallback_provider,
        "benchmarks": benchmarks,
        "class_benchmarks": class_benchmarks,
        "crypto_provider": settings.price_crypto_provider,
        "stale_days": settings.price_stale_days,
        "last_fetched_at": last_fetched,
        "last_run_at": last_run,
        "next_run_at": next_run_at(clock.ledger_now()) if scheduler.is_live() else None,
        "symbols": rows,
        "last_failure": (
            {
                "at": failure.at,
                "symbol": failure.payload.get("symbol"),
                "status": failure.payload.get("status"),
                "reason": failure.payload.get("reason"),
            }
            if failure is not None
            else None
        ),
    }
