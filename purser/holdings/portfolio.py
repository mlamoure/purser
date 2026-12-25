"""Every brokerage account's holdings in one view (#684): the #595 summary of
each open account, with totals per currency. The Investments page's Holdings
tab (#1343) reads it for a scope (an account group, or one account) and a
grouping: by account under the account groups, by holding across accounts,
by tax type, or by asset class (#1345: each security scaled to its part in
each class of its mix). Each line carries its open lots' unrealized gain by term,
and the sections their subtotals, so the page adds nothing up.

A line's price is not labelled with its origin (#689): an account from
SimpleFIN is valued by the bank, any other by Market data. Only a price
entered by hand (a ``manual`` close, decision 89, including one that values a
feed row with no value, decision 92) is flagged, as ``manual_price``. A line
the bank values carries its implied price (market value / shares), computed
here in Decimal so the Purser UI only formats strings (guardrail 1).
"""

import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import clock
from purser.core import holdings as core
from purser.holdings import lots, projection
from purser.holdings.summary import HoldingsSummary, SummaryLine, counted, percent, summarize
from purser.investments import allocation
from purser.ledger.accounts import INVESTMENT_GROUPS, TAX_TREATMENTS
from purser.models import Account, Connection

MANUAL = "manual"  # security_prices.source of a close entered by hand


@dataclass(frozen=True)
class PortfolioLine:
    line: SummaryLine
    # The price is a close entered by hand (#689).
    manual_price: bool
    # The price shown: the line's own, or a feed value's implied price.
    price: Decimal | None
    # Its open lots' unrealized gain by term, on a feed line too once its lots
    # were captured; None without lots, or when they do not hold exactly the
    # line's shares: shares outside lots have no term.
    short_term_gain: Decimal | None = None
    long_term_gain: Decimal | None = None
    # Over the period asked (the Performance columns, #1344): the line's
    # gain and return against the benchmark.
    performance: Any = None


@dataclass(frozen=True)
class PortfolioAccount:
    account_id: uuid.UUID
    name: str
    path: str
    currency: str
    investment_kind: str
    investment_group: str
    tax_treatment: str
    summary: HoldingsSummary
    lines: list[PortfolioLine]
    # The provider of the account's bank connection (decision 140's "From
    # SimpleFIN"); None without one.
    feed_provider: str | None = None
    # Over the period asked, the account whole, cash too (#1344).
    performance: Any = None


@dataclass
class CurrencyTotal:
    currency: str
    market_value: Decimal = Decimal(0)
    cash: Decimal = Decimal(0)
    total: Decimal = Decimal(0)


@dataclass(frozen=True)
class HoldingPart:
    """One account line of a summed security: ``line`` is its index in the
    account's lines, ``weight_pct`` its value as a share of the section's
    total in its currency."""

    account_id: uuid.UUID
    line: int
    weight_pct: Decimal | None
    # By asset class (#1345): the account line scaled to its part in the
    # class; None in the other groupings.
    scaled: PortfolioLine | None = None


@dataclass
class PortfolioHolding:
    """One security across the accounts of a section (#1343): its shares,
    value and gain summed, its price the value per share of the sum, its
    weight a share of the section's total in its currency."""

    symbol: str
    currency: str
    name: str | None
    kind: str
    quantity: Decimal
    market_value: Decimal | None
    cost_basis: Decimal | None
    unrealized_gain: Decimal | None
    gain_pct: Decimal | None
    price: Decimal | None
    weight_pct: Decimal | None
    short_term_gain: Decimal | None
    long_term_gain: Decimal | None
    account_ids: list[uuid.UUID]
    parts: list[HoldingPart]
    manual_price: bool
    stale_price: bool
    no_price: bool
    unpriceable: bool
    value_out_of_range: bool
    performance: Any = None  # over the period asked (#1344)
    # By asset class (#1345): the security's percent in this class, where
    # its mix came from (``allocation.Mix.source``) and, for a stored mix,
    # who set it (``allocation.Mix.origin``).
    part_pct: Decimal | None = None
    mix_from: str | None = None
    mix_origin: str | None = None


@dataclass
class PortfolioSection:
    """A heading of the Holdings tab: an account group, a tax type, or every
    account in scope (``all``). ``total`` and ``unrealized_gain`` are None
    when its accounts mix currencies; ``unrealized_gain`` sums the accounts'
    known gains and is None when none is known."""

    key: str
    account_ids: list[uuid.UUID]
    currency: str
    total: Decimal | None
    unrealized_gain: Decimal | None
    holdings: list[PortfolioHolding] = field(default_factory=list)
    # By asset class, the Cash section only: its accounts' cash.
    cash: Decimal | None = None


@dataclass
class PortfolioBenchmark:
    """The benchmark the Performance columns compare with (#1344): its
    symbol, its newest close stored, and why there is no comparison
    (``no_provider``, ``pending``, ``no_closes``; ``scope_only`` for the
    target mix, which compares a whole scope, never a line), else None;
    the target mix's name (decision 374)."""

    symbol: str
    as_of: date | None
    reason: str | None
    name: str | None = None


@dataclass
class Portfolio:
    as_of: date
    benchmark: PortfolioBenchmark | None = None  # with a period and a benchmark
    accounts: list[PortfolioAccount] = field(default_factory=list)
    totals: list[CurrencyTotal] = field(default_factory=list)
    lines: int = 0
    stale_price: int = 0
    no_price: int = 0
    unpriceable: int = 0
    # The account groups the open brokerage accounts use, in display order,
    # whatever the scope: the scope choices.
    groups: list[str] = field(default_factory=list)
    sections: list[PortfolioSection] = field(default_factory=list)
    group_by: str = "account"


def implied_price(line: SummaryLine) -> Decimal | None:
    """A feed line's value per share, at a price's precision; None without
    a value or shares."""
    if line.market_value is None or not line.quantity or line.quantity <= 0:
        return None
    try:
        price = (line.market_value / line.quantity).quantize(core.PRICE_QUANT)
    except ArithmeticError:
        return None
    return price if abs(price) < core.MAX_PRICE else None


def _priced(
    line: SummaryLine, books: dict[str, core.PriceBook], today: date
) -> tuple[bool, Decimal | None]:
    """Whether the line's price is a close entered by hand, and the price
    shown."""
    if line.market_value is None:
        return False, line.price
    if line.source == "feed":
        if line.price_source is not None:  # decision 92: valued from a stored close
            return line.price_source == MANUAL, line.price
        return False, line.price if line.price is not None else implied_price(line)
    if not line.quantity:  # a carrier row: only a trade's cash in transit
        return False, line.price
    book = books.get(line.symbol)
    point = book.on(today) if book is not None else None
    current = point is not None and point.price_date == line.price_as_of
    source = point.source if point is not None and current else line.price_source
    return source == MANUAL, line.price


def _close(line: SummaryLine, as_of: date | None = None) -> core.PricePoint | None:
    """The close a line's lots are valued at: a hand-tracked line's close,
    or a feed line's value per share on its set's day (#1324), its overlay
    close when the feed values it at 0."""
    if line.source == "feed" and line.price is None:
        price = implied_price(line)
        if price is None or as_of is None:
            return None
        return core.PricePoint(as_of, price, "feed")
    if line.price is None or line.price_as_of is None:
        return None
    return core.PricePoint(line.price_as_of, line.price, line.price_source or "")


def line_closes(
    summaries: Iterable[tuple[Account, HoldingsSummary]],
) -> dict[uuid.UUID, core.PricePoint | None]:
    """The close each line with open lots is valued at, by its position
    (``_close``): what the Holdings tab's term split and the Tax tab's lots
    (#1346) value lots at."""
    return {
        line.position_id: _close(line, summary.as_of)
        for _account, summary in summaries
        for line in summary.lines
        if line.open_lots and line.position_id is not None
    }


def portfolio(
    session: Session,
    *,
    group: str | None = None,
    tax_treatment: str | None = None,
    account_id: uuid.UUID | None = None,
    group_by: str = "account",
    period: str | None = None,
    benchmark: str | None = None,
    as_of: date | None = None,
) -> Portfolio:
    """Every open brokerage account's newest holdings (``summarize``), the
    largest first, with ``manual_price`` and the lots' gain by term per
    line, totals per currency, and counts of stale, unpriced and
    unpriceable lines. ``group`` keeps one account group, ``tax_treatment``
    one tax type (the allocation reads' scope, #1345); ``account_id`` keeps
    one account, closed or not. ``sections`` follow ``group_by``:
    the account groups (``account``), one section of every holding across
    the accounts (``holding``), or the tax types with their holdings
    (``tax_treatment``), or the asset classes with each security scaled to
    its part (``asset_class``, #1345). With ``period``, every line and section holding
    carries its ``performance`` over it against ``benchmark`` (#1344, the
    Holdings tab's Performance columns), every holding read once. ``as_of``
    (a past day) values every account from its set at or before it, and
    lists the accounts open that day: closed after it, and with a value on
    or before it (decision 342's start day; an account with no value yet,
    its creation day)."""
    today = as_of or clock.ledger_today()
    if benchmark is not None:
        from purser.investments.performance import benchmark_symbol

        benchmark = benchmark_symbol(benchmark)  # as /investments/performance reads it
    stmt = select(Account).where(Account.type == "brokerage").order_by(Account.path)
    if account_id is not None:
        every = list(session.execute(stmt.where(Account.id == account_id)).scalars())
    elif as_of is None:
        every = list(session.execute(stmt.where(Account.closed_at.is_(None))).scalars())
    else:
        from purser.investments.series import start_days

        every = [
            a
            for a in session.execute(stmt).scalars()
            if a.closed_at is None or clock.ledger_date(a.closed_at) > as_of
        ]
        starts = start_days(session, [a.id for a in every])
        every = [a for a in every if starts.get(a.id, clock.ledger_date(a.created_at)) <= as_of]
    present = {a.investment_group for a in every}
    accounts = [
        a
        for a in every
        if (group is None or a.investment_group == group)
        and (tax_treatment is None or (a.tax_treatment or "taxable") == tax_treatment)
    ]
    result = Portfolio(
        as_of=today, groups=[g for g in INVESTMENT_GROUPS if g in present], group_by=group_by
    )
    summaries = [(account, summarize(session, account, as_of)) for account in accounts]
    symbols = {
        line.symbol
        for _account, summary in summaries
        for line in summary.lines
        if line.source == "manual"
    }
    books = projection.latest_books(session, symbols, today=today) if symbols else {}
    terms = lots.unrealized_by_term(session, line_closes(summaries), today=today)
    connections = {a.connection_id for a in accounts if a.connection_id is not None}
    providers = (
        dict(
            session.execute(
                select(Connection.id, Connection.provider).where(Connection.id.in_(connections))
            ).all()
        )
        if connections
        else {}
    )
    figures = None
    if period is not None and accounts:
        from purser.investments.performance import HoldingPerformance

        figures = HoldingPerformance(
            session, accounts, period=period, end=today, benchmark=benchmark
        )
        if benchmark is not None and figures.info is not None:
            result.benchmark = PortfolioBenchmark(
                benchmark, figures.info.as_of, figures.info.reason, figures.info.name
            )
    totals: dict[str, CurrencyTotal] = defaultdict(lambda: CurrencyTotal(""))
    for account, summary in summaries:
        lines = []
        for line in summary.lines:
            manual_price, price = _priced(line, books, today)
            term = terms.get(line.position_id) if line.position_id is not None else None
            lines.append(
                PortfolioLine(
                    line=line,
                    manual_price=manual_price,
                    price=price,
                    short_term_gain=term.short if term else None,
                    long_term_gain=term.long if term else None,
                    performance=figures.line(account.id, line.symbol) if figures else None,
                )
            )
            result.lines += 1
            result.stale_price += line.stale_price
            result.no_price += line.no_price
            result.unpriceable += line.unpriceable
        result.accounts.append(
            PortfolioAccount(
                account_id=account.id,
                name=account.name,
                path=str(account.path),
                currency=account.currency,
                investment_kind=account.investment_kind or "brokerage",
                investment_group=account.investment_group or "brokerage",
                tax_treatment=account.tax_treatment or "taxable",
                summary=summary,
                lines=lines,
                feed_provider=providers.get(account.connection_id)
                if account.connection_id is not None
                else None,
                performance=figures.account(account.id) if figures else None,
            )
        )
        total = totals[account.currency]
        total.currency = account.currency
        total.market_value += summary.market_value
        total.cash += summary.cash
        total.total += summary.total
    result.accounts.sort(key=lambda a: (-a.summary.total, a.path))
    result.totals = sorted(totals.values(), key=lambda t: t.currency)
    mix_for = None
    if group_by == "asset_class":
        stored, crypto = allocation.mixes(session), allocation.crypto_keys(session)

        def mix_for(symbol: str) -> allocation.Mix:
            return allocation.mix_of(allocation.mix_key(symbol), stored, crypto)

    result.sections = sections(result.accounts, group_by, mix_for)
    if figures is not None:
        for section in result.sections:
            for holding in section.holdings:
                across = figures.across(holding.symbol, holding.account_ids)
                holding.performance = (
                    _summed_performance(across, holding.parts)
                    if group_by == "asset_class"
                    else across
                )
    return result


def sections(
    accounts: list[PortfolioAccount],
    group_by: str,
    mix_for: Callable[[str], allocation.Mix] | None = None,
) -> list[PortfolioSection]:
    """The Holdings tab's headings for ``group_by`` (see ``portfolio``),
    in display order, each with its accounts (largest first) and subtotal,
    and for ``holding``, ``tax_treatment`` and ``asset_class`` its holdings
    summed across those accounts, largest first. ``asset_class`` takes each
    symbol's mix from ``mix_for``."""
    if group_by == "asset_class":
        assert mix_for is not None
        return class_sections(accounts, mix_for)
    if group_by == "holding":
        keyed = [("all", accounts)] if accounts else []
    else:
        attribute = "investment_group" if group_by == "account" else "tax_treatment"
        order = INVESTMENT_GROUPS if group_by == "account" else TAX_TREATMENTS
        keyed = [
            (key, members)
            for key in order
            if (members := [a for a in accounts if getattr(a, attribute) == key])
        ]
    out = []
    for key, members in keyed:
        currencies = {a.currency for a in members}
        mixed = len(currencies) > 1
        gains = [
            a.summary.unrealized_gain for a in members if a.summary.unrealized_gain is not None
        ]
        out.append(
            PortfolioSection(
                key=key,
                account_ids=[a.account_id for a in members],
                currency=members[0].currency,
                total=None if mixed else sum((a.summary.total for a in members), Decimal(0)),
                unrealized_gain=None if mixed or not gains else sum(gains, Decimal(0)),
                holdings=[] if group_by == "account" else holdings_across(members),
            )
        )
    return out


def _sum(values: list[Decimal | None]) -> Decimal | None:
    """The sum when every value is known, else None."""
    if any(v is None for v in values):
        return None
    return sum((v for v in values if v is not None), Decimal(0))


_Held = list[tuple[PortfolioAccount, int, PortfolioLine]]


def _totals(accounts: list[PortfolioAccount]) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for account in accounts:
        totals[account.currency] += account.summary.total
    return totals


def holdings_across(accounts: list[PortfolioAccount]) -> list[PortfolioHolding]:
    """Each security the accounts hold, one row per symbol and currency:
    shares and value summed; basis and gain over the lines whose gain is
    known (as an account's totals are, decision 121's rule); the gain by
    term only when every line has it; the price the summed value per share
    when every line is valued."""
    grouped: dict[tuple[str, str], _Held] = {}
    for account in accounts:
        for index, pl in enumerate(account.lines):
            grouped.setdefault((pl.line.symbol, account.currency), []).append((account, index, pl))
    return _summed(grouped, _totals(accounts))


def _summed(
    grouped: dict[tuple[str, str], _Held], totals: dict[str, Decimal], *, scaled: bool = False
) -> list[PortfolioHolding]:
    """``holdings_across``' rows of lines grouped by symbol and currency,
    weighed against ``totals``; ``scaled`` lines are parts of an asset
    class, kept on each part."""
    out = []
    for (symbol, currency), held in grouped.items():
        lines = [pl.line for _a, _i, pl in held]
        values = [line.market_value for line in lines]
        # A line with no value still adds its cash in transit (#1389).
        valued = [v for v in (counted(line) for line in lines) if v is not None]
        market = sum(valued, Decimal(0)) if valued else None
        quantity = sum((line.quantity or Decimal(0) for line in lines), Decimal(0))
        known = [line for line in lines if line.unrealized_gain is not None]
        basis = sum((line.cost_basis or Decimal(0) for line in known), Decimal(0))
        gain = sum((line.unrealized_gain or Decimal(0) for line in known), Decimal(0))
        price = None
        if market is not None and None not in values and quantity > 0:
            try:
                price = (market / quantity).quantize(core.PRICE_QUANT)
            except ArithmeticError:
                price = None
        out.append(
            PortfolioHolding(
                symbol=symbol,
                currency=currency,
                name=next((line.name for line in lines if line.name), None),
                kind=lines[0].kind,
                quantity=quantity,
                market_value=market,
                cost_basis=basis if known else None,
                unrealized_gain=gain if known else None,
                gain_pct=percent(gain, basis) if known and basis else None,
                price=price,
                weight_pct=percent(market, totals[currency]) if market is not None else None,
                short_term_gain=_sum([pl.short_term_gain for _a, _i, pl in held]),
                long_term_gain=_sum([pl.long_term_gain for _a, _i, pl in held]),
                # An account holding the symbol on two lines (two feed rows)
                # is one holder.
                account_ids=list(dict.fromkeys(a.account_id for a, _i, _pl in held)),
                parts=[
                    HoldingPart(
                        account_id=a.account_id,
                        line=index,
                        weight_pct=percent(value, totals[currency])
                        if (value := counted(pl.line)) is not None
                        else None,
                        scaled=pl if scaled else None,
                    )
                    for a, index, pl in held
                ],
                manual_price=any(pl.manual_price for _a, _i, pl in held),
                stale_price=any(line.stale_price for line in lines),
                no_price=any(line.no_price for line in lines),
                unpriceable=any(line.unpriceable for line in lines),
                value_out_of_range=any(line.value_out_of_range for line in lines),
            )
        )
    out.sort(key=lambda h: (-(h.market_value or Decimal(0)), h.symbol))
    return out


# ---------------------------------------------------------------------------
# By asset class (#1345, decision 349)
# ---------------------------------------------------------------------------


def _split(
    value: Decimal | None, weights: dict[str, Decimal], quantum: Decimal = allocation.QUANTUM
) -> dict[str, Decimal] | None:
    return None if value is None else allocation.split_parts(value, weights, quantum=quantum)


def _scaled_performance(figures: Any, weights: dict[str, Decimal]) -> dict[str, Any]:
    """A line's Performance figures scaled to each class: its basis, money
    added and payout split like its value; its gain derived after rounding,
    as ``HoldingPerformance`` figures it (end value - basis + paid out); its
    return and comparison kept (a rate is not scaled)."""
    if figures is None:
        return dict.fromkeys(weights)
    basis = allocation.split_parts(figures.basis, weights)
    added = allocation.split_parts(figures.added, weights)
    paid = _split(figures.paid_out, weights)
    end = (
        _split(figures.gain + figures.basis - (figures.paid_out or Decimal(0)), weights)
        if figures.gain is not None
        else None
    )
    return {
        c: replace(
            figures,
            gain=end[c] - basis[c] + (paid[c] if paid else Decimal(0)) if end else None,
            basis=basis[c],
            added=added[c],
            paid_out=paid[c] if paid else None,
        )
        for c in weights
    }


def _scaled_lines(
    pl: PortfolioLine, weights: dict[str, Decimal], account_total: Decimal
) -> dict[str, PortfolioLine]:
    """An account line scaled to its part in each class of its mix, each
    figure split by largest remainder so the parts add up to the line:
    shares, value, basis and short-term gain. Cash in transit (a trade's
    cash not yet landed, inside the line's value by decision 104) is cash:
    it goes whole to the line's Cash part and the mix splits the rest of the
    value; a carrier line (no shares, only cash in transit) is all Cash. The
    gain is derived after rounding (value - cash in transit - basis, when
    the line's gain is known), and the long-term gain as the gain less the
    short-term (when both terms were known). The price is not scaled."""
    line = pl.line
    zero = Decimal(0)
    transit = line.in_transit or zero
    if not line.quantity and transit:
        return {"cash": pl}
    if not transit and len(weights) == 1:
        return {c: pl for c in weights}
    quantity = _split(line.quantity, weights, core.QUANTITY_QUANT)
    value = _split(line.market_value - transit if line.market_value is not None else None, weights)
    basis = _split(line.cost_basis, weights)
    short = _split(pl.short_term_gain, weights)
    long = _split(pl.long_term_gain, weights)
    performance = _scaled_performance(pl.performance, weights)
    classes = [*weights, *(["cash"] if transit and "cash" not in weights else [])]
    out = {}
    for c in classes:
        moved = transit if c == "cash" else zero
        # With no value, the shares' parts have none; the Cash part is the
        # cash in transit, which counts all the same (#1389).
        v = value.get(c, zero) + moved if value is not None else (moved or None)
        b = basis.get(c, zero) if basis is not None else None
        gain = None
        if line.unrealized_gain is not None and v is not None and b is not None:
            gain = v - moved - b
        st = short.get(c, zero) if short is not None else None
        lt = long.get(c, zero) if long is not None else None
        if gain is not None and st is not None and lt is not None:
            lt = gain - st
        out[c] = replace(
            pl,
            line=replace(
                line,
                quantity=quantity.get(c, zero) if quantity is not None else None,
                market_value=v,
                in_transit=moved if line.in_transit is not None else None,
                cost_basis=b,
                unrealized_gain=gain,
                gain_pct=percent(gain, b) if gain is not None and b else None,
                weight_pct=percent(v, account_total) if v is not None else None,
            ),
            short_term_gain=st,
            long_term_gain=lt,
            performance=performance.get(c),
        )
    return out


def class_sections(
    accounts: list[PortfolioAccount], mix_for: Callable[[str], allocation.Mix]
) -> list[PortfolioSection]:
    """The asset classes (``allocation.CLASSES``, then Unclassified) with a
    part in the scope, each with every security that has one, its figures
    scaled to its part per account line (``_scaled_lines``) and summed as
    ``holdings_across`` sums them; weights are shares of the scope total. A
    line with no value sits in its classes with scaled shares and adds
    nothing but its cash in transit. Cash in transit is cash
    (``_scaled_lines``). The Cash
    section also carries the accounts' cash, so the
    sections' totals add up to the scope total, and each class's equals the
    Allocation tab's."""
    totals = _totals(accounts)
    held: dict[str, dict[tuple[str, str], _Held]] = defaultdict(dict)
    meta: dict[tuple[str, str], tuple[Decimal | None, str | None, str | None]] = {}
    for account in accounts:
        for index, pl in enumerate(account.lines):
            mix = mix_for(pl.line.symbol)
            for cls, scaled in _scaled_lines(pl, mix.weights, account.summary.total).items():
                key = (pl.line.symbol, account.currency)
                held[cls].setdefault(key, []).append((account, index, scaled))
                # In the Cash section only by its cash in transit: no
                # percent of the security, and its source is account cash's.
                meta[(cls, pl.line.symbol)] = (
                    (mix.weights[cls], mix.source, mix.origin)
                    if cls in mix.weights
                    else (None, allocation.ACCOUNT_CASH.source, None)
                )
    prices = {(h.symbol, h.currency): h.price for h in holdings_across(accounts)}
    with_cash = [a for a in accounts if a.summary.cash]
    out = []
    for cls in (*allocation.CLASSES, allocation.UNCLASSIFIED):
        grouped = held.get(cls, {})
        cash_accounts = with_cash if cls == "cash" else []
        if not grouped and not cash_accounts:
            continue
        rows = _summed(grouped, totals, scaled=True)
        for row in rows:
            row.part_pct, row.mix_from, row.mix_origin = meta[(cls, row.symbol)]
            row.price = prices[(row.symbol, row.currency)]
        holders = {a.account_id for lines in grouped.values() for a, _i, _pl in lines}
        holders |= {a.account_id for a in cash_accounts}
        members = [a for a in accounts if a.account_id in holders]
        mixed = len({a.currency for a in members}) > 1
        cash = (
            sum((a.summary.cash for a in cash_accounts), Decimal(0))
            if cls == "cash" and not mixed
            else None
        )
        gains = [r.unrealized_gain for r in rows if r.unrealized_gain is not None]
        out.append(
            PortfolioSection(
                key=cls,
                account_ids=[a.account_id for a in members],
                currency=members[0].currency,
                total=None
                if mixed
                else sum((r.market_value or Decimal(0) for r in rows), cash or Decimal(0)),
                unrealized_gain=None if mixed or not gains else sum(gains, Decimal(0)),
                holdings=rows,
                cash=cash,
            )
        )
    return out


def _summed_performance(across: Any, parts: list[HoldingPart]) -> Any:
    """A scaled row's Performance figures: its parts' scaled basis, money
    added, payout and gain summed (one part per account: two lines of one
    symbol in an account carry the account's figures once), with the
    security's own return and comparison (``across``), which scaling does
    not change."""
    if across is None:
        return None
    figures = list(
        {p.account_id: p.scaled.performance for p in parts if p.scaled is not None}.values()
    )
    known = [f for f in figures if f is not None]
    if not known:
        return None

    def total(name: str) -> Decimal | None:
        values = [getattr(f, name) for f in known]
        return None if any(v is None for v in values) else sum(values, Decimal(0))

    return replace(
        across,
        gain=total("gain"),
        basis=total("basis"),
        added=total("added"),
        paid_out=total("paid_out"),
    )
