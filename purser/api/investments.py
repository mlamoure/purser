"""Investment performance and allocation over REST (issues #1344 and #1345).

``GET /investments/performance``: every figure of a scope (all investment
accounts, one account, a holding, a lot) over a period, computed on the
server by ``purser.investments.performance``, the same service the MCP tool
``investment_performance`` reads. Money is a decimal string; a rate is a
percentage to two places; a figure Purser cannot work out is null with a
``reason``, never a guess.

``PUT /investments/allocation/mix`` (decision 348): a security's asset mix,
set by the person (an agent sets it through ``set_symbol_settings``).
``GET /investments/allocation`` (decision 349): a scope's mix on a day,
the service MCP ``asset_mix`` reads, with the drift from the scope's
target. ``PUT /investments/allocation/target`` (decision 373): the
person's target for a scope.

``GET /investments/tax/sales`` and ``/investments/tax/sales.csv`` (#1346,
decision 369): a year's sales across the taxable accounts in scope, by
``purser.investments.tax``; the CSV in Form 8949 column order.
``GET /investments/tax/unsold``: the lots not sold yet.
"""

import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, cast

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from purser import clock, privacy
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.core import performance as perf
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.investments import allocation, tax
from purser.investments import performance as service
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import HOLDINGS, LEDGER, SETTINGS, live, not_live
from purser.models import Account

router = APIRouter(prefix="/investments", tags=["investments"])

Period = Literal["1m", "3m", "6m", "ytd", "1y", "3y", "5y", "all"]


class PerfRateOut(BaseModel):
    """A rate as a percentage to two places (``7.34`` is 7.34%), or null
    with why. ``basis``: the whole period, or a yearly rate (a period over
    a year)."""

    value: PlainDecimal | None
    basis: Literal["whole_period", "yearly"]
    reason: str | None = None
    on: date_type | None = None  # the day a time-weighted chain broke

    @classmethod
    def of(cls, rate: perf.Rate) -> "PerfRateOut":
        return cls(value=rate.percent(), basis=rate.basis, reason=rate.reason, on=rate.on)


class PerfInvestmentReturnOut(BaseModel):
    """The time-weighted return (decision 322): the whole period's, and its
    yearly rate when the period is over a year."""

    value: PlainDecimal | None
    yearly: PlainDecimal | None = None
    reason: str | None = None
    on: date_type | None = None


class PerfUncategorizedOut(BaseModel):
    """Rows on these accounts with no category, counted as return (decision
    343): the sum of those that brought money in and of those that took it
    out, and how many rows."""

    rows: int
    money_in: PlainDecimal
    money_out: PlainDecimal


class PerfFiguresOut(BaseModel):
    start_value: PlainDecimal
    end_value: PlainDecimal
    joined: PlainDecimal  # accounts that joined (+) or left (-) tracking
    money_added: PlainDecimal  # net of withdrawals
    gain: PlainDecimal  # end - start - joined - money added
    income: PlainDecimal  # dividends and other income
    fees: PlainDecimal
    market_gain: PlainDecimal  # gain less income and fees
    your_return: PerfRateOut  # money-weighted
    investment_return: PerfInvestmentReturnOut  # time-weighted
    uncategorized: PerfUncategorizedOut


class PerfStepOut(BaseModel):
    """One row of "Where the change came from": cents, summing exactly."""

    kind: Literal["start", "joined", "added", "market", "income", "fees", "end"]
    amount: PlainDecimal


class PerfLegOut(BaseModel):
    """One class of the blended benchmark: its target percent and its class
    ETF (null: the class has none, ``no_class_benchmark``)."""

    asset_class: str = Field(alias="class")
    weight: PlainDecimal  # percent
    symbol: str | None

    model_config = ConfigDict(populate_by_name=True)

    @classmethod
    def of(cls, leg: service.Leg) -> "PerfLegOut":
        return cls(asset_class=leg.asset_class, weight=leg.weight, symbol=leg.symbol)


class PerfBenchmarkOut(BaseModel):
    """The benchmark given the same dated deposits and withdrawals (decision
    324). ``price_only``: an index with no dividends (for the blend: any
    leg). ``as_of``: its newest stored close (for the blend: its slowest
    leg's). ``reason`` when it has no figures: no_provider, pending (asked,
    not fetched yet), no_closes (none that early), no_total_return (a gap in
    its data); for ``mix:target`` also no_target (the scope has no target),
    no_class_benchmark (a weighted class has no class ETF: its leg's symbol
    is null) and scope_only (a holding or a lot: the target measures a whole
    scope). ``name``, ``legs`` and ``note`` are the blend's (decision 374),
    null for a symbol."""

    symbol: str
    name: str | None = None
    legs: list[PerfLegOut] | None = None
    note: str | None = None
    price_only: bool
    as_of: date_type | None
    end_value: PlainDecimal | None = None
    gain: PlainDecimal | None = None
    return_: PerfRateOut | None = Field(default=None, alias="return")
    difference_points: PlainDecimal | None = None
    difference_value: PlainDecimal | None = None
    reason: str | None = None

    model_config = ConfigDict(populate_by_name=True)


class PerfRowOut(BaseModel):
    """One row of the breakdown by account, holding, tax type or asset
    class; ``other`` is the cash and everything the holdings do not carry,
    so the rows add up to the scope (by asset class, that is in the ``cash``
    row). Each row's figures are its own, rounded on their own."""

    kind: Literal["account", "holding", "tax_treatment", "asset_class", "other"]
    key: str
    name: str
    since: date_type | None = None  # joined tracking inside the period
    start_value: PlainDecimal
    money_added: PlainDecimal  # net of withdrawals
    joined: PlainDecimal = Decimal(0)  # joining (+) or leaving (-) tracking
    gain: PlainDecimal
    end_value: PlainDecimal
    return_: PerfRateOut | None = Field(default=None, alias="return")
    vs_benchmark_points: PlainDecimal | None = None
    reason: str | None = None
    # A holding row: what its shares paid out to cash (dividends), inside
    # its gain; null without total-return data.
    paid_out: PlainDecimal | None = None
    # A holding row held in one account only: that account (its holding page).
    account_id: uuid.UUID | None = None

    model_config = ConfigDict(populate_by_name=True)


class PerfChangeOut(BaseModel):
    date: date_type
    amount: PlainDecimal


class PerfHoldingOut(BaseModel):
    """A holding's own figures (decision 344): the gain on the shares held,
    with what they paid out to cash as the return counts it; what was put
    in or taken out on the days the count changed; what the shares paid out
    to cash (dividends; null without total-return data, and the gain is
    then the price's alone); the security's own total return; and the
    holding's return with what it paid out (the figure compared with the
    benchmark)."""

    gain_on_it: PlainDecimal
    money_added: PlainDecimal
    paid_out: PlainDecimal | None
    security_return: PerfRateOut
    return_: PerfRateOut = Field(alias="return")
    price_only: bool
    reason: str | None = None
    changes: list[PerfChangeOut] = Field(
        default=[],
        description=(
            "The days in the period its share count changed (or its account joined or left "
            "tracking), with what was put in (+) or taken out (-): the chart's buy and sell marks"
        ),
    )
    benchmark_return: PerfRateOut | None = Field(
        default=None,
        description=(
            "The first benchmark's own total return over the holding's span (no deposits): "
            "the security against the market"
        ),
    )
    security_vs_benchmark_points: PlainDecimal | None = Field(
        default=None, description="The security's return less `benchmark_return`, in points"
    )

    model_config = ConfigDict(populate_by_name=True)


class PerfLotOut(BaseModel):
    """A lot since it was acquired: the unrealized gain in dollars (price
    and tax basis) and the total return on its cost, against the
    benchmark's total return over the same days."""

    acquired_on: date_type
    remaining: PlainDecimal
    remaining_basis: PlainDecimal | None
    unrealized_gain: PlainDecimal | None
    total_return: PerfRateOut
    benchmark_return: PerfRateOut | None


class PerfPointOut(BaseModel):
    date: date_type
    value: PlainDecimal
    put_in: PlainDecimal  # "Starting value plus money added" (decision 325)
    gain: PlainDecimal  # value less put_in: the gain that day
    growth: PlainDecimal | None  # time-weighted, a fraction; null once the chain broke
    benchmarks: list[tuple[PlainDecimal | None, PlainDecimal | None]]  # (value, growth)
    price: PlainDecimal | None = Field(
        default=None,
        description="A holding: the security's close in effect that day, raw; null elsewhere",
    )
    security_growth: PlainDecimal | None = Field(
        default=None,
        description=(
            "A holding: the security's own total return since the opening, a fraction "
            "(its Growth % line); null elsewhere or without total-return data"
        ),
    )


class PerfScopeOut(BaseModel):
    kind: Literal["all", "group", "tax_treatment", "account", "holding", "lot"]
    group: str | None = None
    tax_treatment: str | None = None
    account_id: uuid.UUID | None = None
    symbol: str | None = None
    lot_id: uuid.UUID | None = None
    account_ids: list[uuid.UUID]


class PerfPeriodOut(BaseModel):
    start: date_type
    end: date_type
    opening_date: date_type  # the day the start value is taken at
    clamped_from: date_type | None = None  # asked from here; history starts later
    yearly: bool


class InvestmentPerformanceOut(BaseModel):
    scope: PerfScopeOut
    period: PerfPeriodOut
    figures: PerfFiguresOut | None = None  # null for a lot
    steps: list[PerfStepOut]
    benchmarks: list[PerfBenchmarkOut]
    rows: list[PerfRowOut] = []
    holding: PerfHoldingOut | None = None
    lot: PerfLotOut | None = None
    series: list[PerfPointOut] = []


def no_benchmark(symbol: str | None) -> bool:
    """Whether a benchmark parameter asks for none: empty or ``none``."""
    return symbol is not None and symbol.strip().lower() in ("", "none")


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"))


def to_out(result: service.Result) -> InvestmentPerformanceOut:
    """The service's result as the API answers it (the MCP tool shares it)."""
    figures = None
    if result.figures is not None:
        fig = result.figures
        chain = fig.investment_return
        figures = PerfFiguresOut(
            start_value=fig.start_value,
            end_value=fig.end_value,
            joined=fig.joined,
            money_added=fig.added,
            gain=fig.gain,
            income=fig.income,
            fees=fig.fees,
            market_gain=fig.market_gain,
            your_return=PerfRateOut.of(fig.your_return),
            investment_return=PerfInvestmentReturnOut(
                value=chain.total.percent(),
                yearly=chain.yearly.percent() if chain.yearly is not None else None,
                reason=chain.total.reason,
                on=chain.total.on,
            ),
            uncategorized=PerfUncategorizedOut(
                rows=result.uncategorized_rows,
                money_in=_money(result.uncategorized_in),
                money_out=_money(result.uncategorized_out),
            ),
        )
    benchmarks = []
    for b in result.benchmarks:
        f = b.figures
        benchmarks.append(
            PerfBenchmarkOut(
                symbol=b.symbol,
                name=b.name,
                legs=[PerfLegOut.of(leg) for leg in b.legs] if b.name is not None else None,
                note=b.note,
                price_only=b.price_only,
                as_of=b.as_of,
                end_value=f.end_value if f is not None else None,
                gain=f.gain if f is not None else None,
                return_=PerfRateOut.of(f.your_return)
                if f is not None
                else (PerfRateOut.of(b.rate) if b.rate is not None else None),
                difference_points=f.difference_points if f is not None else None,
                difference_value=f.difference_value if f is not None else None,
                reason=b.reason,
            )
        )
    scope = result.scope
    return InvestmentPerformanceOut(
        scope=PerfScopeOut(
            kind=scope.kind,
            account_id=scope.account_id,
            group=scope.group,
            tax_treatment=scope.tax_treatment,
            symbol=scope.symbol,
            lot_id=scope.lot_id,
            account_ids=[a.id for a in scope.accounts],
        ),
        period=PerfPeriodOut(
            start=result.start,
            end=result.end,
            opening_date=result.opening,
            clamped_from=result.clamped_from,
            yearly=perf.is_yearly(result.opening, result.end),
        ),
        figures=figures,
        steps=[PerfStepOut(kind=s.kind, amount=s.amount) for s in result.steps],
        benchmarks=benchmarks,
        rows=[
            PerfRowOut(
                kind=r.kind,
                key=r.key,
                name=r.name,
                since=r.since,
                start_value=r.start_value,
                money_added=r.money_added,
                joined=r.joined,
                gain=r.gain,
                end_value=r.end_value,
                return_=PerfRateOut.of(r.your_return) if r.your_return is not None else None,
                vs_benchmark_points=r.vs_benchmark_points,
                reason=r.reason,
                paid_out=r.paid_out,
                account_id=r.account_id,
            )
            for r in result.rows
        ],
        holding=PerfHoldingOut(
            gain_on_it=result.holding.gain_on_it,
            money_added=result.holding.money_added,
            paid_out=result.holding.paid_out,
            security_return=PerfRateOut.of(result.holding.security_return),
            return_=PerfRateOut.of(result.holding.row_return),
            price_only=result.holding.price_only,
            reason=result.holding.reason,
            changes=[PerfChangeOut(date=d, amount=a) for d, a in result.holding.changes],
            benchmark_return=PerfRateOut.of(result.holding.benchmark_return)
            if result.holding.benchmark_return is not None
            else None,
            security_vs_benchmark_points=result.holding.security_vs_benchmark_points,
        )
        if result.holding is not None
        else None,
        lot=PerfLotOut(
            acquired_on=result.lot.acquired_on,
            remaining=result.lot.remaining,
            remaining_basis=result.lot.remaining_basis,
            unrealized_gain=result.lot.unrealized_gain,
            total_return=PerfRateOut.of(result.lot.total_return),
            benchmark_return=PerfRateOut.of(result.lot.benchmark_return)
            if result.lot.benchmark_return is not None
            else None,
        )
        if result.lot is not None
        else None,
        series=[
            PerfPointOut(
                date=p.on,
                value=p.value,
                put_in=p.put_in,
                gain=p.gain,
                growth=p.growth.quantize(Decimal("0.000001")) if p.growth is not None else None,
                benchmarks=[
                    (
                        v.quantize(Decimal("0.0001")) if v is not None else None,
                        g.quantize(Decimal("0.000001")) if g is not None else None,
                    )
                    for v, g in p.benchmarks
                ],
                price=p.price,
                security_growth=p.security_growth.quantize(Decimal("0.000001"))
                if p.security_growth is not None
                else None,
            )
            for p in result.points
        ],
    )


# A lot's figures are one holding's own amounts: withheld with amounts, as
# the lots read withholds them; everything else here is an aggregate.
_PERFORMANCE_EMITS = Emits(
    amount=(
        "lot.remaining_basis",
        "lot.unrealized_gain",
        "lot.total_return",
        "lot.benchmark_return",
    )
)


@router.get("/performance", dependencies=[disclose(_PERFORMANCE_EMITS)])
# Prices, the ledger, and the benchmark list in Settings.
@live(HOLDINGS, LEDGER, SETTINGS)
def investment_performance(
    token: ReadToken,
    session: DbSession,
    account: Annotated[uuid.UUID | None, Query(description="One investment account")] = None,
    group: Annotated[
        Literal["brokerage", "retirement", "other"] | None,
        Query(description="An account group's accounts"),
    ] = None,
    tax_treatment: Annotated[
        Literal["taxable", "tax_deferred", "tax_free"] | None,
        Query(description="The accounts of one tax type"),
    ] = None,
    symbol: Annotated[str | None, Query(description="A holding: this security")] = None,
    lot: Annotated[uuid.UUID | None, Query(description="One lot, since it was acquired")] = None,
    period: Annotated[Period, Query()] = "1y",
    start: Annotated[date_type | None, Query(description="A custom period's first day")] = None,
    end: Annotated[date_type | None, Query(description="The period's last day (as of)")] = None,
    benchmark: Annotated[
        list[str] | None,
        Query(
            description="Up to two benchmark symbols, or `mix:target` for the scope's target "
            "mix (one ETF per class, today's target applied to the whole period); default: "
            "the first configured; empty or `none` for no benchmark"
        ),
    ] = None,
    breakdown: Annotated[
        Literal["account", "holding", "tax_treatment", "asset_class"] | None, Query()
    ] = None,
    chart: Annotated[bool, Query(description="Add the sampled chart series")] = False,
) -> InvestmentPerformanceOut:
    """Investment performance for a scope and a period (#1344): your gain,
    your return (money-weighted: whole period up to a year, a yearly rate
    after), the time-weighted investment return, the benchmarks given the
    same deposits, where the change came from (summing to the cent), a
    breakdown by account, holding, tax type or asset class (each holding
    split by its mix, with the account cash and the rest in Cash), and
    optionally the chart series."""
    consistent_read(session)
    if benchmark is not None and all(no_benchmark(b) for b in benchmark):
        benchmark = []  # asked for none
    try:
        result = service.compute(
            session,
            account_id=account,
            group=group,
            tax_treatment=tax_treatment,
            symbol=symbol,
            lot_id=lot,
            period=None if start is not None else period,
            start=start,
            end=end,
            benchmarks=benchmark,
            breakdown=breakdown,
            chart=chart,
        )
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except service.NotHeld as exc:
        raise HTTPException(422, {"code": "not_held", "message": str(exc)}) from exc
    except (LedgerError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return to_out(result)


class AssetMixIn(BaseModel):
    """A security's asset mix (#1345, decision 348). ``symbol``: a ticker,
    or the description a feed sent for a fund with none. ``mix``: each
    class's percent (a class left out is 0), at most four places, adding up
    to exactly 100; null clears it, and the holding is Unclassified again."""

    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=200)
    mix: dict[allocation.AssetClass, PlainDecimal] | None


class AssetMixOut(BaseModel):
    symbol: str  # as the mix is keyed: a ticker upper-cased, a description stripped
    mix: dict[allocation.AssetClass, PlainDecimal] | None  # non-zero classes; null: none
    origin: Literal["manual", "agent"] | None  # who set it; null: none


@router.put("/allocation/mix")
def put_asset_mix(body: AssetMixIn, token: WriteToken, session: DbSession) -> AssetMixOut:
    """Set what a security holds (#1345, decision 348): its share of US
    stocks, international stocks, bonds, cash, real estate, commodities,
    crypto and other, adding up to exactly 100. It applies wherever the
    security is held, and no download replaces it. Null clears it."""
    try:
        row = allocation.set_mix(session, symbol=body.symbol, mix=body.mix, token=token)
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    session.commit()
    if row is None:
        return AssetMixOut(symbol=allocation.mix_key(body.symbol), mix=None, origin=None)
    return AssetMixOut(
        symbol=row.symbol,
        mix=cast(
            dict[allocation.AssetClass, Decimal],
            {c: Decimal(v) for c, v in (allocation.view(row) or {}).items()},
        ),
        origin="agent" if row.origin == "agent" else "manual",
    )


MixClassKey = Literal[
    "us_stocks",
    "international_stocks",
    "bonds",
    "cash",
    "real_estate",
    "commodities",
    "crypto",
    "other",
    "unclassified",
]


class MixPartOut(BaseModel):
    """A security's value counted in a class, summed over the accounts
    holding it; account cash is one part with no symbol."""

    symbol: str | None  # as held; null: the scope's account cash
    name: str | None
    value: PlainDecimal
    share: PlainDecimal | None  # percent of the total, one place
    weight: PlainDecimal  # percent of the security counted in this class
    source: Literal["set", "crypto", "cash"] | None  # null: unclassified
    origin: Literal["manual", "agent"] | None  # who set a stored mix
    account_id: uuid.UUID | None  # its one holder, else null


class MixClassOut(BaseModel):
    """A class of the mix. With a target for the scope, a class the target
    names that nothing is in is listed at value 0 with no parts, and every
    class but unclassified has its drift; without one, the three are null."""

    class_: MixClassKey = Field(alias="class")
    value: PlainDecimal
    share: PlainDecimal | None  # percent of the total, one place
    bar_share: PlainDecimal | None  # of the positive classes' sum; null when not positive
    holdings: int  # the parts behind it
    parts: list[MixPartOut]  # largest first
    target_share: PlainDecimal | None  # the target's percent, one place
    drift_points: PlainDecimal | None  # share less target_share
    drift_value: PlainDecimal | None  # value less the target's share of the total

    model_config = ConfigDict(populate_by_name=True)


class UnclassifiedSymbolOut(BaseModel):
    symbol: str
    name: str | None
    value: PlainDecimal


class UnclassifiedOut(BaseModel):
    value: PlainDecimal
    share: PlainDecimal | None
    symbols: list[UnclassifiedSymbolOut]  # largest first


class LocationCellOut(BaseModel):
    key: str  # a tax type or an account group
    value: PlainDecimal
    share_of_class: PlainDecimal | None


class LocationRowOut(BaseModel):
    class_: MixClassKey = Field(alias="class")
    cells: list[LocationCellOut]

    model_config = ConfigDict(populate_by_name=True)


class LocationTotalOut(BaseModel):
    key: str
    value: PlainDecimal


class LocationOut(BaseModel):
    tax_treatment: list[LocationRowOut]  # taxable, tax_deferred, tax_free
    group: list[LocationRowOut]  # brokerage, retirement, other
    totals: dict[Literal["tax_treatment", "group"], list[LocationTotalOut]]


class TargetOut(BaseModel):
    """A scope's target asset mix (#1347, decision 373). Both keys null: all
    investment accounts. ``mix``: each non-zero class's percent, adding up to
    100; null when the scope has none."""

    account_id: uuid.UUID | None
    group: Literal["brokerage", "retirement", "other"] | None
    mix: dict[allocation.AssetClass, PlainDecimal] | None
    origin: Literal["manual", "agent"] | None  # who set it
    updated_at: datetime | None


def target_out(target: allocation.Target) -> TargetOut:
    return TargetOut(
        account_id=target.account_id,
        group=cast(Literal["brokerage", "retirement", "other"] | None, target.group),
        mix=cast(
            dict[allocation.AssetClass, Decimal],
            {c: w.quantize(allocation.QUANTUM) for c, w in target.weights.items() if w},
        ),
        origin="agent" if target.origin == "agent" else "manual",
        updated_at=target.updated_at,
    )


class AllocationOut(BaseModel):
    """A scope's asset mix on a day (#1345, decision 349), with the scope's
    own target and each class's drift from it (#1347, decision 373)."""

    as_of: date_type
    total: PlainDecimal  # the Holdings tab's total: cash plus market value
    classes: list[MixClassOut]  # class order, unclassified last
    unclassified: UnclassifiedOut
    location: LocationOut  # the classes with a value
    target: TargetOut | None  # null: none for the scope (a tax type or a past day never has one)


def allocation_out(answer: allocation.AssetMix) -> AllocationOut:
    def rows(items: list[allocation.LocationRow]) -> list[LocationRowOut]:
        return [
            LocationRowOut(
                class_=cast(MixClassKey, r.asset_class),
                cells=[LocationCellOut(**vars(c)) for c in r.cells],
            )
            for r in items
        ]

    return AllocationOut(
        as_of=answer.as_of,
        total=answer.total,
        classes=[
            MixClassOut(
                class_=cast(MixClassKey, c.asset_class),
                value=c.value,
                share=c.share,
                bar_share=c.bar_share,
                holdings=c.holdings,
                target_share=c.target_share,
                drift_points=c.drift_points,
                drift_value=c.drift_value,
                parts=[
                    MixPartOut(
                        symbol=p.symbol,
                        name=p.name,
                        value=p.value,
                        share=p.share,
                        weight=p.weight,
                        source=p.source,
                        origin=cast(Literal["manual", "agent"] | None, p.origin),
                        account_id=p.account_id,
                    )
                    for p in c.parts
                ],
            )
            for c in answer.classes
        ],
        unclassified=UnclassifiedOut(
            value=answer.unclassified.value,
            share=answer.unclassified.share,
            symbols=[UnclassifiedSymbolOut(**vars(s)) for s in answer.unclassified.symbols],
        ),
        location=LocationOut(
            tax_treatment=rows(answer.location.tax_treatment),
            group=rows(answer.location.group),
            totals={
                cast(Literal["tax_treatment", "group"], by): [
                    LocationTotalOut(**vars(t)) for t in totals
                ]
                for by, totals in answer.location.totals.items()
            },
        ),
        target=target_out(answer.target) if answer.target is not None else None,
    )


class TargetMixIn(BaseModel):
    """A scope's target asset mix (#1347, decision 373): no key for all
    investment accounts, ``group`` for an account group, or ``account_id``
    for one open investment account, never both. ``mix``: each class's
    percent (a class left out is 0), at most four places, adding up to
    exactly 100; null clears it."""

    model_config = ConfigDict(extra="forbid")

    account_id: uuid.UUID | None = None
    group: Literal["brokerage", "retirement", "other"] | None = None
    mix: dict[allocation.AssetClass, PlainDecimal] | None


@router.put("/allocation/target")
def put_target_mix(body: TargetMixIn, token: WriteToken, session: DbSession) -> TargetOut:
    """Set the person's target asset mix for all investment accounts, an
    account group or one account (#1347, decision 373). Each scope has its
    own; none inherits another's. The mix read for that scope then shows how
    far each class is from it, in points and dollars. Purser never says what
    to buy or sell. Null clears it."""
    try:
        row = allocation.set_target(
            session, account_id=body.account_id, group=body.group, mix=body.mix, token=token
        )
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    session.commit()
    if row is None:
        return TargetOut(
            account_id=body.account_id, group=body.group, mix=None, origin=None, updated_at=None
        )
    return target_out(allocation.Target.of(row))


@router.get("/allocation", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, LEDGER)
def get_allocation(
    token: ReadToken,
    session: DbSession,
    account: Annotated[
        uuid.UUID | None, Query(description="One brokerage account, closed or not")
    ] = None,
    group: Annotated[
        Literal["brokerage", "retirement", "other"] | None,
        Query(description="An account group's accounts"),
    ] = None,
    tax_treatment: Annotated[
        Literal["taxable", "tax_deferred", "tax_free"] | None,
        Query(description="The accounts of one tax type"),
    ] = None,
    as_of: Annotated[
        date_type | None,
        Query(
            description="The mix on this past day, from the holdings then; "
            "they are counted with today's mixes"
        ),
    ] = None,
) -> AllocationOut:
    """The asset mix of a scope (#1345, decision 349): the Holdings tab's
    accounts and total for the same scope and day, each holding counted by
    what it holds (its mix), account cash as cash, and what Purser does not
    know the mix of as unclassified. Each class lists the holdings behind
    it; the location grid puts each class by tax type and by account
    group."""
    if as_of is not None and as_of > clock.ledger_today():
        raise HTTPException(422, "as_of is in the future")
    consistent_read(session)
    try:
        answer = allocation.mix(
            session, account_id=account, group=group, tax_treatment=tax_treatment, as_of=as_of
        )
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    return allocation_out(answer)


class MixPointClassOut(BaseModel):
    value: PlainDecimal
    share: PlainDecimal | None  # percent of the day's total, one place
    bar_share: PlainDecimal | None  # of the positive classes' sum; null when not positive


class MixPointOut(BaseModel):
    date: date_type
    total: PlainDecimal  # the Performance chart's value that day
    classes: dict[MixClassKey, MixPointClassOut]  # class order, each with a value


class MixPeriodOut(BaseModel):
    start: date_type
    end: date_type
    opening_date: date_type  # the first point's day


class AllocationHistoryOut(BaseModel):
    """A scope's asset mix over a period (#1345, decision 349), with
    today's mixes applied to past holdings."""

    mixes: str = Field(description="How past days are classified: today's mixes")
    period: MixPeriodOut
    clamped_from: date_type | None  # asked from here; history starts later
    points: list[MixPointOut]  # at most 401: the Performance chart's days
    end_shares: dict[MixClassKey, PlainDecimal | None]  # the last day's shares (the legend)


def allocation_history_out(found: allocation.MixHistory) -> AllocationHistoryOut:
    return AllocationHistoryOut(
        mixes=allocation.TODAYS_MIXES,
        period=MixPeriodOut(start=found.start, end=found.end, opening_date=found.opening),
        clamped_from=found.clamped_from,
        points=[
            MixPointOut(
                date=p.on,
                total=p.total,
                classes={
                    cast(MixClassKey, c.asset_class): MixPointClassOut(
                        value=c.value, share=c.share, bar_share=c.bar_share
                    )
                    for c in p.classes
                },
            )
            for p in found.points
        ],
        end_shares={cast(MixClassKey, c): s for c, s in found.end_shares.items()},
    )


@router.get("/allocation/history", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, LEDGER)
def get_allocation_history(
    token: ReadToken,
    session: DbSession,
    account: Annotated[
        uuid.UUID | None, Query(description="One brokerage account, closed or not")
    ] = None,
    group: Annotated[
        Literal["brokerage", "retirement", "other"] | None,
        Query(description="An account group's accounts"),
    ] = None,
    tax_treatment: Annotated[
        Literal["taxable", "tax_deferred", "tax_free"] | None,
        Query(description="The accounts of one tax type"),
    ] = None,
    period: Annotated[Period, Query()] = "1y",
    start: Annotated[date_type | None, Query(description="A custom period's first day")] = None,
    end: Annotated[date_type | None, Query(description="The period's last day (as of)")] = None,
) -> AllocationHistoryOut:
    """The asset mix of a scope over a period (#1345, decision 349), on the
    Performance chart's days (at most 401 points): each day, the holdings
    held that day in the accounts in scope that day, each counted by its
    mix, and account cash as cash, so a day's classes add up to the
    Performance chart's value. Today's mixes are applied to past holdings:
    one mix is stored per security."""
    consistent_read(session)
    try:
        found = allocation.history(
            session,
            account_id=account,
            group=group,
            tax_treatment=tax_treatment,
            period=None if start is not None else period,
            start=start,
            end=end,
        )
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    return allocation_history_out(found)


# ---------------------------------------------------------------------------
# Tax (#1346, decision 369)
# ---------------------------------------------------------------------------

TaxScopeGroup = Annotated[
    Literal["brokerage", "retirement", "other"] | None,
    Query(description="An account group's taxable accounts"),
]
TaxScopeAccount = Annotated[
    uuid.UUID | None, Query(description="One brokerage account, closed or not")
]
TaxYear = Annotated[
    int | None,
    Query(description="The calendar year of the sales (by trade date); none: this year"),
]


class TaxAccountOut(BaseModel):
    account_id: uuid.UUID
    name: str
    tax_treatment: Literal["taxable", "tax_deferred", "tax_free"]

    @classmethod
    def of(cls, account: Account) -> "TaxAccountOut":
        return cls(
            account_id=account.id,
            name=account.name,
            tax_treatment=cast(
                Literal["taxable", "tax_deferred", "tax_free"],
                account.tax_treatment or tax.TAXABLE,
            ),
        )


class TaxSaleOut(BaseModel):
    """One lot sold (or a sale with no lot), the unit of Form 8949. ``id``
    is the disposition's, or the sell event's when it has no live
    disposition. ``origin``: ``event`` (recorded in Purser) or ``capture``
    (the broker's closed lot). ``cost_source``: ``lot``, ``broker``,
    ``average`` (the running average cost of a position without lots), or
    null when the cost is unknown. ``wash_sale_adjustment`` is the broker's,
    shown and never applied."""

    id: uuid.UUID
    disposition_id: uuid.UUID | None
    event_id: uuid.UUID | None
    capture_id: uuid.UUID | None
    origin: Literal["event", "capture"]
    account_id: uuid.UUID
    account_name: str
    position_id: uuid.UUID
    symbol: str
    lot_id: uuid.UUID | None
    quantity: PlainDecimal
    acquired_on: date_type | None
    disposed_on: date_type
    proceeds: PlainDecimal | None
    cost_basis: PlainDecimal | None
    realized_gain: PlainDecimal | None
    term: Literal["short", "long"] | None
    cost_source: Literal["lot", "broker", "average"] | None
    wash_sale_adjustment: PlainDecimal | None

    @classmethod
    def of(cls, row: tax.SaleRow) -> "TaxSaleOut":
        return cls(
            id=row.id,
            disposition_id=row.disposition_id,
            event_id=row.event_id,
            capture_id=row.capture_id,
            origin=row.origin,
            account_id=row.account.id,
            account_name=row.account.name,
            position_id=row.position_id,
            symbol=row.symbol,
            lot_id=row.lot_id,
            quantity=row.quantity,
            acquired_on=row.acquired_on,
            disposed_on=row.disposed_on,
            proceeds=row.proceeds,
            cost_basis=row.cost_basis,
            realized_gain=row.realized_gain,
            term=cast(Literal["short", "long"] | None, row.term),
            cost_source=row.cost_source,
            wash_sale_adjustment=row.wash_sale_adjustment,
        )


class TaxTermTotalOut(BaseModel):
    """One term's sales: ``rows`` and ``quantity`` count every one;
    ``proceeds``, ``cost_basis`` and ``realized_gain`` sum those with both
    figures, the rest counted in ``without_gain``. Aggregates: they stay
    under ``withhold=amount``."""

    rows: int
    quantity: PlainDecimal
    proceeds: PlainDecimal
    cost_basis: PlainDecimal
    realized_gain: PlainDecimal
    wash_sale_adjustment: PlainDecimal
    without_gain: int


class TaxFeedAccountOut(BaseModel):
    """A covered account whose holdings come from its bank feed: its sales
    exist only as the broker's closed lots, so this says when its lots were
    last imported (the latest lot capture's as-of day), null before any."""

    account_id: uuid.UUID
    name: str
    lots_as_of: date_type | None


class TaxSalesOut(BaseModel):
    year: int
    accounts: list[TaxAccountOut]  # covered: the taxable accounts in scope
    left_out: list[TaxAccountOut]  # the open accounts in scope that are not taxable
    sales: int  # sell events plus closed lots with proceeds
    totals: dict[Literal["short", "long", "unknown"], TaxTermTotalOut]
    rows: list[TaxSaleOut]
    total: int  # rows over every page
    next_cursor: str | None
    feed_accounts: list[TaxFeedAccountOut]


_SALE_AMOUNTS = ("proceeds", "cost_basis", "realized_gain", "wash_sale_adjustment")


def _tax_sales(
    session: DbSession, account: uuid.UUID | None, group: str | None, year: int | None
) -> tax.Sales:
    try:
        found = tax.scope(session, account_id=account, group=group)
        return tax.sales(session, found, year if year is not None else clock.ledger_today().year)
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get(
    "/tax/sales",
    dependencies=[disclose(Emits(amount=tuple(f"rows[].{f}" for f in _SALE_AMOUNTS)))],
)
@live(HOLDINGS, LEDGER)
def get_tax_sales(
    token: ReadToken,
    session: DbSession,
    account: TaxScopeAccount = None,
    group: TaxScopeGroup = None,
    year: TaxYear = None,
    cursor: Annotated[
        str | None, Query(description="next_cursor from the previous page; omit for the first")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=tax.MAX_PAGE)] = tax.MAX_PAGE,
) -> TaxSalesOut:
    """Sold in a year (#1346, decision 369): one row per lot sold across
    the taxable accounts in scope (a scope with none answers no rows and
    names the accounts it leaves out), by sale date, symbol and id, with
    totals by term over every page. A sale is a live disposition of a sell,
    a closed lot from the broker with proceeds, or a sell with no live
    disposition at the running average cost with no term. Purser estimates
    no tax and detects no wash sale; the broker's 1099-B is the filing
    record."""
    offset = _offset(cursor)
    consistent_read(session)
    found = _tax_sales(session, account, group, year)
    page = found.rows[offset : offset + limit]
    nxt = offset + limit
    return TaxSalesOut(
        year=found.year,
        accounts=[TaxAccountOut.of(a) for a in found.scope.covered],
        left_out=[TaxAccountOut.of(a) for a in found.scope.left_out],
        sales=found.sales,
        totals={
            cast(Literal["short", "long", "unknown"], term): TaxTermTotalOut(**vars(t))
            for term, t in found.totals.items()
        },
        rows=[TaxSaleOut.of(r) for r in page],
        total=len(found.rows),
        next_cursor=str(nxt) if nxt < len(found.rows) else None,
        feed_accounts=[
            TaxFeedAccountOut(account_id=f.account.id, name=f.account.name, lots_as_of=f.lots_as_of)
            for f in found.feed_accounts
        ],
    )


class TaxHoldingOut(BaseModel):
    """One holding of a taxable account (#1346): its value as the Holdings
    tab shows it, and its counted lots' basis, value and gain by term,
    summed over the lots whose gain is known (null with no counted lot).
    ``not_in_lot``: shares outside every lot; ``over_count``: shares its
    lots hold beyond the account's count, whose lots are then left out;
    ``lots_without_gain``: its counted lots with no cost or no price, which
    the row's figures leave out (the row is incomplete when not 0).
    Its lots: ``GET /positions/{position_id}/lots``."""

    account_id: uuid.UUID
    account_name: str
    position_id: uuid.UUID | None
    symbol: str
    name: str | None
    quantity: PlainDecimal | None
    market_value: PlainDecimal | None
    lot_count: int
    lots_cost_basis: PlainDecimal | None
    lots_value: PlainDecimal | None
    short_term_gain: PlainDecimal | None
    long_term_gain: PlainDecimal | None
    not_in_lot: PlainDecimal
    over_count: PlainDecimal
    lots_without_gain: int  # counted lots with no cost or no price: the row is a partial sum


class TaxLotOut(BaseModel):
    """One counted open lot of a taxable account, valued at the holding's
    price: its remaining shares and basis (null unknown), value (null with
    no price), gain (null unless both are known), its term today and the
    day it is long from (the day after its anniversary)."""

    lot_id: uuid.UUID
    account_id: uuid.UUID
    account_name: str
    position_id: uuid.UUID
    symbol: str
    acquired_on: date_type
    long_from: date_type
    quantity: PlainDecimal
    cost_basis: PlainDecimal | None
    value: PlainDecimal | None
    gain: PlainDecimal | None
    term: Literal["short", "long"]

    @classmethod
    def of(cls, row: tax.UnsoldLot) -> "TaxLotOut":
        lot = row.lot
        return cls(
            lot_id=lot.lot_id,
            account_id=row.account.id,
            account_name=row.account.name,
            position_id=row.position_id,
            symbol=row.symbol,
            acquired_on=lot.acquired_on,
            long_from=lot.long_from,
            quantity=lot.quantity,
            cost_basis=lot.cost_basis,
            value=lot.value,
            gain=lot.gain,
            term=cast(Literal["short", "long"], lot.term),
        )


class TaxUnsoldTotalsOut(BaseModel):
    """The view's rows, and the basis, value and gain by term of its lots
    whose gain is known, over every page. Aggregates: they stay under
    ``withhold=amount``."""

    rows: int
    cost_basis: PlainDecimal
    value: PlainDecimal
    short_term_gain: PlainDecimal
    long_term_gain: PlainDecimal


class TaxLeftOutHoldingOut(BaseModel):
    account_id: uuid.UUID
    symbol: str
    quantity: PlainDecimal


class TaxUnsoldLeftOutOut(BaseModel):
    """What the lots' figures leave out: shares not in a lot, holdings whose
    lots exceed the account's count, holdings with no lots, and lots with no
    cost or no price."""

    not_in_lot: list[TaxLeftOutHoldingOut]
    over_count: list[TaxLeftOutHoldingOut]
    without_lots: int
    no_cost_lots: int
    no_price_lots: int


class TaxUnsoldOut(BaseModel):
    view: Literal["holding", "lot", "losses"]
    as_of: date_type
    accounts: list[TaxAccountOut]  # covered open accounts are read; closed ones hold nothing
    left_out: list[TaxAccountOut]
    holdings: list[TaxHoldingOut]  # the holding view's page
    lots: list[TaxLotOut]  # the lot and losses views' page
    totals: TaxUnsoldTotalsOut
    total: int  # rows over every page
    next_cursor: str | None
    excluded: TaxUnsoldLeftOutOut


_HOLDING_AMOUNTS = (
    "market_value",
    "lots_cost_basis",
    "lots_value",
    "short_term_gain",
    "long_term_gain",
)
_LOT_AMOUNTS = ("cost_basis", "value", "gain")


def _offset(cursor: str | None) -> int:
    try:
        offset = int(cursor) if cursor else 0
    except ValueError as exc:
        raise HTTPException(422, "cursor is the next_cursor of a previous page") from exc
    if offset < 0:
        raise HTTPException(422, "cursor is the next_cursor of a previous page")
    return offset


@router.get(
    "/tax/unsold",
    dependencies=[
        disclose(
            Emits(
                amount=(
                    *(f"holdings[].{f}" for f in _HOLDING_AMOUNTS),
                    *(f"lots[].{f}" for f in _LOT_AMOUNTS),
                )
            )
        )
    ],
)
@live(HOLDINGS, LEDGER)
def get_tax_unsold(
    token: ReadToken,
    session: DbSession,
    account: TaxScopeAccount = None,
    group: TaxScopeGroup = None,
    view: Annotated[
        Literal["holding", "lot", "losses"],
        Query(description="By holding, every lot by gain, or the lots worth less than cost"),
    ] = "holding",
    cursor: Annotated[
        str | None, Query(description="next_cursor from the previous page; omit for the first")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=tax.MAX_PAGE)] = tax.MAX_PAGE,
) -> TaxUnsoldOut:
    """Not sold yet (#1346, decision 369): what a sale today would realize
    across the taxable accounts in scope. By holding (by value, largest
    first), by lot (by gain, the largest loss first), or losses only. The
    totals count the lots whose gain is known; shares not in a lot, the lots
    of a holding whose lots exceed the account's count, and lots with no
    cost or no price are left out and named in ``excluded``. A gain is
    never computed where the basis is missing."""
    offset = _offset(cursor)
    consistent_read(session)
    try:
        found = tax.unsold(session, tax.scope(session, account_id=account, group=group))
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    lot_rows = found.losses() if view == "losses" else found.lots
    counted = (
        [lot for h in found.holdings for lot in h.lots]
        if view == "holding"
        else [row.lot for row in lot_rows]
    )
    t = tax.unsold_totals(counted)
    holdings = found.holdings if view == "holding" else []
    lots_page = lot_rows if view != "holding" else []
    size = len(holdings) if view == "holding" else len(lots_page)
    nxt = offset + limit
    return TaxUnsoldOut(
        view=view,
        as_of=found.today,
        accounts=[TaxAccountOut.of(a) for a in found.scope.covered if a.closed_at is None],
        left_out=[TaxAccountOut.of(a) for a in found.scope.left_out],
        holdings=[
            TaxHoldingOut(
                account_id=h.account.id,
                account_name=h.account.name,
                position_id=h.position_id,
                symbol=h.symbol,
                name=h.name,
                quantity=h.quantity,
                market_value=h.market_value,
                lot_count=len(h.lots),
                lots_cost_basis=h.lots_cost_basis,
                lots_value=h.lots_value,
                short_term_gain=h.short_term_gain,
                long_term_gain=h.long_term_gain,
                not_in_lot=h.not_in_lot,
                over_count=h.over_count,
                lots_without_gain=h.lots_without_gain,
            )
            for h in holdings[offset : offset + limit]
        ],
        lots=[TaxLotOut.of(row) for row in lots_page[offset : offset + limit]],
        totals=TaxUnsoldTotalsOut(**vars(t)),
        total=size,
        next_cursor=str(nxt) if nxt < size else None,
        excluded=_excluded_out(tax.excluded(found)),
    )


def _excluded_out(found: tax.Excluded) -> TaxUnsoldLeftOutOut:
    return TaxUnsoldLeftOutOut(
        not_in_lot=[
            TaxLeftOutHoldingOut(account_id=h.account.id, symbol=h.symbol, quantity=h.not_in_lot)
            for h in found.not_in_lot
        ],
        over_count=[
            TaxLeftOutHoldingOut(account_id=h.account.id, symbol=h.symbol, quantity=h.over_count)
            for h in found.over_count
        ],
        without_lots=found.without_lots,
        no_cost_lots=found.no_cost_lots,
        no_price_lots=found.no_price_lots,
    )


class TaxSoldTileOut(BaseModel):
    """Sold in the year: the gain by term of the sales with both a proceeds
    and a cost; ``unknown_term_gain`` that of the sales with no term (at the
    running average cost); ``sales`` the sell events plus closed lots;
    ``without_gain`` the lots sold with no proceeds or no cost, and
    ``without_term`` those with no term."""

    gain: PlainDecimal  # short plus long, the tile's figure (no-term sales apart)
    short_term_gain: PlainDecimal
    long_term_gain: PlainDecimal
    unknown_term_gain: PlainDecimal
    sales: int
    without_gain: int
    without_term: int


class TaxLotsTileOut(BaseModel):
    """Today's counted lots (not sold yet) or those below cost (losses you
    could use): their gain by term, of the lots whose gain is known, both
    terms' together (the tile's figure), and how many lots."""

    gain: PlainDecimal
    short_term_gain: PlainDecimal
    long_term_gain: PlainDecimal
    lots: int


class TaxIncomeOut(BaseModel):
    """Dividends and interest in the year (``income.dividends`` and
    ``income.interest`` and their children), and the rows that brought
    money in with no category (counted, never added). ``total``: the two
    together, the tile's figure."""

    total: PlainDecimal
    dividends: PlainDecimal
    interest: PlainDecimal
    uncategorized_rows: int


class TaxSummaryOut(BaseModel):
    year: int
    years: list[int]  # the year choices, newest first
    as_of: date_type  # the day the lots are valued
    accounts: list[TaxAccountOut]  # covered: the taxable accounts in scope
    left_out: list[TaxAccountOut]  # the open accounts in scope that are not taxable
    sold: TaxSoldTileOut
    not_sold: TaxLotsTileOut
    income: TaxIncomeOut
    losses: TaxLotsTileOut
    excluded: TaxUnsoldLeftOutOut
    turning_long: list[TaxLotOut]  # long from after today and within 90 days


def _lots_tile(t: tax.UnsoldTotals) -> TaxLotsTileOut:
    return TaxLotsTileOut(
        gain=t.short_term_gain + t.long_term_gain,
        short_term_gain=t.short_term_gain,
        long_term_gain=t.long_term_gain,
        lots=t.rows,
    )


@router.get(
    "/tax",
    dependencies=[disclose(Emits(amount=tuple(f"turning_long[].{f}" for f in _LOT_AMOUNTS)))],
)
@live(HOLDINGS, LEDGER)
def get_tax_summary(
    token: ReadToken,
    session: DbSession,
    account: TaxScopeAccount = None,
    group: TaxScopeGroup = None,
    year: TaxYear = None,
) -> TaxSummaryOut:
    """The Tax tab's tiles (#1346, decision 369) for the taxable accounts in
    scope: sold in the year by term, not sold yet and the losses you could
    use (today's lots), dividends and interest in the year, what the lots
    leave out, and the lots turning long-term within 90 days. Each tile is
    its table's total (`/investments/tax/sales`, `/investments/tax/unsold`);
    tiles are aggregates and stay under `withhold=amount`. Purser estimates
    no tax; the broker's 1099-B is the filing record."""
    consistent_read(session)
    today = clock.ledger_today()
    try:
        found = tax.summary(
            session,
            tax.scope(session, account_id=account, group=group),
            year if year is not None else today.year,
            today,
        )
    except NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    t = found.sold.totals
    return TaxSummaryOut(
        year=found.year,
        years=found.years,
        as_of=today,
        accounts=[TaxAccountOut.of(a) for a in found.scope.covered],
        left_out=[TaxAccountOut.of(a) for a in found.scope.left_out],
        sold=TaxSoldTileOut(
            gain=t["short"].realized_gain + t["long"].realized_gain,
            short_term_gain=t["short"].realized_gain,
            long_term_gain=t["long"].realized_gain,
            unknown_term_gain=t["unknown"].realized_gain,
            sales=found.sold.sales,
            without_gain=sum(x.without_gain for x in t.values()),
            without_term=t["unknown"].rows,
        ),
        not_sold=_lots_tile(found.not_sold),
        income=TaxIncomeOut(
            total=found.income.dividends + found.income.interest,
            dividends=found.income.dividends,
            interest=found.income.interest,
            uncategorized_rows=found.income.uncategorized_rows,
        ),
        losses=_lots_tile(found.losses),
        excluded=_excluded_out(found.excluded),
        turning_long=[TaxLotOut.of(row) for row in found.turning_long],
    )


@router.get(
    "/tax/sales.csv",
    dependencies=[disclose(Emits(amount=tax.CSV_AMOUNTS))],
    response_class=Response,
    responses={
        200: {
            "description": "The year's sales in Form 8949 column order (UTF-8 with a "
            "byte-order mark)",
            "content": {"text/csv": {"schema": {"type": "string"}}},
        }
    },
)
@not_live("file download")
def get_tax_sales_csv(
    request: Request,
    token: ReadToken,
    session: DbSession,
    account: TaxScopeAccount = None,
    group: TaxScopeGroup = None,
    year: TaxYear = None,
) -> Response:
    """The year's sales as a CSV in Form 8949 column order (#1346, decision
    369): (a) description, (b) acquired, (c) sold, (d) proceeds, (e) cost,
    (f) code, (g) adjustment, (h) gain or loss, then the Part (I short-term,
    II long-term, or Unknown) and the account. (d), (e) and (g) are rounded
    half up to cents and (h) is (d) - (e) + (g) from them; `W` and (g) only
    for a broker's wash-sale adjustment above 0; a figure Purser does not
    know is an empty cell (the cost of a sale at the running average cost
    included). The file is made of single amounts, so `withhold=amount` is
    refused (422)."""
    disclosure = getattr(request.state, "disclosure", None)
    if disclosure is not None and privacy.AMOUNT in disclosure.requested:
        raise HTTPException(422, "this export is made of single amounts; leave out withhold=amount")
    consistent_read(session)
    found = _tax_sales(session, account, group, year)
    if found.rows:
        privacy.note(observed={privacy.AMOUNT})
    return Response(
        tax.form_8949_csv(found.rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="purser-sales-{found.year}.csv"'},
    )
