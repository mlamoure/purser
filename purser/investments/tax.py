"""The Tax tab's reads (issue #1346, decision 369).

The tab covers the **taxable** accounts in the page's scope (decision 321's
tax type, today's for every year) and names the open ones it leaves out.
Purser reports gains and terms from its lots and dispositions; it estimates
no tax owed and detects no wash sale (decision 329): a broker's wash-sale
adjustment is shown as the broker reported it, never applied.

A **sale** is one of:

- a live disposition of an effective ``sell`` event (one row per lot drawn,
  or the shares outside every lot);
- a live closed lot with proceeds, recorded from the broker's closed-lot
  report (decision 366). A closed lot with no proceeds, and a
  ``transfer_out``, are not sales;
- an effective ``sell`` event with no live disposition (a position that
  tracks no lots, or a sell before its first drawable lot): costed at the
  running average cost the position carried (``core.holdings
  .quantity_timeline``), with no acquisition day and no term.

Decision 366 keeps every sale recorded once (an event and a closed lot never
both stand for one sale), so the read lists live rows and matches nothing.
Bounded statements whatever the number of positions.
"""

import csv
import io
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from purser import clock
from purser.core import holdings as core
from purser.core import lots as core_lots
from purser.holdings import cash as trade_cash
from purser.holdings import lotbook, lots, portfolio, projection
from purser.holdings import lots as lots_service
from purser.holdings.service import LotRuleError
from purser.holdings.summary import summarize
from purser.investments import performance, series
from purser.ledger import LedgerError, NotFoundError
from purser.models import (
    Account,
    HoldingsCapture,
    Lot,
    LotDisposition,
    Position,
    PositionEvent,
)

TAXABLE = "taxable"
TERMS = ("short", "long", "unknown")
MAX_PAGE = 200

type Origin = Literal["event", "capture"]
type CostSource = Literal["lot", "broker", "average"]


@dataclass(frozen=True)
class TaxScope:
    """The taxable accounts a request covers (closed ones included: their
    sales count) and the open accounts in its scope it leaves out (with one
    account asked for, that account whatever its state)."""

    covered: list[Account]
    left_out: list[Account]


def scope(
    session: Session, *, account_id: uuid.UUID | None = None, group: str | None = None
) -> TaxScope:
    """The scope as ``/investments/performance`` reads it (an unknown account
    is ``NotFoundError``; an account with a group, or one that is no
    investment account, ``LedgerError``), split by tax type."""
    found = performance.scope_of(session, account_id=account_id, group=group)
    covered: list[Account] = []
    left_out: list[Account] = []
    for account in found.accounts:
        if (account.tax_treatment or TAXABLE) == TAXABLE:
            covered.append(account)
        elif account.closed_at is None or account_id is not None:
            left_out.append(account)
    return TaxScope(covered, left_out)


def check_year(year: int) -> None:
    """A four-digit calendar year no later than the ledger's."""
    if not 1900 <= year <= clock.ledger_today().year:
        raise LedgerError("year is a calendar year from 1900 to this one")


@dataclass(frozen=True)
class SaleRow:
    """One lot sold (or a sale with no lot): the unit of Form 8949.
    ``id`` is the disposition's, or the event's for a sale with no live
    disposition. ``cost_source``: ``lot`` (the basis of the Purser lot it
    drew on, by an event or a closed lot), ``broker`` (a closed lot's own
    cost: one of its own, or drawing on a lot with no basis), ``average``
    (the running average cost), None when unknown."""

    id: uuid.UUID
    disposition_id: uuid.UUID | None
    event_id: uuid.UUID | None
    capture_id: uuid.UUID | None
    origin: Origin
    account: Account
    position_id: uuid.UUID
    symbol: str
    lot_id: uuid.UUID | None
    quantity: Decimal
    acquired_on: date | None
    disposed_on: date
    proceeds: Decimal | None
    cost_basis: Decimal | None
    realized_gain: Decimal | None
    term: str | None
    cost_source: CostSource | None
    wash_sale_adjustment: Decimal | None
    # How the disposition chose its lot (``fifo``, ``specific``...); None
    # for a sale with no disposition.
    method: str | None = None


@dataclass(frozen=True)
class TermTotal:
    """One term's sales: ``rows`` and ``quantity`` count every one;
    ``proceeds``, ``cost_basis`` and ``realized_gain`` sum those with both a
    proceeds and a cost (the rest are ``without_gain``, never valued as 0);
    ``wash_sale_adjustment`` sums the broker's adjustments."""

    rows: int = 0
    quantity: Decimal = Decimal(0)
    proceeds: Decimal = Decimal(0)
    cost_basis: Decimal = Decimal(0)
    realized_gain: Decimal = Decimal(0)
    wash_sale_adjustment: Decimal = Decimal(0)
    without_gain: int = 0


@dataclass(frozen=True)
class FeedAccount:
    """A covered open account whose holdings come from its bank feed, and
    the as-of day of its latest lot import from the broker (a lot capture of
    any completeness, a closed-only one included), None before any."""

    account: Account
    lots_as_of: date | None


@dataclass(frozen=True)
class Sales:
    year: int
    scope: TaxScope
    rows: list[SaleRow]
    totals: dict[str, TermTotal]
    # Sell events plus closed lots with proceeds, as ``realized_gains``
    # counts them; ``len(rows)`` counts lots sold.
    sales: int
    feed_accounts: list[FeedAccount] = field(default_factory=list)


def totals(rows: Iterable[SaleRow]) -> dict[str, TermTotal]:
    """The rows' totals by term (``unknown`` for a sale with no term)."""
    out = {term: TermTotal() for term in TERMS}
    for row in rows:
        key = row.term or "unknown"
        t = out[key]
        known = row.proceeds is not None and row.cost_basis is not None
        out[key] = TermTotal(
            rows=t.rows + 1,
            quantity=t.quantity + row.quantity,
            proceeds=t.proceeds + (row.proceeds if known and row.proceeds is not None else 0),
            cost_basis=t.cost_basis
            + (row.cost_basis if known and row.cost_basis is not None else 0),
            realized_gain=t.realized_gain
            + (
                row.proceeds - row.cost_basis
                if row.proceeds is not None and row.cost_basis is not None
                else 0
            ),
            wash_sale_adjustment=t.wash_sale_adjustment + (row.wash_sale_adjustment or 0),
            without_gain=t.without_gain + (0 if known else 1),
        )
    return out


def sales(session: Session, tax_scope: TaxScope, year: int) -> Sales:
    """Every sale of ``year`` (by its trade date) on the covered accounts,
    by sale date, symbol and id, with their totals by term and the feed
    accounts' last lot import."""
    check_year(year)
    rows, counts = _all_sales(session, tax_scope)
    mine = [r for r in rows if r.disposed_on.year == year]
    return Sales(
        year, tax_scope, mine, totals(mine), counts[year], _feed_accounts(session, tax_scope)
    )


def _all_sales(session: Session, tax_scope: TaxScope) -> tuple[list[SaleRow], Counter[int]]:
    """Every sale on the covered accounts, every year, by sale date, symbol
    and id, and the sales of each year (sell events plus closed lots with
    proceeds)."""
    accounts = {a.id: a for a in tax_scope.covered}
    positions = (
        list(
            session.execute(select(Position).where(Position.account_id.in_(list(accounts))))
            .scalars()
            .all()
        )
        if accounts
        else []
    )
    return _sales_of(session, accounts, positions)


def sale(
    session: Session,
    *,
    disposition_id: uuid.UUID | None = None,
    event_id: uuid.UUID | None = None,
) -> SaleRow:
    """One row of the sales read, by its id (a disposition's, or a sell's
    with no live disposition), read from its position alone, whatever the
    account's tax type. ``NotFoundError`` when it is no sale: a reversed or
    voided one, a transfer out, a closed lot with no proceeds, or a sell
    whose rows are its dispositions."""
    wanted = disposition_id or event_id
    found = (
        session.scalar(select(LotDisposition.position_id).where(LotDisposition.id == wanted))
        if disposition_id is not None
        else session.scalar(select(PositionEvent.position_id).where(PositionEvent.id == wanted))
    )
    position = session.get(Position, found) if found is not None else None
    account = session.get(Account, position.account_id) if position is not None else None
    if position is None or account is None:
        raise NotFoundError("sale not found")
    rows, _count = _sales_of(session, {account.id: account}, [position])
    row = next((r for r in rows if r.id == wanted), None)
    if row is None:
        raise NotFoundError("that is not a sale on the Tax tab")
    return row


def _sales_of(
    session: Session, accounts: dict[uuid.UUID, Account], positions: list[Position]
) -> tuple[list[SaleRow], Counter[int]]:
    """The sales of the positions (bounded statements), as ``_all_sales``."""
    ids = [p.id for p in positions]
    events = projection.position_events(session, ids)
    loaded = lotbook.load(session, ids)
    rows: list[SaleRow] = []
    count: Counter[int] = Counter()
    for position in positions:
        account = accounts[position.account_id]
        facts = [projection.event_fact(r) for r in events.get(position.id, [])]
        found = loaded.get(position.id)
        book = lotbook.book(found, facts)
        live = {d.id for d in book.disposals}
        effective = list(core.effective_events(facts))
        kinds = {e.id: e.kind for e in effective}
        acquired = {lot.id: lot.acquired_on for lot in (found.lots if found else [])}
        with_basis = {lot.id for lot in (found.lots if found else []) if lot.cost_basis is not None}
        drawn: set[uuid.UUID] = set()
        for d in found.disposals if found else []:
            if d.id not in live:
                continue
            if d.event_id is not None:
                drawn.add(d.event_id)
            if d.capture_id is not None:
                if d.proceeds is None:
                    continue  # shares that left with no sale
                count[d.disposed_on.year] += 1
                # A closed lot drawing on a Purser lot with a basis takes that
                # lot's basis; else it carries the broker's cost (decision 366).
                source: CostSource | None = (
                    None if d.cost_basis is None else "lot" if d.lot_id in with_basis else "broker"
                )
                origin: Origin = "capture"
            elif d.event_id is not None and kinds.get(d.event_id) == core.SELL:
                source = "lot" if d.lot_id is not None and d.cost_basis is not None else None
                origin = "event"
            else:
                continue  # a transfer out
            rows.append(
                SaleRow(
                    id=d.id,
                    disposition_id=d.id,
                    event_id=d.event_id,
                    capture_id=d.capture_id,
                    origin=origin,
                    account=account,
                    position_id=position.id,
                    symbol=position.symbol,
                    lot_id=d.lot_id,
                    quantity=Decimal(d.quantity),
                    acquired_on=d.acquired_on
                    or (acquired.get(d.lot_id) if d.lot_id is not None else None),
                    disposed_on=d.disposed_on,
                    proceeds=d.proceeds,
                    cost_basis=d.cost_basis,
                    realized_gain=d.realized_gain,
                    term=d.term,
                    cost_source=source,
                    wash_sale_adjustment=d.wash_sale_adjustment,
                    method=d.method,
                )
            )
        sells = [(i, e) for i, e in enumerate(effective) if e.kind == core.SELL]
        count.update(e.occurred_on.year for _i, e in sells)
        undrawn = [(i, e) for i, e in sells if e.id not in drawn]
        if undrawn:
            rows.extend(_at_average(account, position, facts, undrawn))
    rows.sort(key=lambda r: (r.disposed_on, r.symbol, str(r.id)))
    return rows, count


def _at_average(
    account: Account,
    position: Position,
    facts: Sequence[core.Event],
    undrawn: list[tuple[int, core.Event]],
) -> list[SaleRow]:
    """Sells with no live disposition, at the running average cost: the
    basis the position's timeline drops by at the sell (``basis x sold /
    held before``, decision 88's running cost), None when either side is
    unknown."""
    points = core.quantity_timeline(facts)
    out = []
    for i, e in undrawn:
        before = points[i - 1].basis if i > 0 else Decimal(0)
        after = points[i].basis
        cost = before - after if before is not None and after is not None else None
        proceeds = (
            trade_cash.cash_amount(core.SELL, e.quantity, e.price, e.fees)
            if e.price is not None
            else None
        )
        out.append(
            SaleRow(
                id=e.id,
                disposition_id=None,
                event_id=e.id,
                capture_id=None,
                origin="event",
                account=account,
                position_id=position.id,
                symbol=position.symbol,
                lot_id=None,
                quantity=e.quantity,
                acquired_on=None,
                disposed_on=e.occurred_on,
                proceeds=proceeds,
                cost_basis=cost,
                realized_gain=proceeds - cost
                if proceeds is not None and cost is not None
                else None,
                term=None,
                cost_source="average" if cost is not None else None,
                wash_sale_adjustment=None,
            )
        )
    return out


def _feed_accounts(session: Session, tax_scope: TaxScope) -> list[FeedAccount]:
    """The covered open accounts with a bank feed whose holdings come from
    it, each with its latest lot capture's as-of day (one statement)."""
    feed = [
        a
        for a in tax_scope.covered
        if a.closed_at is None and a.connection_id is not None and a.holdings_source == "feed"
    ]
    if not feed:
        return []
    latest = dict(
        session.execute(
            select(HoldingsCapture.account_id, func.max(HoldingsCapture.as_of))
            .where(
                HoldingsCapture.account_id.in_([a.id for a in feed]),
                HoldingsCapture.kind == "lots",
            )
            .group_by(HoldingsCapture.account_id)
        ).all()
    )
    return [FeedAccount(a, latest.get(a.id)) for a in feed]


# ---------------------------------------------------------------------------
# Form 8949 CSV
# ---------------------------------------------------------------------------

CSV_HEADER = (
    "(a) Description of property",
    "(b) Date acquired",
    "(c) Date sold or disposed of",
    "(d) Proceeds",
    "(e) Cost or other basis",
    "(f) Code",
    "(g) Amount of adjustment",
    "(h) Gain or (loss)",
    "Part",
    "Account",
)
# The money columns, as the route's withholding declaration names them.
CSV_AMOUNTS = (CSV_HEADER[3], CSV_HEADER[4], CSV_HEADER[6], CSV_HEADER[7])
_PART = {"short": "I (short-term)", "long": "II (long-term)", None: "Unknown"}
_PART_ORDER = {"short": 0, "long": 1, None: 2}
_CENT = Decimal("0.01")
_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _cents(value: Decimal) -> Decimal:
    """Rounded to cents, half away from zero (as decision 339 rounds)."""
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _plain(quantity: Decimal) -> str:
    """Shares with no trailing zeros and no exponent: ``10``, ``2.5``."""
    return format(quantity.normalize(), "f")


def _guarded(text: str) -> str:
    """A cell a spreadsheet would read as a formula, quoted as text."""
    return "'" + text if text.startswith(_FORMULA) else text


def form_8949_csv(rows: Iterable[SaleRow]) -> str:
    """The rows as a CSV in Form 8949 column order, (a) to (h), then the
    Part and the account: short-term rows, long-term, then those with no
    term, each by sale date, symbol and id. UTF-8 with a byte-order mark,
    ``\\r\\n`` line ends, ISO dates.

    (d), (e) and (g) are rounded to cents; (h) is (d) - (e) + (g) from those
    cells, the form's definition. (f) ``W`` and (g) are written only for a
    broker's wash-sale adjustment above 0. A figure Purser does not know is
    an empty cell, never a guess: (e) and (h) for a sale at the running
    average cost (a valid basis only for fund and reinvestment-plan shares
    under an election Purser does not know), (b) without an acquisition day.
    """
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)
    ordered = sorted(rows, key=lambda r: (_PART_ORDER[r.term], r.disposed_on, r.symbol, str(r.id)))
    for row in ordered:
        proceeds = _cents(row.proceeds) if row.proceeds is not None else None
        cost = (
            _cents(row.cost_basis)
            if row.cost_basis is not None and row.cost_source != "average"
            else None
        )
        wash = (
            _cents(row.wash_sale_adjustment)
            if row.wash_sale_adjustment is not None and row.wash_sale_adjustment > 0
            else None
        )
        gain = (
            proceeds - cost + (wash or Decimal(0))
            if proceeds is not None and cost is not None
            else None
        )
        writer.writerow(
            [
                f"{_plain(row.quantity)} sh. {row.symbol}",
                row.acquired_on.isoformat() if row.acquired_on else "",
                row.disposed_on.isoformat(),
                "" if proceeds is None else str(proceeds),
                "" if cost is None else str(cost),
                "W" if wash is not None else "",
                "" if wash is None else str(wash),
                "" if gain is None else str(gain),
                _PART[row.term],
                _guarded(row.account.name),
            ]
        )
    return "﻿" + out.getvalue()


# ---------------------------------------------------------------------------
# Not sold yet (A2)
# ---------------------------------------------------------------------------

UNSOLD_VIEWS = ("holding", "lot", "losses")
TURNING_LONG_DAYS = 90


@dataclass(frozen=True)
class UnsoldLot:
    """One counted open lot of a covered account (``lots.OpenLot``) with
    where it is held."""

    account: Account
    position_id: uuid.UUID
    symbol: str
    lot: lots.OpenLot


@dataclass(frozen=True)
class UnsoldHolding:
    """One holding of a covered open account, as its summary line shows it
    (``market_value``), with its counted lots' figures summed: the basis,
    value and gain of the lots whose gain is known, by term (None with no
    counted lot, or no known gain: in a term, none of its lots there).
    ``not_in_lot`` is shares outside every lot;
    ``over_count`` the shares its lots hold beyond the account's count, in
    which case its lots are left out everywhere on the tab (decision 365:
    which of them were sold is not known)."""

    account: Account
    position_id: uuid.UUID | None
    symbol: str
    name: str | None
    quantity: Decimal | None
    market_value: Decimal | None
    lots: list[lots.OpenLot]
    lots_cost_basis: Decimal | None
    lots_value: Decimal | None
    short_term_gain: Decimal | None
    long_term_gain: Decimal | None
    not_in_lot: Decimal
    over_count: Decimal
    # Counted lots whose gain is unknown (no cost or no price): when not 0,
    # the row's figures sum only its other lots.
    lots_without_gain: int = 0


@dataclass(frozen=True)
class UnsoldTotals:
    """Rows of a view, and the basis, value and gain by term of its lots
    whose gain is known (basis and value both known)."""

    rows: int = 0
    cost_basis: Decimal = Decimal(0)
    value: Decimal = Decimal(0)
    short_term_gain: Decimal = Decimal(0)
    long_term_gain: Decimal = Decimal(0)


@dataclass(frozen=True)
class Unsold:
    """What is not sold yet on the ledger day across the covered open
    accounts: each holding, every counted lot (by gain, the largest loss
    first, then lot id), and what is left out of the lots' figures."""

    today: date
    scope: TaxScope
    holdings: list[UnsoldHolding]
    lots: list[UnsoldLot]
    no_cost_lots: int
    no_price_lots: int

    def losses(self) -> list[UnsoldLot]:
        return [row for row in self.lots if row.lot.gain is not None and row.lot.gain < 0]

    def turning_long(self, days: int = TURNING_LONG_DAYS) -> list[UnsoldLot]:
        """The lots turning long-term after today and within ``days``, by the
        day they turn, symbol and lot id. A lot long from today is long."""
        rows = [
            row
            for row in self.lots
            if self.today < row.lot.long_from <= self.today + timedelta(days=days)
        ]
        return sorted(rows, key=lambda r: (r.lot.long_from, r.symbol, str(r.lot.lot_id)))


def unsold_totals(rows: Iterable[lots.OpenLot]) -> UnsoldTotals:
    out = UnsoldTotals()
    for lot in rows:
        known = lot.gain is not None and lot.cost_basis is not None and lot.value is not None
        out = UnsoldTotals(
            rows=out.rows + 1,
            cost_basis=out.cost_basis + (lot.cost_basis if known and lot.cost_basis else 0),
            value=out.value + (lot.value if known and lot.value else 0),
            short_term_gain=out.short_term_gain
            + (lot.gain if lot.gain is not None and lot.term == "short" else 0),
            long_term_gain=out.long_term_gain
            + (lot.gain if lot.gain is not None and lot.term == "long" else 0),
        )
    return out


def _term_gain(counted: list[lots.OpenLot], term: str, total: Decimal) -> Decimal | None:
    """A holding's gain in one term: its known lots' sum; None with no
    counted lot, or when it has lots in the term and none with a known gain
    (never a 0 for gains Purser cannot work out)."""
    if not counted:
        return None
    mine = [lot for lot in counted if lot.term == term]
    if mine and all(lot.gain is None for lot in mine):
        return None
    return total


def _gain_key(row: UnsoldLot) -> tuple[int, Decimal, str]:
    gain = row.lot.gain
    return (1, Decimal(0), str(row.lot.lot_id)) if gain is None else (0, gain, str(row.lot.lot_id))


def unsold(session: Session, tax_scope: TaxScope, today: date | None = None) -> Unsold:
    """What a sale today would realize (#1346, decision 369): every holding
    of the covered open accounts, as the Holdings tab values it
    (``summarize``), and its counted lots valued at the same close
    (``portfolio.line_closes``, ``lots.open_lot_rows``)."""
    today = today or clock.ledger_today()
    accounts = [a for a in tax_scope.covered if a.closed_at is None]
    summaries = [(account, summarize(session, account)) for account in accounts]
    found = lots.open_lot_rows(session, portfolio.line_closes(summaries), today=today)
    holdings: list[UnsoldHolding] = []
    lot_rows: list[UnsoldLot] = []
    no_cost = no_price = 0
    for account, summary in summaries:
        for line in summary.lines:
            if not line.quantity:
                continue  # a carrier row: a trade's cash in transit
            open_lots = found.get(line.position_id) if line.position_id is not None else None
            counted = open_lots.lots if open_lots is not None and open_lots.over_count == 0 else []
            for lot in counted:
                no_cost += lot.cost_basis is None
                no_price += lot.value is None
                lot_rows.append(UnsoldLot(account, line.position_id, line.symbol, lot))  # type: ignore[arg-type]
            totals = unsold_totals(counted)
            any_known = any(lot.gain is not None for lot in counted)
            holdings.append(
                UnsoldHolding(
                    account=account,
                    position_id=line.position_id,
                    symbol=line.symbol,
                    name=line.name,
                    quantity=line.quantity,
                    market_value=line.market_value,
                    lots=counted,
                    lots_cost_basis=totals.cost_basis if any_known else None,
                    lots_value=totals.value if any_known else None,
                    short_term_gain=_term_gain(counted, "short", totals.short_term_gain),
                    long_term_gain=_term_gain(counted, "long", totals.long_term_gain),
                    not_in_lot=open_lots.not_in_lot if open_lots is not None else line.quantity,
                    over_count=open_lots.over_count if open_lots is not None else Decimal(0),
                    lots_without_gain=sum(1 for lot in counted if lot.gain is None),
                )
            )
    holdings.sort(key=lambda h: (-(h.market_value or Decimal(0)), h.symbol, str(h.account.id)))
    lot_rows.sort(key=_gain_key)
    return Unsold(today, tax_scope, holdings, lot_rows, no_cost, no_price)


# ---------------------------------------------------------------------------
# Dividends and interest (A2)
# ---------------------------------------------------------------------------


def income(session: Session, tax_scope: TaxScope, year: int) -> series.Income:
    """The year's dividends and interest on the covered accounts (closed
    ones included), and the rows that brought money in with no category."""
    check_year(year)
    return series.dividends_and_interest(
        session, [a.id for a in tax_scope.covered], date(year - 1, 12, 31), date(year, 12, 31)
    )


# ---------------------------------------------------------------------------
# The tiles (A3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Excluded:
    """What the lots' figures leave out: holdings with shares not in a lot
    (their lots still count), holdings whose lots exceed the account's count
    (their lots left out), how many holdings have no lots, and the counted
    lots with no cost or no price. One entry per holding at most, so bounded
    by the covered accounts' holdings."""

    not_in_lot: list[UnsoldHolding]
    over_count: list[UnsoldHolding]
    without_lots: int
    no_cost_lots: int
    no_price_lots: int


def excluded(found: Unsold) -> Excluded:
    return Excluded(
        not_in_lot=[h for h in found.holdings if h.lots and h.not_in_lot > 0],
        over_count=[h for h in found.holdings if h.over_count > 0],
        without_lots=sum(1 for h in found.holdings if not h.lots and h.over_count == 0),
        no_cost_lots=found.no_cost_lots,
        no_price_lots=found.no_price_lots,
    )


@dataclass(frozen=True)
class TaxSummary:
    """The Tax tab's tiles (#1346, decision 369): sold in ``year`` (its
    sales' totals by term), not sold yet and the losses you could use
    (today's counted lots, all and below cost), dividends and interest in
    ``year``, what the lots leave out, the lots turning long-term within 90
    days, and the years to choose from."""

    year: int
    years: list[int]
    scope: TaxScope
    sold: Sales
    not_sold: UnsoldTotals
    losses: UnsoldTotals
    income: series.Income
    excluded: Excluded
    turning_long: list[UnsoldLot]


def summary(
    session: Session, tax_scope: TaxScope, year: int, today: date | None = None
) -> TaxSummary:
    """Every tile from the reads the tab's tables use, so a tile is its
    table's total: ``sales``' totals, ``unsold``'s lots, ``income``."""
    check_year(year)
    rows, counts = _all_sales(session, tax_scope)
    mine = [r for r in rows if r.disposed_on.year == year]
    sold = Sales(
        year, tax_scope, mine, totals(mine), counts[year], _feed_accounts(session, tax_scope)
    )
    found = unsold(session, tax_scope, today)
    this_year = clock.ledger_today().year
    years = {this_year, this_year - 1, *(r.disposed_on.year for r in rows)}
    years |= _income_years(session, [a.id for a in tax_scope.covered])
    return TaxSummary(
        year=year,
        years=sorted((y for y in years if 1900 <= y <= this_year), reverse=True),
        scope=tax_scope,
        sold=sold,
        not_sold=unsold_totals(row.lot for row in found.lots),
        losses=unsold_totals(row.lot for row in found.losses()),
        income=income(session, tax_scope, year),
        excluded=excluded(found),
        turning_long=found.turning_long(),
    )


_INCOME_YEARS = text(
    """
SELECT DISTINCT CAST(extract(year FROM t.date) AS integer)
FROM transactions t
JOIN postings p ON p.transaction_id = t.id
JOIN accounts a ON a.id = p.account_id
WHERE t.status IN ('pending', 'posted')
  AND a.is_virtual
  AND (a.path <@ CAST(:dividends AS ltree) OR a.path <@ CAST(:interest AS ltree))
  AND t.id IN (SELECT p2.transaction_id FROM postings p2 WHERE p2.account_id = ANY(:ids))
"""
)


def _income_years(session: Session, account_ids: list[uuid.UUID]) -> set[int]:
    """The years with a dividend or interest row on the accounts (one
    statement): year choices, not figures."""
    if not account_ids:
        return set()
    return {
        int(y)
        for (y,) in session.execute(
            _INCOME_YEARS,
            {"ids": account_ids, "dividends": series.DIVIDENDS, "interest": series.INTEREST},
        )
    }


# ---------------------------------------------------------------------------
# What if I sell (#1347, decision 371)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EstimateLot:
    """One lot a sale would draw on: the shares it gives, the basis they
    carry (``core.lots.disposal_basis``), their part of the proceeds, gain
    and term, and the lot's own facts (``lot_quantity_left``: what it has
    left before the sale; ``long_from``: the day it is long-term from)."""

    lot_id: uuid.UUID
    acquired_on: date
    long_from: date
    plan: str | None
    lot_quantity_left: Decimal
    quantity: Decimal
    cost_basis: Decimal | None
    proceeds: Decimal | None
    gain: Decimal | None
    term: str


@dataclass(frozen=True)
class EstimateTerm:
    """A term's lot pieces whose gain is known, summed."""

    quantity: Decimal = Decimal(0)
    proceeds: Decimal = Decimal(0)
    cost_basis: Decimal = Decimal(0)
    gain: Decimal = Decimal(0)


@dataclass(frozen=True)
class EstimateUnallocated:
    """The shares outside every lot a sale would name ('unallocated'):
    their part of the proceeds, and no basis, gain or term."""

    quantity: Decimal
    proceeds: Decimal | None


@dataclass(frozen=True)
class SellEstimate:
    """What a sale the person describes would draw today, recording nothing
    (decision 371). ``count`` is the position's shares today (the feed's
    on an account whose holdings come from it); ``lot_shares`` what its lots
    can be drawn on for today; ``not_in_lot`` its shares outside every lot;
    ``from_tomorrow`` shares in lots that count today but can be drawn on
    only from tomorrow (a lot a capture adopted today). A method draws on
    lots only: ``estimated`` is what the estimate covers, ``beyond_lots``
    what it could not draw, and ``lots_only`` says the holding has shares
    outside every lot, whatever the quantity. ``proceeds`` is the whole
    estimate's at ``price`` (the close the Tax tab values lots at; None with
    no close, ``reason`` ``no_price``); ``cost_basis``, ``gain`` and
    ``terms`` sum the lot pieces whose gain is known (``no_basis_lots``
    counts the rest; the shares outside every lot are ``unallocated``).
    With no close, ``terms`` is None too: an unknown gain is never 0."""

    position: Position
    account: Account
    as_of: date
    method: str
    quantity: Decimal
    estimated: Decimal
    beyond_lots: Decimal
    count: Decimal
    lot_shares: Decimal
    not_in_lot: Decimal
    from_tomorrow: Decimal
    price: Decimal | None
    price_as_of: date | None
    reason: str | None
    proceeds: Decimal | None
    cost_basis: Decimal | None
    gain: Decimal | None
    terms: dict[str, EstimateTerm] | None
    unallocated: EstimateUnallocated | None
    no_basis_lots: int
    lots: list[EstimateLot]

    @property
    def lots_only(self) -> bool:
        return self.not_in_lot > 0

    @property
    def holdings_source(self) -> str:
        return self.account.holdings_source


def _refused(code: str, message: str) -> LotRuleError:
    return LotRuleError(code, message)


def sell_estimate(
    session: Session,
    position: Position,
    *,
    quantity: Decimal,
    method: str | None = None,
    lots: Sequence[tuple[uuid.UUID | None, Decimal]] | None = None,
    today: date | None = None,
) -> SellEstimate:
    """What selling ``quantity`` shares of ``position`` today would draw
    (#1347, decision 371): by ``method`` (fifo, lifo, hifo; none given: the
    account's ``lot_method``, decision 370) from its lots only, or the
    ``lots`` the person names, ``None`` naming shares outside every lot.
    The recording path's own rules give each piece its basis, proceeds,
    gain and term (``core.lots.select`` / ``specific`` and ``allocate``;
    proceeds by ``cash_amount`` with no fees), at the close the Tax tab
    values lots at. Records nothing and takes no lock. Refusals are
    ``LotRuleError`` with the recording path's codes, plus ``no_lots``,
    ``over_count`` (decision 365) and ``more_than_held``."""
    today = today or clock.ledger_today()
    try:
        core.check_quantity(quantity)
    except ValueError as exc:
        raise _refused("quantity", str(exc)) from exc
    if quantity <= 0:
        raise _refused("quantity", "quantity must be greater than zero")
    if method is not None and lots:
        raise _refused("allocation", "give a method or lots, not both (lots is 'specific')")
    account = session.get(Account, position.account_id)
    assert account is not None
    symbol = position.symbol
    facts, book = lots_service.book_of(session, position)
    count, _source = lots_service.count_on(session, position, facts, today)
    covered = book.covered(today)
    if covered <= 0:
        raise _refused(
            "no_lots",
            f"no shares of {symbol} are in lots; import its lots to see what a sale would use",
        )
    if covered > count:
        raise _refused(
            "over_count",
            f"{symbol}'s lots hold {covered:f} shares but the account holds {count:f}; which "
            "lots were sold is not known, so bring the lots up to date first",
        )
    if quantity > count:
        raise _refused(
            "more_than_held",
            f"the account holds {count:f} shares of {symbol}; the sale is {quantity:f}",
        )
    drawable = core_lots.candidates(book, today)
    lot_shares = sum((core_lots.available(book, lot, today) for lot in drawable), Decimal(0))
    from_tomorrow = sum(
        (book.remaining(lot, today) for lot in book.counted(today) if not lot.disposable_on(today)),
        Decimal(0),
    )
    not_in_lot = count - covered
    try:
        if lots:
            unallocated = sum((q for lot_id, q in lots if lot_id is None), Decimal(0))
            if unallocated > not_in_lot:
                raise core_lots.LotError(
                    "coverage",
                    f"{not_in_lot:f} shares of {symbol} are outside every lot; the sale names "
                    f"{unallocated:f} of them",
                )
            pieces = core_lots.specific(book, today, quantity, list(lots))
            chosen = core_lots.SPECIFIC
            estimated = quantity
        else:
            chosen = method or account.lot_method
            if chosen not in core_lots.SELECTION_METHODS:
                raise core_lots.LotError(
                    "method",
                    f"lot_method must be one of: {', '.join(core_lots.SELECTION_METHODS)}",
                )
            estimated = min(quantity, lot_shares)
            pieces = list(core_lots.select(chosen, book, today, estimated))
    except core_lots.LotError as exc:
        raise _refused(exc.code, f"{symbol}: {exc}") from exc

    summary = summarize(session, account)
    close = portfolio.line_closes([(account, summary)]).get(position.id)
    price = close.close if close is not None else None
    proceeds = (
        trade_cash.cash_amount(core.SELL, estimated, price, None) if price is not None else None
    )
    allocations = core_lots.allocate(book, today, pieces, proceeds)

    plans = dict(
        session.execute(
            select(Lot.id, Lot.plan).where(
                Lot.id.in_([a.lot.id for a in allocations if a.lot is not None])
            )
        ).all()
    )
    rows: list[EstimateLot] = []
    sums: dict[str, EstimateTerm] = {"short": EstimateTerm(), "long": EstimateTerm()}
    outside: EstimateUnallocated | None = None
    no_basis = 0
    for a in allocations:
        if a.lot is None:
            outside = EstimateUnallocated(a.quantity, a.proceeds)
            continue
        term = a.term or core_lots.term(a.lot.acquired_on, today)
        rows.append(
            EstimateLot(
                lot_id=a.lot.id,
                acquired_on=a.lot.acquired_on,
                long_from=core_lots.anniversary(a.lot.acquired_on) + timedelta(days=1),
                plan=plans.get(a.lot.id),
                lot_quantity_left=core_lots.available(book, a.lot, today),
                quantity=a.quantity,
                cost_basis=a.cost_basis,
                proceeds=a.proceeds,
                gain=a.realized_gain,
                term=term,
            )
        )
        if a.cost_basis is None:
            no_basis += 1
        if a.realized_gain is None or a.proceeds is None or a.cost_basis is None:
            continue
        t = sums[term]
        sums[term] = EstimateTerm(
            quantity=t.quantity + a.quantity,
            proceeds=t.proceeds + a.proceeds,
            cost_basis=t.cost_basis + a.cost_basis,
            gain=t.gain + a.realized_gain,
        )
    priced = price is not None
    return SellEstimate(
        position=position,
        account=account,
        as_of=today,
        method=chosen,
        quantity=quantity,
        estimated=estimated,
        beyond_lots=quantity - estimated,
        count=count,
        lot_shares=lot_shares,
        not_in_lot=not_in_lot,
        from_tomorrow=from_tomorrow,
        price=price,
        price_as_of=close.price_date if close is not None else None,
        reason=None if priced else "no_price",
        proceeds=proceeds,
        cost_basis=sum((t.cost_basis for t in sums.values()), Decimal(0)) if priced else None,
        gain=sum((t.gain for t in sums.values()), Decimal(0)) if priced else None,
        terms=sums if priced else None,
        unallocated=outside,
        no_basis_lots=no_basis,
        lots=rows,
    )
