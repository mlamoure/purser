"""One brokerage account's holdings as a table (#595): the newest set,
each line's gain and share of the account, a cash line and totals.

Every figure is computed here in Decimal so the Purser UI only formats
strings (guardrail 1). The rules are the ones MCP ``list_holdings`` already
applies per line: cash still in transit is no gain (decision 104), a feed row
with no ticker cannot be priced (decision 92), a close past
``price_stale_days`` is stale (decision 89), and a value too large to store
is flagged rather than shown as zero. Cash plus the lines' market value is
the account's reported balance (decision 50), so the table's total and the
account header always agree.
"""

import uuid
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import appsettings, clock
from purser.core import holdings as core
from purser.holdings import awards, held, lots, overlay
from purser.models import Account, Position

_HUNDRED = Decimal(100)
_PCT = Decimal("0.01")


def percent(part: Decimal, whole: Decimal) -> Decimal | None:
    """``part`` as a percent of ``whole`` to two places; None when ``whole``
    is not positive (a share of nothing, or of a negative total, means
    nothing)."""
    if whole <= 0:
        return None
    return (part / whole * _HUNDRED).quantize(_PCT)


@dataclass(frozen=True)
class SummaryLine:
    symbol: str
    name: str | None
    source: str
    position_id: uuid.UUID | None
    quantity: Decimal | None
    price: Decimal | None
    price_as_of: date | None
    price_source: str | None
    market_value: Decimal | None
    cost_basis: Decimal | None
    unrealized_gain: Decimal | None
    gain_pct: Decimal | None
    weight_pct: Decimal | None
    in_transit: Decimal | None
    stale_price: bool
    no_price: bool
    unpriceable: bool
    value_out_of_range: bool
    kind: str = "security"  # the symbol's type: security | crypto (#1211)
    open_lots: int | None = None  # a line whose position tracks lots (#1324: feed ones too)
    cost_source: str | None = None  # lots | feed | average; None when unknown (decision 365)


def counted(line: SummaryLine) -> Decimal | None:
    """What a line adds to its account's total: its market value, or with
    none its cash in transit alone (#1389); None when it adds nothing."""
    if line.market_value is not None:
        return line.market_value
    return line.in_transit or None


@dataclass(frozen=True)
class HoldingsSummary:
    account_id: uuid.UUID
    as_of: date | None
    source: str
    closed: bool
    cash: Decimal
    cash_weight_pct: Decimal | None
    market_value: Decimal
    cost_basis: Decimal | None
    unrealized_gain: Decimal | None
    gain_pct: Decimal | None
    total: Decimal
    lines: list[SummaryLine]
    unvested: list[awards.Unvested]


def _one_line_per_position(
    session: Session,
    rows: list[overlay.Holding],
    positions: dict[str, Position],
    day: date,
) -> list[overlay.Holding]:
    """A feed set's rows of a symbol that has a position, as one line with
    that position (#1324): a feed spelling the ticker two ways is one
    holding, its figures summed (unknown when any row's is) and its cost by
    ``lots.line_cost``. Other rows are as the feed sent them."""
    grouped: dict[str, list[overlay.Holding]] = {}
    out: list[overlay.Holding] = []
    for row in rows:
        symbol = overlay.normalized(row.symbol) if row.source == "feed" else None
        if symbol is not None and symbol in positions:
            grouped.setdefault(symbol, []).append(row)
        else:
            out.append(row)
    for symbol, group in grouped.items():
        position = positions[symbol]
        line = group[0]
        if len(group) > 1:
            from purser.holdings.service import _facts_and_book

            _facts, book = _facts_and_book(session, position)
            quantity = sum((r.quantity or Decimal(0) for r in group), Decimal(0))
            market = _total([r.market_value for r in group])
            feed_cost = _total([r.cost_basis for r in group])  # the feed's, per row
            cost, source = lots.line_cost(book, day, quantity, feed_cost)
            line = replace(
                line,
                symbol=symbol,
                quantity=quantity,
                market_value=market,
                cost_basis=cost,
                cost_source=source,
                price=None,
                price_source=None,
                unpriced=any(r.unpriced for r in group),
            )
        out.append(replace(line, position_id=position.id))
    return out


def _total(values: list[Decimal | None]) -> Decimal | None:
    total = Decimal(0)
    for value in values:
        if value is None:
            return None
        total += value
    return total


def summarize(session: Session, account: Account, as_of: date | None = None) -> HoldingsSummary:
    """The newest holdings set of ``account`` (a brokerage account, feed or
    hand-tracked) with per-line gains and weights and account totals.

    Totals: ``market_value`` sums the lines that have a value, and the cash
    in transit of a line that has none (#1389); ``cash`` leaves out the cash
    in transit the lines carry (#1385), so it counts once; ``cost_basis``
    and ``unrealized_gain`` sum only the lines whose gain is known (basis and
    value both present), so a line without a basis never reads as a 100%
    gain; both are None when no line has a known gain. Weights are shares of
    ``total`` (cash plus market value), so they and the cash weight add to
    100% up to rounding.

    With ``as_of`` (a past day, #1344): the set at or before it, the cash
    the register held that day, and lots, awards and staleness as of it."""
    from purser import balances, networth

    today = as_of or clock.ledger_today()
    stale_days = appsettings.effective().price_stale_days
    rows = networth.latest_holdings(session, account.id, as_of)
    feed_positions: dict[str, Position] = {}
    if held.feeds_count(account):
        # A feed symbol whose lots were captured has a position (#1324): its
        # line carries it, and its rows of one ticker are one line.
        feed_positions = {
            p.symbol: p
            for p in session.execute(
                select(Position).where(
                    Position.account_id == account.id, Position.closed_at.is_(None)
                )
            ).scalars()
        }
        rows = _one_line_per_position(session, rows, feed_positions, today)
    names: dict[uuid.UUID, str | None] = {}
    position_ids = [h.position_id for h in rows if h.position_id is not None]
    if position_ids:
        names = {
            position_id: name
            for position_id, name in session.execute(
                select(Position.id, Position.name).where(Position.id.in_(position_ids))
            )
        }
    lot_counts = lots.open_lot_counts(session, position_ids, today=today)
    unvested = awards.summarize_awards(
        session,
        awards.award_views(session, account, today=today),
        today=today,
        include_zero=True,
    )

    from purser.holdings.service import symbol_kinds

    kinds = symbol_kinds(session, {h.symbol for h in rows})
    if as_of is None:
        # The live postings hold a trade's cash still in transit (dated
        # later); its line carries that cash (decision 104), so the cash line
        # leaves it out and it counts once (#1385).
        live = networth.reported_balances(session, [account.id])[account.id].postings
        cash = live - sum((h.in_transit or Decimal(0) for h in rows), Decimal(0))
    else:
        cash = balances.balance_asof(session, account.id, as_of)
    # A line with no value still adds its cash in transit (#1389).
    market = sum((overlay.counted(h) for h in rows), Decimal(0))
    total = cash + market

    lines: list[SummaryLine] = []
    basis_total = Decimal(0)
    gain_total = Decimal(0)
    any_gain = False
    for h in rows:
        out_of_range = h.market_value is None and h.price is not None and bool(h.quantity)
        # The shares' value: cash in transit sits inside market_value until
        # it lands (decision 104) and is no gain.
        shares_value = (
            h.market_value - (h.in_transit or Decimal(0)) if h.market_value is not None else None
        )
        carrier = h.source == "manual" and not h.quantity  # only cash in transit
        gain = None if carrier else core.unrealized_gain(shares_value, h.cost_basis)
        if gain is not None and h.cost_basis is not None:
            any_gain = True
            gain_total += gain
            basis_total += h.cost_basis
        lines.append(
            SummaryLine(
                symbol=h.symbol,
                name=names.get(h.position_id) if h.position_id is not None else None,
                source=h.source,
                position_id=h.position_id,
                quantity=h.quantity,
                price=h.price,
                price_as_of=h.price_as_of,
                price_source=h.price_source,
                market_value=h.market_value,
                cost_basis=h.cost_basis,
                unrealized_gain=gain,
                gain_pct=percent(gain, h.cost_basis) if gain is not None and h.cost_basis else None,
                weight_pct=percent(overlay.counted(h), total)
                if h.market_value is not None or h.in_transit
                else None,
                in_transit=h.in_transit,
                stale_price=core.stale(h.price_as_of, today, stale_days),
                no_price=h.market_value is None and not out_of_range and not h.unpriceable,
                unpriceable=h.unpriceable,
                value_out_of_range=out_of_range,
                kind=kinds.get(h.symbol, "security"),
                open_lots=lot_counts.get(h.position_id, 0) if h.position_id is not None else None,
                cost_source=h.cost_source,
            )
        )
    lines.sort(key=lambda line: (-(line.market_value or Decimal(0)), line.symbol))
    return HoldingsSummary(
        account_id=account.id,
        as_of=rows[0].as_of if rows else None,
        # Just switched, the newest set can still be the other source's.
        source=rows[0].source if rows else account.holdings_source,
        # Closed as of the day: an account closed after a past as_of was open.
        closed=account.closed_at is not None and clock.ledger_date(account.closed_at) <= today,
        cash=cash,
        cash_weight_pct=percent(cash, total),
        market_value=market,
        cost_basis=basis_total if any_gain else None,
        unrealized_gain=gain_total if any_gain else None,
        gain_pct=percent(gain_total, basis_total) if any_gain else None,
        total=total,
        lines=lines,
        unvested=unvested,
    )
