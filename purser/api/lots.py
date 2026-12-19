"""Lots, captures and awards API (issue #393, DESIGN section 8, decision
107).

Every route declares its scope (guardrail 4): reads are read scope, writes
(including a capture's dry run, which shares the write's validation) write
scope. A broker's lot and grant references are account identifiers: they are
encrypted at rest and omitted for non-admin API tokens (``external_ref``
null, ``external_ref_withheld`` true), as account external ids are; a caller
still NAMES a lot or award by its reference on input (matched by blind
index).
"""

import uuid
from collections.abc import Iterable
from datetime import date as date_type
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Discriminator, Field, RootModel, Tag
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import appsettings, clock, ledger, networth
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.api.investments import PerfRateOut, no_benchmark
from purser.core import holdings as holdings_core
from purser.core import lots as lots_core
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.holdings import awards as award_service
from purser.holdings import captures, lot_import, lots, service
from purser.holdings import cash as trade_cash
from purser.holdings.summary import percent
from purser.investments import performance
from purser.live.topics import HOLDINGS, LEDGER, SETTINGS, live
from purser.models import (
    ApiToken,
    Award,
    AwardVest,
    HoldingsCapture,
    Lot,
    LotDisposition,
    PositionEvent,
    Transaction,
)

from .positions import Acquisition, PositionOut, UnvestedOut, _handle

router = APIRouter(tags=["lots"])


def _plan_source(plan: str | None, set_by_person: bool) -> Literal["capture", "person"] | None:
    """Who named an award or a lot (decision 337)."""
    if set_by_person:
        return "person"
    return "capture" if plan is not None else None


def _withhold(token: ApiToken) -> bool:
    return security.withholds_external_ids(token.kind, token.scopes)


def _handle_capture(exc: ledger.LedgerError) -> HTTPException:
    if isinstance(exc, captures.PreviewStale | award_service.AwardPreviewStale):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "preview_stale",
                "message": str(exc),
                "plan_hash": exc.preview.plan_hash,
            },
        )
    if isinstance(exc, captures.CaptureConflicts | award_service.AwardCaptureConflicts):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "capture_conflicts",
                "message": str(exc),
                "plan_hash": exc.preview.plan_hash,
            },
        )
    if isinstance(exc, award_service.VestConflict):
        return HTTPException(
            status.HTTP_409_CONFLICT, detail={"code": "vest_conflict", "message": str(exc)}
        )
    return _handle(exc)


# ---------------------------------------------------------------------------
# Lots
# ---------------------------------------------------------------------------


class LotLinkOut(BaseModel):
    """The standing buy that records a captured lot's purchase (decision 167)."""

    event_id: uuid.UUID
    occurred_on: date_type
    transaction_id: uuid.UUID | None  # the buy's cash row, if it moved cash


class LotOut(BaseModel):
    id: uuid.UUID
    position_id: uuid.UUID
    status: Literal["open", "closed", "voided", "reversed"]
    acquired_on: date_type
    effective_on: date_type  # counts from this day (an adopted lot: from its end)
    acquisition: str
    plan: str | None
    plan_source: Literal["capture", "person"] | None = Field(
        description="Who named the lot (decision 337): `person` when its label was set or "
        "cleared through PATCH /lots/{id} (a later capture keeps it), `capture` when it came "
        "with the lot's record (the capture or import that adopted it, or the buy that "
        "opened it; `capture_id` names an adopting capture), null when it has no label."
    )
    external_ref: str | None
    external_ref_withheld: bool
    ordinal: int
    quantity: PlainDecimal  # when it began counting
    remaining: PlainDecimal
    basis_per_share: PlainDecimal | None  # null: unknown, never 0 by default
    cost_basis: PlainDecimal | None  # for `quantity`
    remaining_basis: PlainDecimal | None
    basis_source: str | None
    origin: Literal["event", "capture"]
    opened_by_event_id: uuid.UUID | None
    capture_id: uuid.UUID | None
    award_vest_id: uuid.UUID | None
    linked_by: LotLinkOut | None = None  # the buy that is this captured lot's purchase
    dispositions: int
    voided_at: datetime | None

    @classmethod
    def from_view(cls, v: lots.LotView, withhold: bool) -> "LotOut":
        lot = v.lot
        return cls(
            id=lot.id,
            position_id=lot.position_id,
            status=v.status,
            acquired_on=lot.acquired_on,
            effective_on=lot.effective_on,
            acquisition=lot.acquisition,
            plan=lot.plan,
            plan_source=_plan_source(lot.plan, lot.plan_set_by_person),
            external_ref=None if withhold else lot.external_ref,
            external_ref_withheld=withhold and lot.external_ref_bidx is not None,
            ordinal=lot.ordinal,
            quantity=lot.quantity,
            remaining=v.remaining,
            basis_per_share=lot.basis_per_share,
            cost_basis=lot.cost_basis,
            remaining_basis=v.remaining_basis,
            basis_source=lot.basis_source,
            origin="capture" if lot.capture_id else "event",
            opened_by_event_id=lot.opened_by_event_id,
            capture_id=lot.capture_id,
            award_vest_id=v.award_vest_id,
            linked_by=(
                LotLinkOut(
                    event_id=v.linked_by.event_id,
                    occurred_on=v.linked_by.occurred_on,
                    transaction_id=v.linked_by.transaction_id,
                )
                if v.linked_by is not None
                else None
            ),
            dispositions=v.dispositions,
            voided_at=lot.voided_at,
        )


class LotReadOut(LotOut):
    """A lot displayed as it stands on the ledger day."""

    current_basis_per_share: PlainDecimal | None
    opened_quantity: PlainDecimal | None
    market_value: PlainDecimal | None
    unrealized_gain: PlainDecimal | None
    gain_pct: PlainDecimal | None
    term: Literal["short", "long"]
    long_on: date_type | None
    total_return: PerfRateOut | None = Field(
        default=None,
        description=(
            "With `returns`: the lot's cost grown with the security's total return, from its "
            "purchase to today or to its sale (yearly after a year); null without `returns`"
        ),
    )
    benchmark_return: PerfRateOut | None = Field(
        default=None,
        description="With `returns`: the benchmark's total return over the same days",
    )

    @classmethod
    def from_current(
        cls,
        lot: lots.LotView,
        close: holdings_core.PricePoint | None,
        today: date_type,
        withhold: bool,
    ) -> "LotReadOut":
        base = LotOut.from_view(lot, withhold)
        value = holdings_core.valued(lot.remaining, close).value
        gain = holdings_core.unrealized_gain(value, lot.remaining_basis)
        short = lots_core.term(lot.lot.acquired_on, today) == "short"
        # A vest's lot with no label of its own shows its award's name.
        from_award = base.plan_source is None and lot.award_plan is not None
        return cls(
            **base.model_dump(exclude={"plan", "plan_source"}),
            plan=lot.award_plan if from_award else base.plan,
            plan_source=(
                _plan_source(lot.award_plan, lot.award_plan_set_by_person)
                if from_award
                else base.plan_source
            ),
            current_basis_per_share=lot.current_basis_per_share,
            opened_quantity=lot.opened_quantity,
            market_value=value,
            unrealized_gain=gain,
            gain_pct=percent(gain, lot.remaining_basis)
            if gain is not None and lot.remaining_basis is not None
            else None,
            term="short" if short else "long",
            long_on=lots_core.anniversary(lot.lot.acquired_on) + timedelta(days=1)
            if short
            else None,
        )


# A closed lot's figures (decision 366): withheld with amounts.
_CLOSED_AMOUNTS = ("cost_basis", "proceeds", "realized_gain", "wash_sale_adjustment", "price")

_LOT_AMOUNTS = (
    "total_return",
    "benchmark_return",
    "remaining_basis",
    "basis_per_share",
    "cost_basis",
    "current_basis_per_share",
    "market_value",
    "unrealized_gain",
    "gain_pct",
)


class FreshnessOut(BaseModel):
    """When the broker's lots were last observed (capture freshness), as
    opposed to the price's date (quote freshness, on the position)."""

    capture_id: uuid.UUID
    as_of: date_type
    captured_at: str
    completeness: str


class LotSummaryOut(BaseModel):
    position_id: uuid.UUID
    symbol: str
    quantity: PlainDecimal
    tracks_lots: bool
    open_lots: int
    lots_quantity: PlainDecimal
    unallocated_quantity: PlainDecimal
    basis_known: PlainDecimal
    basis_unknown_quantity: PlainDecimal
    cost_basis: PlainDecimal | None
    capture: FreshnessOut | None
    over_count: PlainDecimal = Field(
        default=Decimal(0),
        description="Shares the lots hold beyond the count (#1324): on an account whose "
        "holdings come from the feed, a count the feed lowered before the broker's closed "
        "lots were captured. Purser records no sale from it.",
    )
    count_source: Literal["events", "feed"] = Field(
        default="events",
        description="Where the count comes from: the position's events, or the feed's set on "
        "an account whose holdings come from the feed (decision 364).",
    )

    @classmethod
    def from_summary(cls, s: lots.LotSummary) -> "LotSummaryOut":
        return cls(
            position_id=s.position.id,
            symbol=s.position.symbol,
            quantity=s.quantity,
            tracks_lots=s.tracks_lots,
            open_lots=s.open_lots,
            lots_quantity=s.lots_quantity,
            unallocated_quantity=s.unallocated,
            basis_known=s.basis_known,
            basis_unknown_quantity=s.basis_unknown_quantity,
            cost_basis=s.cost_basis,
            capture=FreshnessOut(**s.freshness.__dict__) if s.freshness else None,
            over_count=s.over_count,
            count_source="feed" if s.count_source == "feed" else "events",
        )


class LotsTotalOut(BaseModel):
    """What a position's open lots add up to, each valued as its row is."""

    quantity: PlainDecimal
    cost_basis: PlainDecimal | None = Field(description="Null when a lot's basis is unknown.")
    market_value: PlainDecimal | None
    unrealized_gain: PlainDecimal | None

    @classmethod
    def of(
        cls, views: Iterable[lots.LotView], close: holdings_core.PricePoint | None
    ) -> "LotsTotalOut":
        quantity, basis, value, gain = Decimal(0), Decimal(0), Decimal(0), Decimal(0)
        basis_known = value_known = gain_known = True
        for view in views:
            worth = holdings_core.valued(view.remaining, close).value
            quantity += view.remaining
            if view.remaining_basis is None:
                basis_known = False
            else:
                basis += view.remaining_basis
            if worth is None:
                value_known = False
            else:
                value += worth
            lot_gain = holdings_core.unrealized_gain(worth, view.remaining_basis)
            if lot_gain is None:
                gain_known = False
            else:
                gain += lot_gain
        return cls(
            quantity=quantity,
            cost_basis=basis if basis_known else None,
            market_value=value if value_known else None,
            unrealized_gain=gain if gain_known else None,
        )


class LotPageOut(BaseModel):
    summary: LotSummaryOut
    lots: list[LotReadOut]
    total: int
    next_cursor: str | None
    position: PositionOut
    unallocated_value: PlainDecimal | None
    lots_total: LotsTotalOut = Field(
        description="What the open lots add up to, each valued as its row (#1324). It differs "
        "from `position` (the holding) by the shares not in a lot, or by the lots beyond "
        "the count (`summary.over_count`)."
    )
    closed: list["DispositionOut"] = Field(
        default_factory=list,
        description="With `show_closed`: the closed lots a capture recorded with no lot of "
        "Purser's (sold before Purser held it; decision 366), voided ones included.",
    )
    benchmark: str | None = Field(
        default=None, description="With `returns`: the benchmark the lots are compared with"
    )


@router.get(
    "/positions/{position_id}/lots",
    dependencies=[
        disclose(
            Emits(
                description=("lots[].plan",),
                amount=(
                    *(f"lots[].{field}" for field in _LOT_AMOUNTS),
                    *(f"closed[].{field}" for field in _CLOSED_AMOUNTS),
                ),
                # An aggregate of the lots: one lot's figures by subtraction.
                balance=tuple(
                    f"lots_total.{field}"
                    for field in ("cost_basis", "market_value", "unrealized_gain")
                ),
            )
        )
    ],
)
# SETTINGS: with `returns`, the default benchmark is the first configured.
@live(HOLDINGS, LEDGER, SETTINGS)
def list_lots(
    position_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    lot_status: Annotated[
        Literal["open", "closed", "voided", "reversed", "all"], Query(alias="status")
    ] = "open",
    limit: Annotated[int, Query(ge=1, le=lots.MAX_PAGE)] = 50,
    cursor: str | None = None,
    show_closed: bool = False,
    returns: Annotated[
        bool, Query(description="Add each lot's total return and the benchmark's (#1344)")
    ] = False,
    benchmark: Annotated[
        str | None,
        Query(
            description="With `returns`: the benchmark symbol; default the first configured; "
            "empty or `none` for none"
        ),
    ] = None,
) -> LotPageOut:
    """A position's lots in FIFO order (acquisition date, then ordinal), a
    page at a time, with the position's lot summary: shares in lots,
    unallocated shares, known basis and shares of unknown basis, and when
    the broker's lots were last captured. With `show_closed`, page over
    open and closed lots, including closed lots from earlier positions of
    the same account and symbol. With `returns`, each lot carries its total
    return and the benchmark's over its own days, from its purchase to today
    or to its sale."""
    consistent_read(session)
    today = clock.ledger_today()
    try:
        page = lots.list_lots(
            session,
            position_id,
            status=lot_status,
            limit=limit,
            cursor=cursor,
            today=today,
            show_closed=show_closed,
        )
        state = service.position_state(
            session,
            page.summary.position,
            stale_days=appsettings.effective().price_stale_days,
            today=today,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    withhold = _withhold(token)
    lots_out = [LotReadOut.from_current(v, state.price, today, withhold) for v in page.lots]
    chosen: str | None = None
    if returns:
        if benchmark is None:
            chosen = next(iter(appsettings.effective().price_benchmarks), None)
        elif not no_benchmark(benchmark):
            if benchmark.strip().lower() == performance.TARGET_MIX:
                raise HTTPException(
                    422,
                    f"{performance.TARGET_MIX} is not a ticker; the target mix compares a "
                    "whole scope",
                )
            try:
                chosen = holdings_core.normalize_symbol(benchmark)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        found = performance.lot_returns(
            session, page.summary.position.symbol, page.lots, chosen, today
        )
        for out in lots_out:
            figures = found[out.id]
            out.total_return = PerfRateOut.of(figures.total_return)
            if figures.benchmark_return is not None:
                out.benchmark_return = PerfRateOut.of(figures.benchmark_return)
    return LotPageOut(
        summary=LotSummaryOut.from_summary(page.summary),
        lots=lots_out,
        total=page.total,
        next_cursor=page.next_cursor,
        position=PositionOut.from_state(state),
        unallocated_value=holdings_core.valued(page.summary.unallocated, state.price).value,
        lots_total=LotsTotalOut.of(page.open_lots, state.price),
        closed=[
            DispositionOut.from_model(row, live=row.voided_at is None)
            for row in (lots.closed_records(session, page.summary.position) if show_closed else [])
        ],
        benchmark=chosen,
    )


# ---------------------------------------------------------------------------
# What if I sell (#1347, decision 371)
# ---------------------------------------------------------------------------


class SellEstimateLotIn(BaseModel):
    """A piece of a sale the person names: a lot, or `unallocated` for
    shares outside every lot."""

    lot_id: uuid.UUID | Literal["unallocated"]
    quantity: PlainDecimal = Field(gt=0)


class SellEstimateIn(BaseModel):
    quantity: PlainDecimal = Field(gt=0, description="shares to sell")
    method: Literal["fifo", "lifo", "hifo"] | None = Field(
        default=None,
        description="first in, last in or highest cost, from the lots only; with neither "
        "`method` nor `lots`, the account's `lot_method`",
    )
    lots: list[SellEstimateLotIn] | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="the pieces the person names, adding up to `quantity`; not with `method`",
    )


class SellEstimateLotOut(BaseModel):
    lot_id: uuid.UUID
    acquired_on: date_type
    long_from: date_type  # the day it is long-term from (the day after its anniversary)
    plan: str | None
    lot_quantity_left: PlainDecimal  # what the lot has before the sale
    quantity: PlainDecimal
    cost_basis: PlainDecimal | None
    proceeds: PlainDecimal | None
    gain: PlainDecimal | None
    term: Literal["short", "long"]


class SellEstimateTermOut(BaseModel):
    """A term's lot pieces whose gain is known, summed."""

    quantity: PlainDecimal
    proceeds: PlainDecimal
    cost_basis: PlainDecimal
    gain: PlainDecimal


class SellEstimateTermsOut(BaseModel):
    short: SellEstimateTermOut
    long: SellEstimateTermOut


class SellEstimateUnallocatedOut(BaseModel):
    quantity: PlainDecimal
    proceeds: PlainDecimal | None


class SellEstimateOut(BaseModel):
    """What a sale would draw today, recording nothing (decision 371)."""

    position_id: uuid.UUID
    account_id: uuid.UUID
    account_name: str
    holdings_source: Literal["feed", "manual"] = Field(
        description="`feed`: the broker's own lot method decides which shares a sale uses"
    )
    symbol: str
    as_of: date_type
    method: Literal["fifo", "lifo", "hifo", "specific"]
    quantity: PlainDecimal
    estimated: PlainDecimal = Field(description="the shares the estimate covers")
    beyond_lots: PlainDecimal = Field(
        description="shares a method could not draw: the lots hold fewer than asked"
    )
    count: PlainDecimal = Field(description="the holding's shares today")
    lot_shares: PlainDecimal = Field(description="the shares its lots can be drawn on for today")
    not_in_lot: PlainDecimal = Field(description="the holding's shares outside every lot")
    from_tomorrow: PlainDecimal = Field(
        description="shares in lots a capture adopted today: a sale can draw on them tomorrow"
    )
    lots_only: bool = Field(
        description="the holding has shares outside every lot: a method draws on lots only, "
        "and a sale recorded in Purser names which shares it sells"
    )
    price: PlainDecimal | None
    price_as_of: date_type | None
    reason: Literal["no_price"] | None
    proceeds: PlainDecimal | None = Field(description="the whole estimate's, with no fees")
    cost_basis: PlainDecimal | None = Field(description="over the lot pieces whose gain is known")
    gain: PlainDecimal | None = Field(description="over the lot pieces whose gain is known")
    terms: SellEstimateTermsOut | None = Field(
        description="the lot pieces whose gain is known, by term; null with no close"
    )
    unallocated: SellEstimateUnallocatedOut | None
    no_basis_lots: int
    lots: list[SellEstimateLotOut]

    @classmethod
    def of(cls, found: Any) -> "SellEstimateOut":
        def term(t: Any) -> SellEstimateTermOut:
            return SellEstimateTermOut(
                quantity=t.quantity, proceeds=t.proceeds, cost_basis=t.cost_basis, gain=t.gain
            )

        return cls(
            position_id=found.position.id,
            account_id=found.account.id,
            account_name=found.account.name,
            holdings_source=found.holdings_source,
            symbol=found.position.symbol,
            as_of=found.as_of,
            method=found.method,
            quantity=found.quantity,
            estimated=found.estimated,
            beyond_lots=found.beyond_lots,
            count=found.count,
            lot_shares=found.lot_shares,
            not_in_lot=found.not_in_lot,
            from_tomorrow=found.from_tomorrow,
            lots_only=found.lots_only,
            price=found.price,
            price_as_of=found.price_as_of,
            reason=found.reason,
            proceeds=found.proceeds,
            cost_basis=found.cost_basis,
            gain=found.gain,
            terms=(
                SellEstimateTermsOut(
                    short=term(found.terms["short"]), long=term(found.terms["long"])
                )
                if found.terms is not None
                else None
            ),
            unallocated=(
                SellEstimateUnallocatedOut(
                    quantity=found.unallocated.quantity, proceeds=found.unallocated.proceeds
                )
                if found.unallocated is not None
                else None
            ),
            no_basis_lots=found.no_basis_lots,
            lots=[
                SellEstimateLotOut(
                    lot_id=p.lot_id,
                    acquired_on=p.acquired_on,
                    long_from=p.long_from,
                    plan=p.plan,
                    lot_quantity_left=p.lot_quantity_left,
                    quantity=p.quantity,
                    cost_basis=p.cost_basis,
                    proceeds=p.proceeds,
                    gain=p.gain,
                    term=p.term,
                )
                for p in found.lots
            ],
        )


@router.post(
    "/positions/{position_id}/sell-estimate",
    dependencies=[
        disclose(
            Emits(
                description=("lots[].plan",),
                # A lot piece's figures are single amounts; the totals and
                # the terms are aggregates and stay, as on /tax/unsold.
                amount=(
                    "lots[].cost_basis",
                    "lots[].proceeds",
                    "lots[].gain",
                    "unallocated.proceeds",
                ),
            )
        )
    ],
)
def sell_estimate(
    position_id: uuid.UUID, body: SellEstimateIn, token: ReadToken, session: DbSession
) -> SellEstimateOut:
    """What if I sell (#1347, decision 371): what selling `quantity` shares
    today would draw, at the latest close, recording nothing (read scope; a
    body because the lots named are a list). By `method` it draws on the
    lots only, so a holding with shares outside every lot says so
    (`lots_only`, `not_in_lot`) and a quantity beyond the lots is covered up
    to them (`beyond_lots`); naming `lots` (`unallocated` for shares outside
    every lot) draws exactly those. Each lot piece carries the basis,
    proceeds, gain and term a recorded sale would. On an account whose
    holdings come from the feed the broker's own lot method decides the
    real sale. Purser estimates no tax. 404 for an unknown position; 422
    with `detail.code` `no_lots`, `over_count`, `more_than_held`,
    `allocation`, `coverage`, `overdrawn`, `before_lot`, `hifo_unknown_basis`
    or `quantity`."""
    from purser.investments import tax

    consistent_read(session)
    pairs = (
        [(None if p.lot_id == "unallocated" else p.lot_id, p.quantity) for p in body.lots]
        if body.lots
        else None
    )
    try:
        position = service.get_position(session, position_id)
        found = tax.sell_estimate(
            session, position, quantity=body.quantity, method=body.method, lots=pairs
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return SellEstimateOut.of(found)


class DispositionOut(BaseModel):
    id: uuid.UUID
    event_id: uuid.UUID | None  # null: a closed lot a capture recorded (decision 366)
    capture_id: uuid.UUID | None = None  # the capture that recorded a closed lot
    origin: Literal["event", "capture"] = "event"
    acquired_on: date_type | None = None  # a closed lot's own acquisition day
    occurrence: int | None = None
    wash_sale_adjustment: PlainDecimal | None = None  # the broker's, never applied
    voided: bool = False  # a closed lot voided
    lot_id: uuid.UUID | None  # null: the unallocated shares, or a closed lot of its own
    disposed_on: date_type
    quantity: PlainDecimal
    cost_basis: PlainDecimal | None
    proceeds: PlainDecimal | None
    realized_gain: PlainDecimal | None
    term: Literal["short", "long"] | None
    method: str
    live: bool  # false once its event is reversed
    event_kind: str | None = None
    price: PlainDecimal | None = None
    transaction_id: uuid.UUID | None = None

    @classmethod
    def from_model(cls, d: LotDisposition, live: bool) -> "DispositionOut":
        return cls(
            id=d.id,
            event_id=d.event_id,
            capture_id=d.capture_id,
            origin="capture" if d.capture_id is not None else "event",
            acquired_on=d.acquired_on,
            occurrence=d.occurrence,
            wash_sale_adjustment=d.wash_sale_adjustment,
            voided=d.voided_at is not None,
            lot_id=d.lot_id,
            disposed_on=d.disposed_on,
            quantity=d.quantity,
            cost_basis=d.cost_basis,
            proceeds=d.proceeds,
            realized_gain=d.realized_gain,
            term=d.term,
            method=d.method,
            live=live,
        )


class LotOpeningOut(BaseModel):
    kind: str
    occurred_on: date_type
    quantity: PlainDecimal
    price: PlainDecimal | None
    fees: PlainDecimal | None


class LotVestOut(BaseModel):
    date: date_type
    gross: PlainDecimal | None
    withheld: PlainDecimal | None
    delivered: PlainDecimal | None
    price: PlainDecimal | None


class LotDetailOut(LotReadOut):
    disposition_rows: list[DispositionOut]
    opening: LotOpeningOut | None
    vest: LotVestOut | None
    plan_named_on: date_type | None = Field(
        default=None,
        description="When `plan_source` is `capture`, the day of the capture that named the "
        "lot (#1343): the lot capture that adopted it, or for a vest's lot showing its "
        "award's name, the day that award was captured. Null otherwise.",
    )


@router.get(
    "/lots/{lot_id}",
    dependencies=[
        disclose(
            Emits(
                description=("plan",),
                amount=(
                    *_LOT_AMOUNTS,
                    "opening.price",
                    "opening.fees",
                    "vest.price",
                    "disposition_rows[].price",
                    "disposition_rows[].cost_basis",
                    "disposition_rows[].proceeds",
                    "disposition_rows[].realized_gain",
                    "disposition_rows[].wash_sale_adjustment",
                ),
            )
        )
    ],
)
@live(HOLDINGS, LEDGER)
def get_lot(lot_id: uuid.UUID, token: ReadToken, session: DbSession) -> LotDetailOut:
    """One lot with every disposition that drew on it (reversed ones
    included, `live: false`)."""
    consistent_read(session)
    today = clock.ledger_today()
    try:
        detail = lots.lot_detail(session, lot_id)
        position = service.get_position(session, detail.view.lot.position_id)
        state = service.position_state(
            session,
            position,
            stale_days=appsettings.effective().price_stale_days,
            today=today,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    base = LotReadOut.from_current(detail.view, state.price, today, _withhold(token))
    view = detail.view
    opening_id = view.lot.opened_by_event_id
    if opening_id is None and view.linked_by is not None:
        opening_id = view.linked_by.event_id
    event_ids = {row.event_id for row, _live in detail.dispositions if row.event_id is not None}
    if opening_id is not None:
        event_ids.add(opening_id)
    events = (
        {
            row.id: row
            for row in session.scalars(select(PositionEvent).where(PositionEvent.id.in_(event_ids)))
        }
        if event_ids
        else {}
    )
    opener = events.get(opening_id) if opening_id is not None else None
    vest = session.get(AwardVest, view.award_vest_id) if view.award_vest_id is not None else None
    named_on = None
    if base.plan_source == "capture":
        if view.lot.plan is None and vest is not None:
            award = session.get(Award, vest.award_id)
            named_on = clock.ledger_date(award.created_at) if award is not None else None
        elif view.lot.capture_id is not None:
            capture = session.get(HoldingsCapture, view.lot.capture_id)
            named_on = capture.as_of if capture is not None else None
    vest_details = None
    if vest is not None:
        vest_details = LotVestOut(
            date=vest.vest_date,
            gross=vest.vested_gross,
            withheld=vest.vested_withheld,
            delivered=vest.vested_net,
            price=vest.vested_fmv,
        )
    elif opener is not None and opener.kind == holdings_core.VEST:
        vest_details = LotVestOut(
            date=opener.occurred_on,
            gross=opener.gross_quantity,
            withheld=opener.withheld_quantity,
            delivered=opener.quantity,
            price=opener.price,
        )
    cash_ids = {
        event.transaction_id
        for event in events.values()
        if event.kind == holdings_core.SELL and event.transaction_id is not None
    }
    cash_rows = (
        {
            row.id: row
            for row in session.scalars(select(Transaction).where(Transaction.id.in_(cash_ids)))
        }
        if cash_ids
        else {}
    )
    dispositions = []
    for disposition, standing in detail.dispositions:
        row = DispositionOut.from_model(disposition, standing)
        if disposition.event_id is None:  # a closed lot: no event, no cash
            dispositions.append(row)
            continue
        event = events[disposition.event_id]
        row.event_kind = event.kind
        row.price = event.price
        tx = (
            cash_rows.get(event.transaction_id)
            if standing and event.transaction_id is not None
            else None
        )
        if tx is not None:
            row.transaction_id = trade_cash.live_cash(session, tx).id
        dispositions.append(row)
    return LotDetailOut(
        **base.model_dump(),
        disposition_rows=dispositions,
        opening=LotOpeningOut(
            kind=opener.kind,
            occurred_on=opener.occurred_on,
            quantity=opener.quantity,
            price=opener.price,
            fees=opener.fees,
        )
        if opener is not None
        else None,
        vest=vest_details,
        plan_named_on=named_on,
    )


class LotVoid(BaseModel):
    note: str | None = Field(default=None, max_length=500)


@router.post("/lot-dispositions/{disposition_id}/void")
def void_closed_lot(
    disposition_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
    body: LotVoid | None = None,
) -> DispositionOut:
    """Void a closed lot a capture recorded (decision 366): it counts for
    nothing from now on and stays as history; the lot it drew on has its
    shares back. A sale recorded as an event is undone by reversing that
    event instead. Capturing the same closed lot again records it afresh."""
    try:
        row = lots.void_closed(
            session, disposition_id=disposition_id, note=body.note if body else None, token=token
        )
        out = DispositionOut.from_model(row, live=False)
    except ledger.LedgerError as exc:
        raise _handle_capture(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return out


class LotBasisUpdate(BaseModel):
    basis_per_share: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24
    )
    cost_basis: PlainDecimal | None = Field(default=None, ge=0, decimal_places=4, max_digits=20)
    note: str | None = Field(
        default=None,
        max_length=500,
        description="Why: kept in the change's audit row (the basis correction's, the "
        "name's, or both).",
    )
    plan: str | None = Field(
        default=None,
        max_length=200,
        description="The lot's plan label, the person's to set (decision 337): a later "
        "capture keeps it. Only the label changes; the broker's next capture still matches "
        "the lot. Null or blank clears it. Sent alone, it leaves the basis as it is.",
    )


def _lot_out(session: Session, lot: Lot, token: ApiToken) -> LotOut:
    detail = lots.lot_detail(session, lot.id)
    return LotOut.from_view(detail.view, _withhold(token))


@router.post("/lots/{lot_id}/void")
def void_lot(
    lot_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
    body: LotVoid | None = None,
) -> LotOut:
    """Void a lot adopted from a capture: it stops counting and stays as
    read-only history. Refused (422 `lot_has_dispositions`) while a live
    sale or transfer out draws on it — reverse those first — and for a lot
    opened by an event (reverse the event instead)."""
    try:
        lot = lots.void_lot(session, lot_id=lot_id, note=body.note if body else None, token=token)
        out = _lot_out(session, lot, token)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return out


@router.patch("/lots/{lot_id}")
def correct_lot_basis(
    lot_id: uuid.UUID,
    body: LotBasisUpdate,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> LotOut:
    """Set or correct a lot's basis (per share, total, or both agreeing;
    neither sets it back to unknown), or name it (`plan`). Refused (422
    `basis_locked`) while a disposition drew on the lot: its basis came from
    it; naming it is not refused then. A body with `plan` and no basis field
    names the lot only. Both audited."""
    fields = body.model_fields_set
    try:
        if "plan" in fields:
            lot = lots.name_lot(session, lot_id=lot_id, plan=body.plan, note=body.note, token=token)
        if "plan" not in fields or fields & {"basis_per_share", "cost_basis"}:
            lot = lots.correct_basis(
                session,
                lot_id=lot_id,
                basis_per_share=body.basis_per_share,
                cost_basis=body.cost_basis,
                note=body.note,
                token=token,
            )
        out = _lot_out(session, lot, token)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return out


# ---------------------------------------------------------------------------
# Lot captures
# ---------------------------------------------------------------------------


class CaptureLotIn(BaseModel):
    acquired_on: date_type
    quantity: PlainDecimal = Field(
        ge=0,
        decimal_places=10,
        max_digits=24,
        description="Shares remaining in the lot on `as_of` (the broker's figure).",
    )
    external_ref: str | None = Field(
        default=None,
        max_length=200,
        description="The broker's lot reference, when it shows one: the lot's identity.",
    )
    plan: str | None = Field(default=None, max_length=200, description="Plan or source label.")
    ordinal: int | None = Field(
        default=None,
        ge=1,
        description="Without a reference, tells lots of one acquisition date and plan apart "
        "(required when there are several; keep it stable between captures).",
    )
    basis_per_share: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24
    )
    cost_basis: PlainDecimal | None = Field(
        default=None,
        ge=0,
        decimal_places=4,
        max_digits=20,
        description="Total basis of the REMAINING shares, as the broker shows it.",
    )
    acquisition: Acquisition = "unknown"


class CaptureClosedIn(BaseModel):
    """A closed lot from the broker's closed-lot (realized gains) report
    (decision 366): recorded as a sale of its lot, never inferred."""

    acquired_on: date_type
    sold_on: date_type = Field(description="On or before `as_of`.")
    quantity: PlainDecimal = Field(gt=0, decimal_places=10, max_digits=24)
    proceeds: PlainDecimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description="The broker's net proceeds. Omitted: the shares left with no sale (a "
        "transfer, a gift): no proceeds and no gain.",
    )
    cost_basis: PlainDecimal | None = Field(default=None, ge=0, decimal_places=4, max_digits=20)
    basis_per_share: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24
    )
    external_ref: str | None = Field(
        default=None, max_length=200, description="The lot's reference, when the report shows it."
    )
    plan: str | None = Field(default=None, max_length=200)
    ordinal: int | None = Field(
        default=None, ge=1, description="Names the lot among lots of one date and plan."
    )
    occurrence: int | None = Field(
        default=None,
        ge=1,
        description="Tells identical sales apart (same acquisition day, sale day and shares).",
    )
    term: Literal["short", "long"] | None = Field(
        default=None, description="The broker's; derived from the dates when omitted."
    )
    wash_sale_adjustment: PlainDecimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description="The broker's disallowed loss: stored and shown, never applied.",
    )


class CapturePositionIn(BaseModel):
    symbol: str = Field(min_length=1, max_length=15)
    name: str | None = Field(default=None, max_length=200)
    lots: list[CaptureLotIn] = Field(default_factory=list, max_length=captures.MAX_ROWS)
    closed: list[CaptureClosedIn] = Field(
        default_factory=list,
        max_length=captures.MAX_ROWS,
        description="The broker's closed lots of the symbol (decision 366), on an account "
        "whose holdings come from the feed; never stale, and a capture with closed rows only "
        "is sent `partial`. When the open list at hand is older than one already captured, "
        "send the closed rows on their own.",
    )


class LotCaptureBody(BaseModel):
    as_of: date_type = Field(description="The day the broker's figures are as of.")
    captured_at: datetime = Field(description="When the figures were read (an ISO instant).")
    completeness: Literal["complete", "partial"] = Field(
        description="`complete`: each listed symbol's lot list is the broker's whole list "
        "(missing lots become conflicts, the share count is recounted up to the total; on an "
        "account whose holdings come from the feed, never: the feed is the count, and the lots "
        "must fit in it on `as_of`). "
        "`partial`: only the rows given; nothing is inferred from absence, and the share "
        "count never changes."
    )
    positions: list[CapturePositionIn] = Field(min_length=1, max_length=captures.MAX_SYMBOLS)
    source_note: str | None = Field(default=None, max_length=500)
    basis_policy: Literal["keep", "replace"] = "keep"
    dry_run: bool = Field(default=True, description="Preview only (the default).")
    expect_hash: str | None = Field(
        default=None, description="Commit: the `plan_hash` of the preview being committed."
    )
    skip_conflicts: bool = False

    def capture(self, account_id: uuid.UUID) -> captures.LotCaptureIn:
        return captures.LotCaptureIn(
            account=str(account_id),
            as_of=self.as_of,
            captured_at=self.captured_at,
            completeness=self.completeness,
            source_note=self.source_note,
            basis_policy=self.basis_policy,
            positions=tuple(
                captures.SymbolIn(
                    symbol=p.symbol,
                    name=p.name,
                    lots=tuple(
                        captures.LotIn(
                            acquired_on=r.acquired_on,
                            quantity=r.quantity,
                            external_ref=r.external_ref,
                            plan=r.plan,
                            ordinal=r.ordinal,
                            basis_per_share=r.basis_per_share,
                            cost_basis=r.cost_basis,
                            acquisition=r.acquisition,
                        )
                        for r in p.lots
                    ),
                    closed=tuple(captures.ClosedIn(**r.model_dump()) for r in p.closed),
                )
                for p in self.positions
            ),
        )


class PlanItemOut(BaseModel):
    kind: str  # a change kind, or a conflict code
    row: int | None = None
    lot_id: uuid.UUID | None = None
    quantity: PlainDecimal | None = None
    message: str | None = None


class SymbolPlanOut(BaseModel):
    symbol: str
    position_id: uuid.UUID | None
    stale: bool
    latest_capture_as_of: date_type | None
    changes: list[PlanItemOut]
    conflicts: list[PlanItemOut]
    unchanged: int
    skipped_zero: int
    not_in_capture: int
    target_quantity: PlainDecimal | None


class CaptureOut(BaseModel):
    """A capture's plan (dry run) or what its commit applied."""

    dry_run: bool
    applied: bool
    retry: bool  # the exact request was applied before; nothing written now
    repeat_of: uuid.UUID | None  # same holdings observed again: freshness only
    plan_hash: str
    capture_id: uuid.UUID | None
    # The capture's as-of day; on a retry the first capture's, whatever the
    # request sent.
    as_of: date_type
    conflicts: int
    symbols: list[SymbolPlanOut]
    skipped_symbols: list[str] = []
    created_lots: list[uuid.UUID] = []


def _symbol_out(s: captures.SymbolPreview) -> SymbolPlanOut:
    return SymbolPlanOut(
        symbol=s.symbol,
        position_id=s.position_id,
        stale=s.stale,
        latest_capture_as_of=s.latest_capture_as_of,
        changes=[
            PlanItemOut(kind=c.kind, row=c.row, lot_id=c.lot_id, quantity=c.quantity)
            for c in s.plan.changes
        ],
        conflicts=[
            PlanItemOut(kind=c.code, row=c.row, lot_id=c.lot_id, message=c.message)
            for c in s.plan.conflicts
        ],
        unchanged=s.plan.unchanged,
        skipped_zero=s.plan.skipped_zero,
        not_in_capture=s.plan.not_in_capture,
        target_quantity=s.plan.target_quantity,
    )


@router.post(
    "/accounts/{account_id}/lot-captures",
    responses={409: {"description": "`preview_stale` or `capture_conflicts` (detail.code)."}},
)
def capture_lots(
    account_id: uuid.UUID,
    body: LotCaptureBody,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> CaptureOut:
    """Bulk, idempotent lot input: a broker's lot list as of a day, on any
    brokerage account. Where the holdings come from the feed, the feed stays
    the share count: the capture never recounts, and its lots must fit in
    the feed's count on `as_of` (`insufficient_unallocated`); shares beyond
    them are not in a lot (decision 365). A dry run
    (the default) returns the plan and its `plan_hash`; commit with
    `dry_run: false` and `expect_hash`. A commit whose state changed since
    the preview is 409 `preview_stale`; one with conflicts is 409
    `capture_conflicts` unless `skip_conflicts` (then a symbol with any
    conflict is left out whole). The exact request again is a no-op
    (`retry`); the same holdings observed later record freshness only
    (`repeat_of`). A lower remaining quantity, an increase, a lot missing
    from a complete capture, a differing basis, an ambiguous identity or an
    older capture is a conflict, never a sale, a deletion or an edit. A row
    that matches no lot takes the one lot a buy opened on its date with no
    reference and no plan holding exactly its quantity (`assign_ref`,
    `assign_plan`; `identity_collision` when the plan's slot is taken), and a
    partial capture never adopts a new lot beside such a lot
    (`possible_duplicate`; decision 167)."""
    capture = body.capture(account_id)
    try:
        if body.dry_run:
            preview = captures.preview(session, capture)
            session.rollback()
            return CaptureOut(
                dry_run=True,
                applied=False,
                retry=preview.already_applied is not None,
                repeat_of=preview.repeat_of,
                plan_hash=preview.plan_hash,
                capture_id=preview.already_applied.id if preview.already_applied else None,
                as_of=preview.already_applied.as_of
                if preview.already_applied
                else preview.capture.as_of,
                conflicts=preview.conflicts,
                symbols=[_symbol_out(s) for s in preview.symbols],
            )
        if not body.expect_hash:
            raise ledger.LedgerError("a commit needs expect_hash: the plan_hash of its preview")
        applied = captures.commit(
            session,
            capture,
            expect_hash=body.expect_hash,
            skip_conflicts=body.skip_conflicts,
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle_capture(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return CaptureOut(
        dry_run=False,
        applied=not applied.retry,
        retry=applied.retry,
        repeat_of=applied.capture.repeat_of,
        plan_hash=applied.preview.plan_hash,
        capture_id=applied.capture.id,
        as_of=applied.capture.as_of,
        conflicts=applied.preview.conflicts,
        symbols=[_symbol_out(s) for s in applied.preview.symbols],
        skipped_symbols=list(applied.skipped_symbols),
        created_lots=list(applied.created_lots),
    )


class LotImportBody(BaseModel):
    """A broker's lot CSV for one account (#625, decision 367)."""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=5_000_000, description="The file's text.")
    column_map: dict[str, str] | None = Field(
        default=None,
        description="Field -> the file's header, laid over the columns found by name: the "
        "map wins for the fields it names, the others are found as without it. "
        "Fields: symbol, acquired_on, quantity, cost_basis, basis_per_share, sold_on, "
        "proceeds, term, wash_sale_adjustment, external_ref, plan, acquisition. A row with "
        "`sold_on` is a closed lot.",
    )
    date_format: Literal["mdy", "dmy"] | None = Field(
        default=None,
        description="The order of slashed dates; YYYY-MM-DD always reads. Default: read "
        "from the file, where a part above 12 is the day; a file whose dates do not "
        "settle it is a 422 asking for date_format.",
    )
    symbol: str | None = Field(
        default=None,
        max_length=15,
        description="The holding every row is of, for a file with no symbol column.",
    )
    as_of: date_type | None = Field(
        default=None, description="The day the file's figures are as of (default today)."
    )
    completeness: Literal["complete", "partial"] | None = Field(
        default=None,
        description="Default: complete when the file has open lots, partial when it has "
        "closed lots only. Send closed lots on their own when the open list is older than "
        "one already captured.",
    )
    basis_policy: Literal["keep", "replace"] = "keep"
    dry_run: bool = Field(default=True, description="Preview only (the default).")
    expect_hash: str | None = None
    skip_conflicts: bool = False

    def data(self, account_id: uuid.UUID) -> lot_import.ImportIn:
        return lot_import.ImportIn(
            account=str(account_id),
            content=self.content,
            column_map=self.column_map,
            date_format=self.date_format,
            symbol=self.symbol,
            as_of=self.as_of,
            completeness=self.completeness,
            basis_policy=self.basis_policy,
        )


class LotFileProblemOut(BaseModel):
    """A lot file Purser cannot read (#625, E2): what the person does next."""

    code: Literal["columns_not_found", "date_order_unknown", "unreadable_file"] = Field(
        description="`columns_not_found`: map the `missing` fields among `columns` "
        "(`column_map`, or `symbol` for a file of one holding); `date_order_unknown`: send "
        "`date_format`; `unreadable_file`: the cell at `row` and `column`, when there is one."
    )
    message: str
    row: int | None = Field(description="1 is the first row after the header.")
    column: str | None
    missing: list[str] = Field(description="The fields no column was found for.")
    columns: list[str] = Field(description="The file's own headers.")
    detected: dict[str, str] = Field(description="The fields found: field -> the file's header.")


class LotFileRefusedOut(BaseModel):
    detail: LotFileProblemOut


class RequestErrorOut(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class RequestRefusedOut(BaseModel):
    """A request body FastAPI refused (its validation error)."""

    detail: list[RequestErrorOut]


def _import_refusal(value: Any) -> str:
    detail = value.get("detail") if isinstance(value, dict) else getattr(value, "detail", None)
    return "request" if isinstance(detail, list) else "file"


class LotImportRefusedOut(
    RootModel[
        Annotated[
            Annotated[LotFileRefusedOut, Tag("file")]
            | Annotated[RequestRefusedOut, Tag("request")],
            Discriminator(_import_refusal),
        ]
    ]
):
    """A lot import's 422: the file (`detail.code`) or the request body."""


@router.post(
    "/accounts/{account_id}/lot-imports",
    responses={
        409: {"description": "`preview_stale` or `capture_conflicts` (detail.code)."},
        422: {
            "model": LotImportRefusedOut,
            "description": "A file Purser cannot read (`detail.code`), or a request body "
            "it refuses.",
        },
    },
)
def import_lots(
    account_id: uuid.UUID,
    body: LotImportBody,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> CaptureOut:
    """Import a broker's lot CSV (#625, decision 367): open lots and closed
    lots (a row with a sale date) as the capture an agent would send, with
    the same plan, conflicts and `plan_hash`. A dry run (the default) is the
    preview; commit with `dry_run: false` and `expect_hash`. The file is
    archived raw-first. Importing the same file again with the same mapping,
    completeness and basis policy, on any day, is a retry (`retry`): nothing
    is written, a new `as_of` is ignored and the answer's `as_of` is the
    first capture's. A file committed with `skip_conflicts` that skipped a
    symbol is planned again when imported again. A file Purser cannot read
    is a 422 whose `detail.code` is `columns_not_found` (`missing` names the
    fields, `columns` the file's headers, to send `column_map` or `symbol`)
    or `unreadable_file` (the `row`, 1 being the first after the header, and
    `column` of the cell when there is one)."""
    data = body.data(account_id)
    try:
        if body.dry_run:
            planned = lot_import.preview(session, data)
            session.rollback()
            return CaptureOut(
                dry_run=True,
                applied=False,
                retry=planned.already_applied is not None,
                repeat_of=planned.repeat_of,
                plan_hash=planned.plan_hash,
                capture_id=planned.already_applied.id if planned.already_applied else None,
                as_of=planned.already_applied.as_of
                if planned.already_applied
                else planned.capture.as_of,
                conflicts=planned.conflicts,
                symbols=[_symbol_out(s) for s in planned.symbols],
            )
        if not body.expect_hash:
            raise ledger.LedgerError("a commit needs expect_hash: the plan_hash of its preview")
        applied = lot_import.commit(
            session,
            data,
            expect_hash=body.expect_hash,
            skip_conflicts=body.skip_conflicts,
            token=token,
        )
    except lot_import.LotFileError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=LotFileProblemOut(
                code=exc.code,
                message=str(exc),
                row=exc.row,
                column=exc.column,
                missing=list(exc.missing),
                columns=list(exc.headers),
                detected=dict(exc.detected),
            ).model_dump(),
        ) from exc
    except ledger.LedgerError as exc:
        raise _handle_capture(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return CaptureOut(
        dry_run=False,
        applied=not applied.retry,
        retry=applied.retry,
        repeat_of=applied.capture.repeat_of,
        plan_hash=applied.preview.plan_hash,
        capture_id=applied.capture.id,
        as_of=applied.capture.as_of,
        conflicts=applied.preview.conflicts,
        symbols=[_symbol_out(s) for s in applied.preview.symbols],
        skipped_symbols=list(applied.skipped_symbols),
        created_lots=list(applied.created_lots),
    )


class CaptureRecordOut(BaseModel):
    id: uuid.UUID
    kind: str
    as_of: date_type
    captured_at: datetime
    completeness: str
    symbols: list[str]
    repeat_of: uuid.UUID | None
    origin: str
    source_note: str | None
    result: dict[str, Any]
    created_at: datetime


@router.get("/accounts/{account_id}/captures", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, LEDGER)
def list_captures(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    kind: Literal["lots", "awards", "events"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
) -> list[CaptureRecordOut]:
    """The account's applied captures, newest first: provenance and capture
    freshness."""
    stmt = select(HoldingsCapture).where(HoldingsCapture.account_id == account_id)
    if kind:
        stmt = stmt.where(HoldingsCapture.kind == kind)
    rows = session.execute(stmt.order_by(HoldingsCapture.created_at.desc()).limit(limit)).scalars()
    return [
        CaptureRecordOut(
            id=r.id,
            kind=r.kind,
            as_of=r.as_of,
            captured_at=r.captured_at,
            completeness=r.completeness,
            symbols=r.symbols,
            repeat_of=r.repeat_of,
            origin=r.origin,
            source_note=r.source_note,
            result=r.result,
            created_at=r.created_at,
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Awards
# ---------------------------------------------------------------------------


class VestOut(BaseModel):
    id: uuid.UUID
    vest_date: date_type
    ordinal: int
    quantity: PlainDecimal  # scheduled units
    status: Literal["scheduled", "vested", "forfeited"]
    lot_id: uuid.UUID | None
    vest_event_id: uuid.UUID | None
    vested_gross: PlainDecimal | None
    vested_withheld: PlainDecimal | None
    vested_net: PlainDecimal | None
    vested_fmv: PlainDecimal | None

    @classmethod
    def from_model(cls, v: AwardVest) -> "VestOut":
        return cls(
            id=v.id,
            vest_date=v.vest_date,
            ordinal=v.ordinal,
            quantity=v.quantity,
            status=v.status,
            lot_id=v.lot_id,
            vest_event_id=v.vest_event_id,
            vested_gross=v.vested_gross,
            vested_withheld=v.vested_withheld,
            vested_net=v.vested_net,
            vested_fmv=v.vested_fmv,
        )


class AwardOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    symbol: str
    grant_ref: str | None
    grant_ref_withheld: bool
    granted_on: date_type
    plan: str | None
    plan_source: Literal["capture", "person"] | None = Field(
        description="Who named the award (decision 337): `capture` when the capture that "
        "recorded it did (on `created_at`), `person` when it was named or cleared through "
        "PATCH /awards/{id} (a later capture keeps it), null when it has no name."
    )
    created_at: datetime = Field(
        description="When Purser recorded the award: the capture that brought it in."
    )
    granted_quantity: PlainDecimal
    cancelled_quantity: PlainDecimal
    # The broker's reported vested baseline plus the vests Purser recorded
    # after its date (vests on or before it are counted in the baseline).
    vested_quantity: PlainDecimal
    # Units not yet vested: granted - cancelled - vested when that can be
    # known, else the scheduled units (unvested_known false). Informational,
    # never net worth.
    unvested_quantity: PlainDecimal
    unvested_known: bool
    scheduled_quantity: PlainDecimal  # units on dated vests still to come
    unscheduled_quantity: PlainDecimal | None  # unvested units with no date yet; null: unknown
    forfeited_quantity: PlainDecimal
    reported_vested_quantity: PlainDecimal | None
    reported_as_of: date_type | None
    next_vest_date: date_type | None
    next_vest_quantity: PlainDecimal | None
    due_unrecorded: int  # scheduled vests on or before today not yet recorded
    vests: list[VestOut] | None = None

    @classmethod
    def from_view(
        cls, v: award_service.AwardView, withhold: bool, with_vests: bool = False
    ) -> "AwardOut":
        a = v.award
        return cls(
            id=a.id,
            account_id=a.account_id,
            symbol=a.symbol,
            grant_ref=None if withhold else a.grant_ref,
            grant_ref_withheld=withhold,
            granted_on=a.granted_on,
            plan=a.plan,
            plan_source=_plan_source(a.plan, a.plan_set_by_person),
            created_at=a.created_at,
            granted_quantity=a.granted_quantity,
            cancelled_quantity=a.cancelled_quantity,
            vested_quantity=v.vested,
            unvested_quantity=v.unvested,
            unvested_known=v.unvested_known,
            scheduled_quantity=v.scheduled,
            unscheduled_quantity=v.unscheduled,
            forfeited_quantity=v.forfeited,
            reported_vested_quantity=a.reported_vested_quantity,
            reported_as_of=a.reported_as_of,
            next_vest_date=v.next_vest.vest_date if v.next_vest else None,
            next_vest_quantity=v.next_vest.quantity if v.next_vest else None,
            due_unrecorded=v.due_unrecorded,
            vests=[VestOut.from_model(x) for x in v.vests] if with_vests else None,
        )


class AwardsOut(BaseModel):
    awards: list[AwardOut]
    unvested: list[UnvestedOut]
    capture: FreshnessOut | None


def _awards_freshness(session: Session, account_id: uuid.UUID) -> FreshnessOut | None:
    row = session.execute(
        select(HoldingsCapture)
        .where(HoldingsCapture.account_id == account_id, HoldingsCapture.kind == "awards")
        .order_by(HoldingsCapture.as_of.desc(), HoldingsCapture.captured_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        return None
    return FreshnessOut(
        capture_id=row.id,
        as_of=row.as_of,
        captured_at=row.captured_at.isoformat(),
        completeness=row.completeness,
    )


@router.get(
    "/accounts/{account_id}/awards",
    dependencies=[
        disclose(
            # A vest's net shares times its fair market value is the basis of
            # the lot it opened, a single amount (#667).
            Emits(description=("awards[].plan",), amount=("awards[].vests[].vested_fmv",))
        )
    ],
)
@live(HOLDINGS, LEDGER)
def list_awards(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    symbol: str | None = None,
    include_vests: bool = False,
    include_zero: bool = False,
) -> AwardsOut:
    """The account's equity awards with their unvested units and next vest,
    and the unvested total per symbol (informational: never net worth)."""
    consistent_read(session)
    today = clock.ledger_today()
    try:
        account = ledger.get_account(session, account_id)
        views = award_service.award_views(session, account, today=today)
        unvested = award_service.summarize_awards(
            session, views, today=today, include_zero=include_zero
        )
        if symbol:
            ticker = service.symbol_of(symbol)
            views = [view for view in views if view.award.symbol == ticker]
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    withhold = _withhold(token)
    return AwardsOut(
        awards=[AwardOut.from_view(v, withhold, include_vests) for v in views],
        unvested=[UnvestedOut.from_summary(u) for u in unvested],
        capture=_awards_freshness(session, account_id),
    )


@router.get(
    "/awards/{award_id}",
    dependencies=[disclose(Emits(description=("plan",), amount=("vests[].vested_fmv",)))],
)
@live(HOLDINGS, LEDGER)
def get_award(award_id: uuid.UUID, token: ReadToken, session: DbSession) -> AwardOut:
    """One award with its whole vest schedule."""
    try:
        award = award_service.get_award(session, award_id)
        account = ledger.get_account(session, award.account_id)
        view = next(
            v for v in award_service.award_views(session, account) if v.award.id == award_id
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return AwardOut.from_view(view, _withhold(token), with_vests=True)


class AwardUpdate(BaseModel):
    granted_quantity: PlainDecimal | None = Field(
        default=None, gt=0, decimal_places=10, max_digits=24
    )
    cancelled_quantity: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24
    )
    note: str | None = Field(default=None, max_length=500)
    plan: str | None = Field(
        default=None,
        max_length=200,
        description="The award's name, the title of its Vesting card: the person's to set "
        "(decision 337), so a later capture keeps it. Null or blank clears it.",
    )


def _award_out(session: Session, award: Award, token: ApiToken) -> AwardOut:
    account = ledger.get_account(session, award.account_id)
    view = next(v for v in award_service.award_views(session, account) if v.award.id == award.id)
    return AwardOut.from_view(view, _withhold(token), with_vests=True)


@router.patch("/awards/{award_id}")
def update_award(
    award_id: uuid.UUID, body: AwardUpdate, token: WriteToken, session: DbSession
) -> AwardOut:
    """Correct an award's granted or cancelled units, or name it (`plan`;
    audited)."""
    try:
        award = award_service.update_award(
            session,
            award_id=award_id,
            cancelled_quantity=body.cancelled_quantity,
            granted_quantity=body.granted_quantity,
            note=body.note,
            plan=body.plan,
            plan_set="plan" in body.model_fields_set,
            token=token,
        )
        out = _award_out(session, award, token)
    except ledger.LedgerError as exc:
        raise _handle_capture(exc) from exc
    session.commit()
    return out


class VestUpdate(BaseModel):
    status: Literal["scheduled", "forfeited"]
    note: str | None = Field(default=None, max_length=500)


@router.patch("/award-vests/{vest_id}")
def update_award_vest(
    vest_id: uuid.UUID, body: VestUpdate, token: WriteToken, session: DbSession
) -> VestOut:
    """Forfeit a scheduled vest, reinstate a forfeited one, or set a vest
    that was LINKED to an existing lot back to scheduled. A vest recorded as
    an event goes back by reversing that event."""
    try:
        vest = award_service.update_vest(
            session, vest_id=vest_id, status=body.status, note=body.note, token=token
        )
        out = VestOut.from_model(vest)
    except ledger.LedgerError as exc:
        raise _handle_capture(exc) from exc
    session.commit()
    return out


class VestRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vest_date: date_type
    ordinal: int | None = Field(default=None, ge=1)
    gross_quantity: PlainDecimal = Field(gt=0, decimal_places=10, max_digits=24)
    withheld_quantity: PlainDecimal = Field(
        ge=0,
        decimal_places=10,
        max_digits=24,
        description="Required explicit units withheld for tax (zero only when known); "
        "all of them (net 0) records the vest with no "
        "shares and no lot.",
    )
    net_quantity: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24, description="Checked if given."
    )
    fmv: PlainDecimal | None = Field(
        default=None, gt=0, decimal_places=10, max_digits=24, description="Per share at vest."
    )
    lot: str | None = Field(
        default=None,
        max_length=200,
        description="Link this existing lot (id or broker reference) instead of adding shares.",
    )
    lot_ref: str | None = Field(default=None, max_length=200)
    plan: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=500)
    source_note: str | None = Field(default=None, max_length=500)
    dry_run: bool = False


class VestResultOut(BaseModel):
    award_id: uuid.UUID
    vest: VestOut | None
    lot_id: uuid.UUID | None
    event_id: uuid.UUID | None
    position_id: uuid.UUID | None
    linked: bool
    already_recorded: bool
    dry_run: bool
    gross_quantity: PlainDecimal
    withheld_quantity: PlainDecimal
    net_quantity: PlainDecimal


@router.post(
    "/awards/{award_id}/vests",
    responses={
        409: {
            "description": "`vest_conflict`: recorded differently, forfeited, or the "
            "linked lot is taken."
        }
    },
)
def record_vest(
    award_id: uuid.UUID,
    body: VestRecord,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> VestResultOut:
    """Record a vest: a `vest` event adds the net shares and opens their lot,
    or `lot` links a lot already held (no shares added). The same vest again
    with the same figures is a no-op (`already_recorded`)."""
    try:
        out = award_service.record_vest(
            session,
            award=str(award_id),
            vest_date=body.vest_date,
            ordinal=body.ordinal,
            gross_quantity=body.gross_quantity,
            withheld_quantity=body.withheld_quantity,
            net_quantity=body.net_quantity,
            fmv=body.fmv,
            lot=body.lot,
            lot_ref=body.lot_ref,
            plan=body.plan,
            note=body.note,
            source_note=body.source_note,
            token=token,
            dry_run=body.dry_run,
        )
        result = VestResultOut(
            award_id=out.award.id,
            vest=VestOut.from_model(out.vest) if out.vest is not None else None,
            lot_id=out.lot_id,
            event_id=out.event_id,
            position_id=out.position_id,
            linked=out.linked,
            already_recorded=out.already_recorded,
            dry_run=out.dry_run,
            gross_quantity=out.gross,
            withheld_quantity=out.withheld,
            net_quantity=out.net,
        )
    except ledger.LedgerError as exc:
        raise _handle_capture(exc) from exc
    if body.dry_run:
        session.rollback()
        return result
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return result


class CaptureVestIn(BaseModel):
    vest_date: date_type
    quantity: PlainDecimal = Field(gt=0, decimal_places=10, max_digits=24)
    ordinal: int | None = Field(default=None, ge=1)


class CaptureAwardIn(BaseModel):
    grant_ref: str = Field(min_length=1, max_length=200)
    symbol: str = Field(min_length=1, max_length=15)
    granted_on: date_type
    granted_quantity: PlainDecimal = Field(gt=0, decimal_places=10, max_digits=24)
    cancelled_quantity: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24
    )
    vested_quantity: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24, description="As the broker reports."
    )
    plan: str | None = Field(default=None, max_length=200)
    schedule: list[CaptureVestIn] = Field(
        default_factory=list, max_length=200, description="Vests not yet delivered."
    )


class AwardCaptureBody(BaseModel):
    as_of: date_type
    captured_at: datetime
    completeness: Literal["complete", "partial"]
    awards: list[CaptureAwardIn] = Field(min_length=1, max_length=award_service.MAX_AWARDS)
    source_note: str | None = Field(default=None, max_length=500)
    dry_run: bool = True
    expect_hash: str | None = None
    skip_conflicts: bool = False

    def capture(self, account_id: uuid.UUID) -> award_service.AwardCaptureIn:
        return award_service.AwardCaptureIn(
            account=str(account_id),
            as_of=self.as_of,
            captured_at=self.captured_at,
            completeness=self.completeness,
            source_note=self.source_note,
            awards=tuple(
                award_service.AwardIn(
                    grant_ref=a.grant_ref,
                    symbol=a.symbol,
                    granted_on=a.granted_on,
                    granted_quantity=a.granted_quantity,
                    cancelled_quantity=a.cancelled_quantity,
                    vested_quantity=a.vested_quantity,
                    plan=a.plan,
                    schedule=tuple(
                        award_service.VestIn(v.vest_date, v.quantity, v.ordinal) for v in a.schedule
                    ),
                )
                for a in self.awards
            ),
        )


class AwardPlanItemOut(BaseModel):
    kind: str
    award: int | None = None
    award_id: uuid.UUID | None = None
    vest_id: uuid.UUID | None = None
    vest_date: date_type | None = None
    quantity: PlainDecimal | None = None
    before: PlainDecimal | None = Field(
        default=None,
        description="a change's figure before it (the granted units a grant_increase "
        "replaces, the units a reschedule re-estimates, the cancelled or reported vested "
        "count it updates)",
    )
    message: str | None = None


class AwardCaptureOut(BaseModel):
    dry_run: bool
    applied: bool
    retry: bool
    repeat_of: uuid.UUID | None
    plan_hash: str
    capture_id: uuid.UUID | None
    stale: bool
    changes: list[AwardPlanItemOut]
    conflicts: list[AwardPlanItemOut]
    unchanged: int
    due_unrecorded: int
    not_in_capture: int


def _award_plan_out(
    preview: award_service.AwardPreview,
    *,
    dry_run: bool,
    applied: bool,
    retry: bool,
    capture_id: uuid.UUID | None,
    repeat_of: uuid.UUID | None,
) -> AwardCaptureOut:
    plan = preview.plan
    return AwardCaptureOut(
        dry_run=dry_run,
        applied=applied,
        retry=retry,
        repeat_of=repeat_of,
        plan_hash=preview.plan_hash,
        capture_id=capture_id,
        stale=preview.stale,
        changes=[
            AwardPlanItemOut(
                kind=c.kind,
                award=c.award,
                award_id=c.award_id,
                vest_id=c.vest_id,
                vest_date=c.vest_date,
                quantity=c.quantity,
                before=c.before,
            )
            for c in plan.changes
        ],
        conflicts=[
            AwardPlanItemOut(
                kind=c.code,
                award=c.award,
                award_id=c.award_id,
                vest_id=c.vest_id,
                message=c.message,
            )
            for c in plan.conflicts
        ],
        unchanged=plan.unchanged,
        due_unrecorded=plan.due_unrecorded,
        not_in_capture=plan.not_in_capture,
    )


@router.post(
    "/accounts/{account_id}/award-captures",
    responses={409: {"description": "`preview_stale` or `capture_conflicts` (detail.code)."}},
)
def capture_awards(
    account_id: uuid.UUID, body: AwardCaptureBody, token: WriteToken, session: DbSession
) -> AwardCaptureOut:
    """Bulk, idempotent award input: grants and their vests still to come,
    keyed by grant reference and vest date. Same dry-run / `expect_hash` /
    retry / conflict contract as lot captures. A scheduled vest a complete
    capture leaves out is a conflict (forfeit it explicitly), never a
    forfeit; one on or before `as_of` is counted as due and unrecorded."""
    capture = body.capture(account_id)
    try:
        if body.dry_run:
            preview = award_service.preview_awards(session, capture)
            session.rollback()
            return _award_plan_out(
                preview,
                dry_run=True,
                applied=False,
                retry=preview.already_applied is not None,
                capture_id=preview.already_applied.id if preview.already_applied else None,
                repeat_of=preview.repeat_of,
            )
        if not body.expect_hash:
            raise ledger.LedgerError("a commit needs expect_hash: the plan_hash of its preview")
        applied = award_service.commit_awards(
            session,
            capture,
            expect_hash=body.expect_hash,
            skip_conflicts=body.skip_conflicts,
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle_capture(exc) from exc
    session.commit()
    return _award_plan_out(
        applied.preview,
        dry_run=False,
        applied=not applied.retry,
        retry=applied.retry,
        capture_id=applied.capture.id,
        repeat_of=applied.capture.repeat_of,
    )


# ---------------------------------------------------------------------------
# Realized gains
# ---------------------------------------------------------------------------


class TermOut(BaseModel):
    disposals: int
    quantity: PlainDecimal
    proceeds: PlainDecimal  # of dispositions with both basis and proceeds
    cost_basis: PlainDecimal
    realized_gain: PlainDecimal
    unknown_basis_quantity: PlainDecimal  # counted, never valued as 0
    unknown_proceeds_quantity: PlainDecimal


class SaleGainOut(BaseModel):
    gain: PlainDecimal | None
    incomplete: bool


class RealizedGainsOut(BaseModel):
    account_id: uuid.UUID
    year: int
    symbol: str | None
    short: TermOut
    long: TermOut
    unallocated_quantity: PlainDecimal  # disposed of from outside every lot: no basis, no term
    sales: int
    last_sale_on: date_type | None
    short_sales: SaleGainOut
    long_sales: SaleGainOut
    note: str = "Informational: Purser computes no tax."


@router.get("/accounts/{account_id}/realized-gains", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, LEDGER)
def realized_gains(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    year: Annotated[int, Query(ge=1900, le=9999)],
    symbol: str | None = None,
) -> RealizedGainsOut:
    """Realized gains of the account's lot dispositions in a calendar year,
    by term (long only after the one-year anniversary)."""
    consistent_read(session)
    try:
        r = lots.realized_gains(session, account_ref=str(account_id), year=year, symbol=symbol)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return RealizedGainsOut(
        account_id=account_id,
        year=year,
        symbol=r.symbol,
        short=TermOut(**r.by_term["short"].__dict__),
        long=TermOut(**r.by_term["long"].__dict__),
        unallocated_quantity=r.unallocated_quantity,
        sales=r.sales,
        last_sale_on=r.last_sale_on,
        short_sales=SaleGainOut(**r.sale_gains["short"].__dict__),
        long_sales=SaleGainOut(**r.sale_gains["long"].__dict__),
    )
