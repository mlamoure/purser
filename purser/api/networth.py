"""Net worth and holdings API."""

import uuid
from datetime import date as date_type
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from purser import clock
from purser import networth as service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.accounts import InvestmentGroup, InvestmentKind, TaxTreatment
from purser.api.disclosure import NOTHING, disclose
from purser.api.investments import PerfRateOut
from purser.api.positions import HoldingsSummaryLineOut, UnvestedOut
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.holdings.overlay import Holding
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import FINANCE, HOLDINGS, LEDGER, SETTINGS, live

router = APIRouter(prefix="/networth", tags=["networth"])
holdings_router = APIRouter(prefix="/holdings", tags=["holdings"])


class BreakdownItem(BaseModel):
    account_id: uuid.UUID
    path: str
    type: str
    value: PlainDecimal
    method: str


class NetWorthOut(BaseModel):
    as_of: date_type
    assets: PlainDecimal
    liabilities: PlainDecimal
    net_worth: PlainDecimal
    breakdown: list[BreakdownItem]


class SeriesPoint(BaseModel):
    as_of: date_type
    assets: PlainDecimal
    liabilities: PlainDecimal
    net_worth: PlainDecimal


class HoldingOut(BaseModel):
    account_id: uuid.UUID
    as_of: date_type
    symbol: str
    quantity: PlainDecimal | None
    cost_basis: PlainDecimal | None
    market_value: PlainDecimal | None  # null = no price (a manual position adds nothing then)
    # feed = a SimpleFIN snapshot; manual = projected from a position tracked
    # by hand (decision 88), which also carries the close it used and its date.
    source: str = "feed"
    position_id: uuid.UUID | None = None
    price: PlainDecimal | None = None
    price_as_of: date_type | None = None
    # A feed row the feed values at 0 (a plan-only fund), valued from a stored
    # close (decision 92): that close's source, `manual` or the provider.
    price_source: str | None = None
    # A feed row with no value whose symbol is no ticker (the feed sent a
    # description): no recorded close can value it (decision 92).
    unpriceable: bool = False
    # A close, but a value too large to store: check the share count.
    value_out_of_range: bool = False
    # A manual row's trade cash not yet on the account (a sale's proceeds +,
    # a funded buy's cost -), included in market_value until the cash lands
    # (decision 104). Null when there is none.
    in_transit: PlainDecimal | None = None
    cost_source: str | None = Field(
        default=None,
        description="Where `cost_basis` comes from (decision 365): `lots` (the lots hold "
        "every share), `feed` (the bank's figure), `average` (the running cost of holdings "
        "entered in Purser); null when unknown.",
    )

    @classmethod
    def from_model(cls, h: Holding) -> "HoldingOut":
        return cls(
            account_id=h.account_id,
            as_of=h.as_of,
            symbol=h.symbol,
            quantity=h.quantity,
            cost_basis=h.cost_basis,
            market_value=h.market_value,
            source=h.source,
            position_id=h.position_id,
            price=h.price,
            price_as_of=h.price_as_of,
            price_source=h.price_source,
            unpriceable=h.unpriceable,
            in_transit=h.in_transit,
            cost_source=h.cost_source,
            value_out_of_range=(
                h.market_value is None and h.price is not None and bool(h.quantity)
            ),
        )


def _handle(exc: LedgerError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if isinstance(exc, NotFoundError) else 422
    return HTTPException(code, str(exc))


@router.get("", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def net_worth(
    token: ReadToken,
    session: DbSession,
    as_of: Annotated[date_type | None, Query()] = None,
) -> NetWorthOut:
    """Point-in-time net worth with a per-account breakdown — consistent for
    any historical date (postings <= T, latest holdings snapshot <= T)."""
    result = service.net_worth_at(session, as_of or clock.ledger_today())
    return NetWorthOut(
        as_of=result["as_of"],
        assets=result["assets"],
        liabilities=result["liabilities"],
        net_worth=result["net_worth"],
        breakdown=[BreakdownItem(**b) for b in result["breakdown"]],
    )


class PotentialNetWorthOut(BaseModel):
    """Current-price, pre-withholding scenario if all captured awards vest.

    Unknown quantities or unavailable valuations leave complete totals null;
    known_unvested_value remains the explicitly partial priced amount.
    This does not change owned balances, net worth or historical series.
    """

    as_of: date_type
    owned_assets: PlainDecimal
    liabilities: PlainDecimal
    owned_net_worth: PlainDecimal
    unvested_value: PlainDecimal | None
    known_unvested_value: PlainDecimal
    potential_assets: PlainDecimal | None
    potential_net_worth: PlainDecimal | None
    complete: bool
    unvested_awards: int
    unknown_quantity_awards: int
    unsupported_currency_awards: int
    unpriced_symbols: list[str]
    stale_price_symbols: list[str]
    oldest_price_as_of: date_type | None
    next_vest_date: date_type | None


@router.get("/potential", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def potential_net_worth(token: ReadToken, session: DbSession) -> PotentialNetWorthOut:
    """Home's potential assets/net worth including unvested stock at recorded
    prices, before tax withholding, conditional on vesting. Current snapshot
    only: no price forecast and no historical award reconstruction. Closed
    accounts are excluded; hidden accounts count as they do in owned net worth.
    """
    from purser.holdings.potential import overview

    return PotentialNetWorthOut(**overview(session, clock.ledger_today()))


@router.get("/series", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def net_worth_series(
    token: ReadToken,
    session: DbSession,
    start: Annotated[date_type, Query()],
    end: Annotated[date_type, Query()],
) -> list[SeriesPoint]:
    try:
        points = service.series(session, start=start, end=end)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return [SeriesPoint(**p) for p in points]


class NetWorthHistoryPoint(BaseModel):
    date: date_type
    net_worth: PlainDecimal


ChartRange = Literal["1m", "3m", "6m", "ytd", "1y", "5y", "10y", "all"]


class NetWorthHistoryOut(BaseModel):
    """Net worth for a chart (#1208): sampled points, the change worked out
    here, and the named windows the ledger's history covers."""

    range: ChartRange  # the window answered: a range history does not cover answers as all
    start: date_type
    end: date_type
    interval_days: int
    history_start: date_type | None  # the first day the ledger has anything; null = no history
    ranges: list[ChartRange]  # the windows history covers, shortest first; empty = no history
    points: list[NetWorthHistoryPoint]
    current: PlainDecimal
    change: PlainDecimal
    change_pct: PlainDecimal | None


@router.get("/history", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def net_worth_history(
    token: ReadToken,
    session: DbSession,
    range_: Annotated[
        ChartRange | None,
        Query(
            alias="range",
            description=(
                "named window ending on the ledger day; default 1y when history covers it, else all"
            ),
        ),
    ] = None,
) -> NetWorthHistoryOut:
    """Net worth history for a chart: net worth on dates sampled across the
    window, daily for a year, weekly for five, coarser beyond (at most 400
    points), so ``all`` reaches the first day of history at any depth.
    ``ranges`` lists the windows the history covers; a window it does not
    cover answers as ``all``. ``change`` and ``change_pct`` are computed
    server-side. For one point per day use ``/networth/series``."""
    window = service.net_worth_chart_history(session, range_=range_, today=clock.ledger_today())
    history = window.history
    return NetWorthHistoryOut(
        range=window.label,
        start=history.start,
        end=history.end,
        interval_days=history.interval_days,
        history_start=window.first,
        ranges=window.ranges,
        points=[NetWorthHistoryPoint(date=d, net_worth=v) for d, v in history.points],
        current=history.current,
        change=history.change,
        change_pct=history.change_pct,
    )


@router.post("/materialize")
def materialize(
    token: WriteToken,
    session: DbSession,
    start: Annotated[date_type, Query()],
    end: Annotated[date_type, Query()],
) -> dict[str, int]:
    """Backfill/refresh the net_worth_daily materialization for a range."""
    try:
        points = service.series(session, start=start, end=end)
    except LedgerError as exc:
        raise _handle(exc) from exc
    count = service.materialize_range(session, start, end)
    session.commit()
    return {"days_materialized": count, "points": len(points)}


class PortfolioPerformanceOut(BaseModel):
    """A holding's gain and return over the period asked, against the
    benchmark (#1344, the Holdings tab's Performance columns): both count
    what its shares paid out to cash (``paid_out``); with no total-return
    data there is no comparison (``reason``)."""

    gain: PlainDecimal | None
    paid_out: PlainDecimal | None = Field(
        default=None, description="what the shares paid out to cash, inside the gain"
    )
    return_: PerfRateOut = Field(alias="return")
    basis: PlainDecimal = Field(description="the starting value plus the money added")
    added: PlainDecimal = Field(
        description="an account: money added less withdrawals over the period; a line or "
        "holding: put into the holding less taken out, trades included"
    )
    vs_benchmark_points: PlainDecimal | None = None
    reason: str | None = None

    model_config = ConfigDict(populate_by_name=True)

    @classmethod
    def of(cls, figures: Any) -> "PortfolioPerformanceOut | None":
        if figures is None:
            return None
        return cls(
            gain=figures.gain,
            paid_out=figures.paid_out,
            return_=PerfRateOut.of(figures.your_return),
            basis=figures.basis,
            added=figures.added,
            vs_benchmark_points=figures.vs_benchmark_points,
            reason=figures.reason,
        )


class PortfolioLineOut(HoldingsSummaryLineOut):
    # The line's price is a close entered by hand (#689). An account from
    # SimpleFIN is otherwise valued by the bank, any other by Market data.
    manual_price: bool = False
    performance: PortfolioPerformanceOut | None = None  # with ?period (#1344)
    short_term_gain: PlainDecimal | None = Field(
        default=None,
        description="Unrealized gain of the line's open lots held a year or less (#1343). "
        "Null when the line has no open lots, when its lots do not hold exactly the shares "
        "the line does (shares outside lots have no term), or when one of those lots has no "
        "known gain. A line from the bank feed has lots once a lot capture recorded them.",
    )
    long_term_gain: PlainDecimal | None = Field(
        default=None,
        description="Unrealized gain of the line's open lots held more than a year; null as "
        "for short_term_gain.",
    )


class PortfolioAccountOut(BaseModel):
    account_id: uuid.UUID
    name: str
    path: str
    currency: str
    investment_kind: InvestmentKind  # decision 336
    investment_group: InvestmentGroup
    tax_treatment: TaxTreatment
    as_of: date_type | None
    source: str  # feed | manual: where the newest set came from
    feed_provider: str | None = Field(
        default=None,
        description="The provider of the account's bank connection (simplefin, plaid), or null "
        "with none: a feed set says it came from that provider (decision 140).",
    )
    closed: bool = False
    cash: PlainDecimal
    cash_weight_pct: PlainDecimal | None = None
    market_value: PlainDecimal
    cost_basis: PlainDecimal | None  # over the lines whose gain is known
    unrealized_gain: PlainDecimal | None
    gain_pct: PlainDecimal | None
    total: PlainDecimal  # cash + market value: the account's reported balance
    lines: list[PortfolioLineOut]
    unvested: list[UnvestedOut] = Field(default_factory=list)
    # With ?period (#1344): the account whole, its cash too; its row of
    # /investments/performance?breakdown=account.
    performance: PortfolioPerformanceOut | None = None


class PortfolioTotalOut(BaseModel):
    currency: str
    market_value: PlainDecimal
    cash: PlainDecimal
    total: PlainDecimal


class PortfolioPartOut(BaseModel):
    """One account line of a summed security."""

    account_id: uuid.UUID
    line: int  # its index in that account's `lines`
    weight_pct: PlainDecimal | None  # of the section's total in this currency
    scaled: PortfolioLineOut | None = Field(
        default=None,
        description="group_by=asset_class: the account line scaled to its part in the class "
        "(shares, value, basis and gains; the Performance figures but the return); null in "
        "the other groupings",
    )


class PortfolioHoldingOut(BaseModel):
    """One security across the accounts of a section (#1343)."""

    performance: PortfolioPerformanceOut | None = None  # with ?period (#1344)

    symbol: str
    currency: str
    name: str | None
    kind: str  # security | crypto
    quantity: PlainDecimal
    price: PlainDecimal | None  # the summed value per share; null unless every line is valued
    market_value: PlainDecimal | None
    cost_basis: PlainDecimal | None  # over the lines whose gain is known
    unrealized_gain: PlainDecimal | None
    gain_pct: PlainDecimal | None
    weight_pct: PlainDecimal | None  # of the section's total in this currency
    short_term_gain: PlainDecimal | None  # null unless every line has its lots' term split
    long_term_gain: PlainDecimal | None
    account_ids: list[uuid.UUID]  # the accounts holding it, largest account first, once each
    parts: list[PortfolioPartOut]  # each account line it sums
    manual_price: bool
    stale_price: bool
    no_price: bool
    unpriceable: bool
    value_out_of_range: bool
    part_pct: PlainDecimal | None = Field(
        default=None,
        description="group_by=asset_class: the security's percent in this class (100 for a "
        "single class); its figures are scaled to it, its price and return are not",
    )
    mix_from: Literal["set", "crypto", "cash"] | None = Field(
        default=None,
        description="group_by=asset_class: where its mix comes from, a mix set by the person "
        "or their agent, a symbol typed crypto, or `cash` for a row in the cash section only "
        "by its trade cash in transit (part_pct null); null when unclassified",
    )
    mix_origin: Literal["manual", "agent"] | None = Field(
        default=None,
        description="group_by=asset_class: who set its mix, the person (`manual`) or their "
        "agent; null unless mix_from is `set`",
    )


class PortfolioSectionOut(BaseModel):
    """A heading of the Holdings tab: an account group (`group_by=account`),
    a tax type (`tax_treatment`), an asset class (`asset_class`, then
    `unclassified`), or `all` (`holding`)."""

    key: str
    account_ids: list[uuid.UUID]  # largest account first
    currency: str
    total: PlainDecimal | None  # null when its accounts mix currencies
    unrealized_gain: PlainDecimal | None  # the known gains; null when none or mixed
    holdings: list[PortfolioHoldingOut]  # empty for group_by=account
    cash: PlainDecimal | None = Field(
        default=None,
        description="group_by=asset_class, the cash section only: the accounts' cash, inside "
        "its total; null, like the total, when its accounts mix currencies",
    )


class PortfolioBenchmarkOut(BaseModel):
    """The benchmark the Performance columns compare with (#1344), and why a
    column is empty: ``no_provider`` (no price provider set), ``pending``
    (not fetched yet), ``no_closes`` (none at the period's start) or
    ``scope_only`` (``mix:target``: the target mix compares a whole scope on
    the Performance tab, never a line). ``name``: the target mix's, null for
    a symbol."""

    symbol: str
    as_of: date_type | None  # its newest close stored
    reason: str | None
    name: str | None = None


class PortfolioOut(BaseModel):
    """Every open brokerage account's newest holdings (#684), largest
    account first, lines largest first, with the Holdings tab's sections
    (#1343). All figures are computed here."""

    as_of: date_type
    benchmark: PortfolioBenchmarkOut | None = None  # with ?period and a benchmark
    totals: list[PortfolioTotalOut]  # one per currency
    accounts: list[PortfolioAccountOut]
    lines: int
    stale_price: int
    no_price: int
    unpriceable: int
    groups: list[InvestmentGroup]  # the groups open accounts use, whatever the scope
    group_by: Literal[
        "account", "holding", "tax_treatment", "asset_class"
    ]  # what `sections` follow
    sections: list[PortfolioSectionOut]


@holdings_router.get("/portfolio", dependencies=[disclose(NOTHING)])
# SETTINGS: the default benchmark of the Performance columns (?period).
@live(HOLDINGS, LEDGER, SETTINGS)
def holdings_portfolio(
    token: ReadToken,
    session: DbSession,
    group: Annotated[
        InvestmentGroup | None, Query(description="only the accounts of this account group")
    ] = None,
    account: Annotated[
        uuid.UUID | None, Query(description="only this brokerage account, closed or not")
    ] = None,
    group_by: Annotated[
        Literal["account", "holding", "tax_treatment", "asset_class"],
        Query(
            description="the sections: the account groups, every holding across the "
            "accounts, the tax types with their holdings, or the asset classes with each "
            "holding scaled to its part"
        ),
    ] = "account",
    period: Annotated[
        Literal["1m", "3m", "6m", "ytd", "1y", "3y", "5y", "all"] | None,
        Query(description="add each line's and holding's performance over this period"),
    ] = None,
    benchmark: Annotated[
        str | None,
        Query(
            description="compare with this benchmark (default: the first configured; "
            "empty or `none` for no benchmark)"
        ),
    ] = None,
    as_of: Annotated[
        date_type | None,
        Query(description="value every account from its set at or before this past day"),
    ] = None,
) -> PortfolioOut:
    """Every open brokerage account's newest holdings set, from SimpleFIN or
    entered in Purser, each account's totals, totals per currency, and counts
    of stale, unpriced and unpriceable lines (#684). A line whose price is a
    close entered by hand says so (`manual_price`, #689). A line the bank
    values carries its implied price (market value / shares), and a line
    with open lots their unrealized gain by term (#1343). `group` or
    `account` narrows the scope; `sections` group it as `group_by` asks,
    with subtotals, and for `holding`, `tax_treatment` and `asset_class`
    each security summed across the section's accounts. By `asset_class`
    (#1345) a security sits in each class of its mix with its figures
    scaled to its part, Unclassified without one, and the cash section
    carries the accounts' cash: the sections add up to the scope's total."""
    from dataclasses import asdict

    from purser.holdings.portfolio import portfolio

    if as_of is not None and as_of > clock.ledger_today():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "as_of is in the future")
    consistent_read(session)
    from purser.api.investments import no_benchmark

    if no_benchmark(benchmark):
        benchmark = None  # asked for none: no default either
    elif period is not None and benchmark is None:
        from purser import appsettings

        configured = appsettings.effective().price_benchmarks
        benchmark = configured[0] if configured else None
    try:
        result = portfolio(
            session,
            group=group,
            account_id=account,
            group_by=group_by,
            period=period,
            benchmark=benchmark,
            as_of=as_of,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    except ValueError as exc:  # a benchmark that is no symbol
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    def line_out(pl: Any) -> PortfolioLineOut:
        body = asdict(pl.line)
        body["price"] = pl.price
        return PortfolioLineOut(
            **body,
            manual_price=pl.manual_price,
            short_term_gain=pl.short_term_gain,
            long_term_gain=pl.long_term_gain,
            performance=PortfolioPerformanceOut.of(pl.performance),
        )

    accounts = []
    for item in result.accounts:
        s = item.summary
        lines = [line_out(pl) for pl in item.lines]
        accounts.append(
            PortfolioAccountOut(
                account_id=item.account_id,
                name=item.name,
                path=item.path,
                currency=item.currency,
                investment_kind=item.investment_kind,
                investment_group=item.investment_group,
                tax_treatment=item.tax_treatment,
                as_of=s.as_of,
                source=s.source,
                feed_provider=item.feed_provider,
                closed=s.closed,
                cash=s.cash,
                cash_weight_pct=s.cash_weight_pct,
                market_value=s.market_value,
                cost_basis=s.cost_basis,
                unrealized_gain=s.unrealized_gain,
                gain_pct=s.gain_pct,
                total=s.total,
                lines=lines,
                unvested=[UnvestedOut.from_summary(u) for u in s.unvested],
                performance=PortfolioPerformanceOut.of(item.performance),
            )
        )
    return PortfolioOut(
        as_of=result.as_of,
        benchmark=PortfolioBenchmarkOut(**asdict(result.benchmark)) if result.benchmark else None,
        totals=[PortfolioTotalOut(**asdict(t)) for t in result.totals],
        accounts=accounts,
        lines=result.lines,
        stale_price=result.stale_price,
        no_price=result.no_price,
        unpriceable=result.unpriceable,
        groups=result.groups,
        group_by=group_by,
        sections=[
            PortfolioSectionOut(
                key=section.key,
                account_ids=section.account_ids,
                currency=section.currency,
                total=section.total,
                unrealized_gain=section.unrealized_gain,
                holdings=[
                    PortfolioHoldingOut(
                        **{
                            k: getattr(h, k)
                            for k in h.__dataclass_fields__
                            if k not in ("performance", "parts")
                        },
                        parts=[
                            PortfolioPartOut(
                                account_id=p.account_id,
                                line=p.line,
                                weight_pct=p.weight_pct,
                                scaled=line_out(p.scaled) if p.scaled is not None else None,
                            )
                            for p in h.parts
                        ],
                        performance=PortfolioPerformanceOut.of(h.performance),
                    )
                    for h in section.holdings
                ],
                cash=section.cash,
            )
            for section in result.sections
        ],
    )


@holdings_router.get("", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, LEDGER)
def list_holdings(
    token: ReadToken,
    session: DbSession,
    account: Annotated[str | None, Query(description="account id or path")] = None,
    as_of: Annotated[date_type | None, Query()] = None,
) -> list[HoldingOut]:
    """Latest snapshot set per brokerage account (cost basis + market value),
    whichever source the account's holdings come from: feed snapshots, or the
    projection of positions entered in Purser (`source` says which)."""
    from sqlalchemy import select

    from purser import ledger as ledger_service
    from purser.models import Account

    if account is not None:
        try:
            accounts = [ledger_service.resolve_account(session, account)]
        except LedgerError as exc:
            raise _handle(exc) from exc
    else:
        accounts = list(
            session.execute(select(Account).where(Account.type == "brokerage")).scalars()
        )
    out: list[HoldingOut] = []
    for acct in accounts:
        out.extend(
            HoldingOut.from_model(h) for h in service.latest_holdings(session, acct.id, as_of)
        )
    return out
