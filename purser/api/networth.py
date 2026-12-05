"""Net worth and holdings API."""

import uuid
from datetime import date as date_type
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from purser import clock
from purser import networth as service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, disclose
from purser.api.positions import HoldingsSummaryLineOut
from purser.db import DbSession
from purser.holdings.overlay import Holding
from purser.ledger import LedgerError, NotFoundError

router = APIRouter(prefix="/networth", tags=["networth"])
holdings_router = APIRouter(prefix="/holdings", tags=["holdings"])


class BreakdownItem(BaseModel):
    account_id: uuid.UUID
    path: str
    type: str
    value: Decimal
    method: str


class NetWorthOut(BaseModel):
    as_of: date_type
    assets: Decimal
    liabilities: Decimal
    net_worth: Decimal
    breakdown: list[BreakdownItem]


class SeriesPoint(BaseModel):
    as_of: date_type
    assets: Decimal
    liabilities: Decimal
    net_worth: Decimal


class HoldingOut(BaseModel):
    account_id: uuid.UUID
    as_of: date_type
    symbol: str
    quantity: Decimal | None
    cost_basis: Decimal | None
    market_value: Decimal | None  # null = no price (a manual position adds nothing then)
    # feed = a SimpleFIN snapshot; manual = projected from a position tracked
    # by hand (decision 88), which also carries the close it used and its date.
    source: str = "feed"
    position_id: uuid.UUID | None = None
    price: Decimal | None = None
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
    in_transit: Decimal | None = None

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
            value_out_of_range=(
                h.market_value is None and h.price is not None and bool(h.quantity)
            ),
        )


def _handle(exc: LedgerError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if isinstance(exc, NotFoundError) else 422
    return HTTPException(code, str(exc))


@router.get("", dependencies=[disclose(NOTHING)])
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
    owned_assets: Decimal
    liabilities: Decimal
    owned_net_worth: Decimal
    unvested_value: Decimal | None
    known_unvested_value: Decimal
    potential_assets: Decimal | None
    potential_net_worth: Decimal | None
    complete: bool
    unvested_awards: int
    unknown_quantity_awards: int
    unsupported_currency_awards: int
    unpriced_symbols: list[str]
    stale_price_symbols: list[str]
    oldest_price_as_of: date_type | None
    next_vest_date: date_type | None


@router.get("/potential", dependencies=[disclose(NOTHING)])
def potential_net_worth(token: ReadToken, session: DbSession) -> PotentialNetWorthOut:
    """Home's potential assets/net worth including unvested stock at recorded
    prices, before tax withholding, conditional on vesting. Current snapshot
    only: no price forecast and no historical award reconstruction. Closed
    accounts are excluded; hidden accounts count as they do in owned net worth.
    """
    from purser.holdings.potential import overview

    return PotentialNetWorthOut(**overview(session, clock.ledger_today()))


@router.get("/series", dependencies=[disclose(NOTHING)])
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


class PortfolioLineOut(HoldingsSummaryLineOut):
    # The line's price is a close entered by hand (#689). An account from
    # SimpleFIN is otherwise valued by the bank, any other by Market data.
    manual_price: bool = False


class PortfolioAccountOut(BaseModel):
    account_id: uuid.UUID
    name: str
    path: str
    currency: str
    as_of: date_type | None
    source: str  # feed | manual: where the newest set came from
    cash: Decimal
    market_value: Decimal
    cost_basis: Decimal | None  # over the lines whose gain is known
    unrealized_gain: Decimal | None
    gain_pct: Decimal | None
    total: Decimal  # cash + market value: the account's reported balance
    lines: list[PortfolioLineOut]


class PortfolioTotalOut(BaseModel):
    currency: str
    market_value: Decimal
    cash: Decimal
    total: Decimal


class PortfolioOut(BaseModel):
    """Every open brokerage account's newest holdings (#684), largest
    account first, lines largest first. All figures are computed here."""

    as_of: date_type
    totals: list[PortfolioTotalOut]  # one per currency
    accounts: list[PortfolioAccountOut]
    lines: int
    stale_price: int
    no_price: int
    unpriceable: int


@holdings_router.get("/portfolio", dependencies=[disclose(NOTHING)])
def holdings_portfolio(token: ReadToken, session: DbSession) -> PortfolioOut:
    """Every open brokerage account's newest holdings set, from SimpleFIN or
    entered in Purser, each account's totals, totals per currency, and counts
    of stale, unpriced and unpriceable lines (#684). A line whose price is a
    close entered by hand says so (`manual_price`, #689). A line the bank
    values carries its implied price (market value / shares)."""
    from dataclasses import asdict

    from purser.holdings.portfolio import portfolio

    result = portfolio(session)
    accounts = []
    for account in result.accounts:
        s = account.summary
        lines = []
        for pl in account.lines:
            body = asdict(pl.line)
            body["price"] = pl.price
            lines.append(PortfolioLineOut(**body, manual_price=pl.manual_price))
        accounts.append(
            PortfolioAccountOut(
                account_id=account.account_id,
                name=account.name,
                path=account.path,
                currency=account.currency,
                as_of=s.as_of,
                source=s.source,
                cash=s.cash,
                market_value=s.market_value,
                cost_basis=s.cost_basis,
                unrealized_gain=s.unrealized_gain,
                gain_pct=s.gain_pct,
                total=s.total,
                lines=lines,
            )
        )
    return PortfolioOut(
        as_of=result.as_of,
        totals=[PortfolioTotalOut(**asdict(t)) for t in result.totals],
        accounts=accounts,
        lines=result.lines,
        stale_price=result.stale_price,
        no_price=result.no_price,
        unpriceable=result.unpriceable,
    )


@holdings_router.get("", dependencies=[disclose(NOTHING)])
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
