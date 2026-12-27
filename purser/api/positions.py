"""Manually tracked holdings API: positions, their events, and prices
(issue #390, DESIGN §8, decisions 88/89).

Every route declares its scope (guardrail 4). Writes are write scope: a
position has no pending state to propose into, and a recorded quantity moves
net worth the moment it lands. Each write is audited and re-projects the
account's snapshot rows in the same transaction; net worth heals through the
watermark, kicked after the response.
"""

import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from purser import appsettings, clock, ledger, networth, transaction_identity
from purser.admin.auth import AdminToken, ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.core import holdings as holdings_core
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.holdings import awards as award_service
from purser.holdings import batch as event_batch
from purser.holdings import cash as trade_cash
from purser.holdings import prices as price_service
from purser.holdings import service
from purser.holdings.summary import percent
from purser.live.topics import CLOCK, HOLDINGS, LEDGER, SETTINGS, live
from purser.models import Position, PositionEvent, SecurityPrice, SecuritySetting

router = APIRouter(tags=["positions"])
prices_router = APIRouter(prefix="/prices", tags=["prices"])

EventKind = Literal["set_quantity", "buy", "sell", "vest", "transfer_out", "split"]
LotMethod = Literal["fifo", "lifo", "hifo"]
Acquisition = Literal[
    "buy", "rsu_vest", "plan_purchase", "espp_purchase", "transfer_in", "drip", "gift", "unknown"
]


# A symbol's type (#1211, decision 239).
Kind = Literal["security", "crypto"]


def _handle(exc: ledger.LedgerError) -> HTTPException:
    if isinstance(exc, ledger.NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, service.PositionConflict):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, service.BuyLinkConflict):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": exc.code,
                "message": str(exc),
                **({"lot_ids": [str(i) for i in exc.lot_ids]} if exc.lot_ids else {}),
                **({"day": exc.day.isoformat()} if exc.day is not None else {}),
            },
        )
    if isinstance(exc, service.LotRuleError):
        return HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail={"code": exc.code, "message": str(exc)}
        )
    if isinstance(exc, trade_cash.CashAlreadyRecorded):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "cash_already_recorded",
                "message": str(exc),
                "transaction_id": str(exc.transaction_id),
                "date": exc.date.isoformat(),
                "amount": str(exc.amount),
            },
        )
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


_CASH_CONFLICT = {
    "description": "Either an open position in that symbol exists (`detail` is a message), "
    "or the account already shows this trade's cash: `detail.code` is "
    "`cash_already_recorded` with the row's `transaction_id`, `date` and `amount`. Link it "
    "with `transaction_id` when it is this trade's cash, or pass `force_cash` when it is a "
    "different payment of the same amount. A buy that links a lot (`link_lot`) may also be "
    "refused (decision 167) with `detail.code` `lot_linked` (the lot `link_lot` names is "
    "already another buy's or a vest's), `basis_differs` (that "
    "lot's basis is not the buy's cost) or `link_not_absorbed` (no recount by the day the lot "
    "starts counting includes the buy's shares; `detail.day` is the first day they would "
    "count twice)."
}


class PositionOut(BaseModel):
    """A position as it stands today, computed from its events and the close
    in effect (newest date first; manual, then provider, then feed-implied
    only on a tie). Quantities and prices are decimal strings of up to ten
    places; a stored figure is sent at its column's ten (`"0.1234567800"`),
    and trailing zeros carry no meaning (#1211)."""

    id: uuid.UUID
    account_id: uuid.UUID
    symbol: str
    name: str | None
    opened_on: date_type
    closed_at: datetime | None
    quantity: PlainDecimal
    cost_basis: PlainDecimal | None  # total; null when unknown
    price: PlainDecimal | None  # the close in effect today; null = no price yet
    price_as_of: date_type | None
    price_source: str | None  # manual | tiingo | feed (implied from a feed snapshot)
    market_value: PlainDecimal | None  # null when there is no price: never a silent 0
    # A close, but the value does not fit an amount: check the share count
    # (recording a close cannot fix it). market_value is null then too.
    value_out_of_range: bool
    unrealized_gain: PlainDecimal | None
    gain_pct: PlainDecimal | None = None
    stale_price: bool  # the close is older than the configured staleness threshold
    events: int  # effective events (reversed ones and reversals excluded)
    # Lots (#393, decision 107). A position that tracks lots reports its
    # lots' basis as cost_basis (null while any share has none or sits
    # outside every lot), never an average.
    tracks_lots: bool = False
    open_lots: int = 0
    count_source: Literal["events", "feed"] = Field(
        default="events",
        description="Where `quantity` comes from: the position's events, or the feed's set "
        "on an account whose holdings come from the feed (decision 364).",
    )
    cost_source: str | None = Field(
        default=None,
        description="Where `cost_basis` comes from (decision 365): `lots`, `feed` or "
        "`average`; null when unknown.",
    )
    unallocated_quantity: PlainDecimal | None = None  # shares outside every lot
    basis_unknown_quantity: PlainDecimal | None = None  # shares in lots with no basis
    # The symbol's type (#1211, decision 239): a crypto holding is priced
    # only by the crypto provider (Coinbase), a security never by it.
    kind: Kind = "security"

    @classmethod
    def from_state(cls, state: service.PositionState) -> "PositionOut":
        p = state.position
        return cls(
            id=p.id,
            account_id=p.account_id,
            symbol=p.symbol,
            name=p.name,
            opened_on=p.opened_on,
            closed_at=p.closed_at,
            quantity=state.quantity,
            cost_basis=state.cost_basis,
            price=state.price.close if state.price is not None else None,
            price_as_of=state.price.price_date if state.price is not None else None,
            price_source=state.price.source if state.price is not None else None,
            market_value=state.market_value,
            value_out_of_range=state.value_out_of_range,
            unrealized_gain=state.unrealized_gain,
            gain_pct=percent(state.unrealized_gain, state.cost_basis)
            if state.unrealized_gain is not None and state.cost_basis is not None
            else None,
            stale_price=state.stale_price,
            events=state.events,
            tracks_lots=state.lots is not None,
            open_lots=state.open_lots,
            count_source="feed" if state.count_source == "feed" else "events",
            cost_source=state.cost_source,
            unallocated_quantity=state.lots.unallocated if state.lots is not None else None,
            basis_unknown_quantity=(
                state.lots.unknown_quantity if state.lots is not None else None
            ),
            kind="crypto" if state.kind == "crypto" else "security",
        )


class PositionCreate(BaseModel):
    symbol: str = Field(
        min_length=1,
        max_length=15,
        description="The ticker, e.g. `ACME`; stored upper case. Letters, digits, `.` and "
        "`-` (share classes such as `BRK.B`).",
    )
    name: str | None = Field(default=None, max_length=200)
    kind: Kind | None = Field(
        default=None,
        description="`crypto` records the symbol as a cryptocurrency (#1211): priced only "
        "by the crypto provider (Coinbase, as its USD pair: the symbol's `coinbase` ticker, "
        "else the symbol when it reads as a pair such as `BTC-USD`, else `{SYMBOL}-USD`). "
        "It sets the symbol's type for every holding of it (`PUT /prices/symbols/{symbol}`). "
        "Omitted: the symbol keeps its type (a security unless set). To hold both the ETF "
        "`BTC` and bitcoin, record bitcoin as `BTC-USD`.",
    )
    quantity: PlainDecimal | None = Field(
        default=None,
        ge=0,
        decimal_places=10,
        max_digits=24,
        description="Shares (or coins) held on `as_of`, up to 10 decimal places; records the "
        "opening `set_quantity` event. Omit to open the position empty and record its "
        "events separately.",
    )
    as_of: date_type | None = Field(
        default=None, description="The date `quantity` holds (today or earlier; default today)."
    )
    cost_basis: PlainDecimal | None = Field(
        default=None,
        ge=0,
        decimal_places=4,
        max_digits=20,
        description="Total cost basis of `quantity`, when known (for unrealized gain).",
    )
    note: str | None = Field(default=None, max_length=500)
    source_note: str | None = Field(
        default=None,
        max_length=500,
        description="Where the figure came from, e.g. `broker holdings page, 2026-10-14`.",
    )


class PositionUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    closed: bool | None = Field(
        default=None,
        description="`true` closes the position (it must hold nothing today); a closed "
        "position is read-only history. `false` reopens a closed one so an event can be "
        "corrected (reverse it, record it again, close again); refused (409) while another "
        "position in the symbol is open on the account, or a later one exists.",
    )


class LotAllocationIn(BaseModel):
    """One lot a sell or transfer_out draws on: `lot_id`, or the broker's
    `external_ref` (matched by blind index), or `unallocated: true` for
    shares outside every lot."""

    lot_id: uuid.UUID | None = None
    external_ref: str | None = Field(default=None, max_length=200)
    unallocated: bool = False
    quantity: PlainDecimal = Field(gt=0, decimal_places=10, max_digits=24)

    def item(self) -> tuple[str | None, bool, Decimal]:
        ref = str(self.lot_id) if self.lot_id is not None else self.external_ref
        return ref, self.unallocated, self.quantity


class LotOpenIn(BaseModel):
    """The lot a buy or vest opens. Basis defaults to the event's own (a
    priced buy's cost with fees; a vest's fair market value); otherwise the
    given per-share and/or total basis; otherwise unknown."""

    acquisition: Acquisition | None = None
    external_ref: str | None = Field(default=None, max_length=200)
    plan: str | None = Field(default=None, max_length=200)
    acquired_on: date_type | None = Field(
        default=None, description="Defaults to the event date; never after it."
    )
    basis_per_share: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=10, max_digits=24
    )
    cost_basis: PlainDecimal | None = Field(default=None, ge=0, decimal_places=4, max_digits=20)

    def spec(self) -> service.LotSpec:
        return service.LotSpec(
            acquisition=self.acquisition,
            external_ref=self.external_ref,
            plan=self.plan,
            acquired_on=self.acquired_on,
            basis_per_share=self.basis_per_share,
            cost_basis=self.cost_basis,
        )


class PositionEventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: EventKind = Field(
        description="`set_quantity` (the absolute share count on that date), `buy` or "
        "`sell` (a change by `quantity`), `vest` (the NET shares an award vest delivered; "
        "`price` is the fair market value per share), `transfer_out` (shares that left "
        "with no price and no cash) or `split` (every share becomes `split_numerator` / "
        "`split_denominator` shares at the start of `occurred_on`, the effective date)."
    )
    occurred_on: date_type = Field(description="Today or earlier; a future date is refused.")
    quantity: PlainDecimal | None = Field(
        default=None,
        ge=0,
        decimal_places=10,
        max_digits=24,
        description="Required for every kind but `split`, which takes a ratio instead.",
    )
    split_numerator: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000,
        description="`split` only: new shares for every `split_denominator` old ones (2 "
        "for a 2:1 forward split, 1 for a 1:10 reverse split).",
    )
    split_denominator: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000,
        description="`split` only: the old shares that become `split_numerator` new ones.",
    )
    cash_in_lieu: PlainDecimal | None = Field(
        default=None,
        gt=0,
        decimal_places=2,
        max_digits=18,
        description="`split` only: the cash the broker paid for the fractional share the "
        "split left. The fraction leaves in a `sell` recorded with the split (its proceeds "
        "are this amount) and reversed with it; `settle_on`, `transaction_id`, `force_cash`, "
        "`lot_method` and `lots` apply to that sale.",
    )
    price: PlainDecimal | None = Field(
        default=None,
        gt=0,
        decimal_places=10,
        max_digits=24,
        description="Per share, `buy`/`sell` only. A buy's price adds to the cost basis; "
        "without one the basis becomes unknown.",
    )
    fees: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=4, max_digits=20, description="`buy`/`sell` only."
    )
    cost_basis: PlainDecimal | None = Field(
        default=None,
        ge=0,
        decimal_places=4,
        max_digits=20,
        description="`set_quantity` only: the total basis after it. Omitted, a re-count of "
        "the count held just before keeps the basis, a changed count makes it unknown, and "
        "a count of 0 has a basis of 0.",
    )
    note: str | None = Field(default=None, max_length=500)
    source_note: str | None = Field(default=None, max_length=500)
    replaces: uuid.UUID | None = Field(
        default=None,
        description="A reversed event of this position, on the same date, that this one "
        "corrects. The correction takes that event's place in the day's order; without "
        "`replaces` a new event goes after every event already recorded that day.",
    )
    proceeds_to: Literal["cash", "none"] | None = Field(
        default=None,
        description="`sell` only. `cash` (the default): the net proceeds (quantity x price - "
        "fees, rounded half up to the cent) land on the account, balanced against the system "
        "account `equity.securities`, on the trade date (or `settle_on`). `none`: no cash "
        "moves, e.g. shares withheld for tax. Refused with 409 when the account already shows "
        "that cash.",
    )
    funded_from: Literal["cash", "none"] | None = Field(
        default=None,
        description="`buy` only. `cash`: the cost (quantity x price + fees, rounded half up "
        "to the cent) leaves the account's cash on the trade date (or `settle_on`). `none` "
        "(the default): the money came from outside the account, e.g. a payroll plan "
        "purchase.",
    )
    settle_on: date_type | None = Field(
        default=None,
        description="When the cash posts: by default the trade date, the day the shares "
        "leave the holdings (so net worth does not dip); a later date posts it at "
        "settlement instead. The double-count check looks from the trade to five days "
        "after `settle_on`, or after the next business day (T+1) when it is not given. A "
        "trade that links its cash (`transaction_id`) settles on that row's date, and its "
        "window comes from the trade alone (next business day + 5 days).",
    )
    transaction_id: uuid.UUID | None = Field(
        default=None,
        description="Link the trade's cash to this posted row on the account (one real leg, "
        "one category leg) instead of posting new cash: the row is re-booked to "
        "`equity.securities` through the reversal-pair correction. It must hold exactly the "
        "trade's cash (its net, to the cent, so the trade needs its `price`), dated from the "
        "trade to five days after the next business day (`settle_on` does not widen it), "
        "and no row of its correction chain may match a bill; any other row is a 422.",
    )
    force_cash: bool | None = Field(
        default=None,
        description="Post the trade's cash even though the account already shows a row of "
        "exactly that amount around the settlement date (the 409 `cash_already_recorded` "
        "names it): for a true coincidence, a different payment that is not this trade's "
        "cash. The trade's audit row records the override and the row it posted over. Not "
        "with `transaction_id`, nor on a trade that moves no cash.",
    )
    gross_quantity: PlainDecimal | None = Field(
        default=None,
        ge=0,
        decimal_places=10,
        max_digits=24,
        description="`vest` only: the gross units that vested (net `quantity` + withheld).",
    )
    withheld_quantity: PlainDecimal | None = Field(
        default=None,
        ge=0,
        decimal_places=10,
        max_digits=24,
        description="`vest` only: units withheld for tax (default 0).",
    )
    lot_method: LotMethod | None = Field(
        default=None,
        description="`sell`/`transfer_out` on a position that tracks lots: draw on its lots "
        "first in, first out (`fifo`, by acquisition date), last in (`lifo`) or highest "
        "basis per share first (`hifo`; refused while a candidate lot has no basis). A method "
        "never takes unallocated shares. Give this or `lots`. A `sell` with neither, whose "
        "shares are all in lots that day, uses the account's `lot_method`.",
    )
    lots: list[LotAllocationIn] | None = Field(
        default=None,
        max_length=500,
        description="`sell`/`transfer_out`: specific identification. The quantities add up "
        "to `quantity`; each lot gives at most what it has left after every disposal "
        "recorded so far.",
    )
    lot: LotOpenIn | None = Field(
        default=None,
        description="`buy`/`vest`: the lot it opens. A vest always opens one; a buy opens "
        "one when this is given or the position already tracks lots. On a position that "
        "tracks no lots this starts lot tracking (the answer's `lot_tracking_started`): its "
        "earlier shares then sit outside every lot, its basis becomes unknown, and later "
        "sales name lots.",
    )
    unallocated: bool | None = Field(
        default=None,
        description="`buy` only: keep its shares outside every lot on a position that tracks lots.",
    )
    link_lot: str | None = Field(
        default=None,
        max_length=200,
        description="`buy` only: this purchase IS a lot the position already holds, adopted "
        "from a capture: its lot id or the broker's lot reference. No second lot opens; the cash "
        "moves as for any buy. The lot must be live, acquired on `occurred_on` (or "
        "`lot.acquired_on`, the only `lot` field allowed with it), hold the bought shares "
        "(fewer when some were sold before the capture) and be linked by no other buy and no "
        "vest; a known basis must agree with the buy's cost per share (409 `basis_differs`), "
        "an unknown one takes it. The shares count from `occurred_on`, and the capture's "
        "recount must already include them: a buy no recount on or before the lot's first day "
        "absorbs is refused (409 `link_not_absorbed`). On the capture's own day the buy is "
        "ordered before the capture's recount.",
    )


class PositionEventOut(BaseModel):
    id: uuid.UUID
    position_id: uuid.UUID
    occurred_on: date_type
    kind: EventKind
    quantity: PlainDecimal
    price: PlainDecimal | None
    fees: PlainDecimal | None
    cost_basis: PlainDecimal | None
    reverses_id: uuid.UUID | None  # set on a reversal row
    replaces_id: uuid.UUID | None  # the reversed event this one corrects (#401)
    reversed_by: uuid.UUID | None  # the reversal that cancels this event, if any
    origin: Literal["manual", "agent", "import"]
    note: str | None
    source_note: str | None
    proceeds_to: Literal["cash", "none"] | None = None
    funded_from: Literal["cash", "none"] | None = None
    settle_on: date_type | None = None
    # The trade's cash row (posted by Purser or linked); on a reversal, the
    # row that undid it.
    transaction_id: uuid.UUID | None = None
    gross_quantity: PlainDecimal | None = None  # vest only
    withheld_quantity: PlainDecimal | None = None  # vest only
    split_numerator: int | None = None  # split only
    split_denominator: int | None = None  # split only
    in_lieu_of: uuid.UUID | None = None  # a sell that is a split's cash in lieu
    links_lot_id: uuid.UUID | None = None  # a buy that is a captured lot's purchase
    created_at: datetime

    @classmethod
    def from_model(
        cls, e: PositionEvent, reversed_by: uuid.UUID | None = None
    ) -> "PositionEventOut":
        return cls(
            id=e.id,
            position_id=e.position_id,
            occurred_on=e.occurred_on,
            kind=e.kind,
            quantity=e.quantity,
            price=e.price,
            fees=e.fees,
            cost_basis=e.cost_basis,
            reverses_id=e.reverses_id,
            replaces_id=e.replaces_id,
            reversed_by=reversed_by,
            origin=e.origin,
            note=e.note,
            source_note=e.source_note,
            proceeds_to=e.proceeds_to,
            funded_from=e.funded_from,
            settle_on=e.settle_on,
            transaction_id=e.transaction_id,
            gross_quantity=e.gross_quantity,
            withheld_quantity=e.withheld_quantity,
            split_numerator=e.split_numerator,
            split_denominator=e.split_denominator,
            in_lieu_of=e.in_lieu_of,
            links_lot_id=e.links_lot_id,
            created_at=e.created_at,
        )


class UnallocatedDisposalOut(BaseModel):
    """A sell or transfer out dated between a linked buy and its lot's
    capture day whose shares (some of them) came from no lot (decision 167):
    the lot now counts from the buy's date, but this disposal was recorded
    before the link and is not re-allocated by itself. Reverse it and record
    it again to draw on the lot."""

    event_id: uuid.UUID
    occurred_on: date_type
    unallocated_quantity: PlainDecimal


class PositionEventResult(BaseModel):
    """The event written and the position after it."""

    event: PositionEventOut
    position: PositionOut
    # The buy opened the position's first lot: lot tracking started, so its
    # earlier shares sit outside every lot and later sales name lots (#639).
    lot_tracking_started: bool = False
    # A linked buy: disposals between it and the capture day that drew on no
    # lot (decision 167).
    unallocated_before_capture: list[UnallocatedDisposalOut] = []
    # A split's cash-in-lieu sale, recorded (or reversed) with it (#624).
    cash_in_lieu: PositionEventOut | None = None


class PositionReverseRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


def _stale_days() -> int:
    return appsettings.effective().price_stale_days


def _state(session: Session, position: Position) -> service.PositionState:
    return service.position_state(session, position, stale_days=_stale_days())


class UnvestedOut(BaseModel):
    """Unvested units valued at the latest close, for information only:
    never counted in net worth, balances or holdings."""

    symbol: str
    units: PlainDecimal
    value: PlainDecimal | None
    price: PlainDecimal | None
    price_as_of: date_type | None
    next_vest_date: date_type | None
    next_vest_units: PlainDecimal | None
    next_vest_value: PlainDecimal | None
    awards: int
    unscheduled: PlainDecimal  # of the units, those with no vest date yet
    complete: bool  # false: an award's remaining units are unknown (units = its scheduled ones)

    @classmethod
    def from_summary(cls, summary: award_service.Unvested) -> "UnvestedOut":
        next_value = (
            holdings_core.valued(summary.next_vest_units, summary.price).value
            if summary.next_vest_units is not None
            else None
        )
        return cls(
            symbol=summary.symbol,
            units=summary.units,
            value=summary.value,
            price=summary.price.close if summary.price else None,
            price_as_of=summary.price.price_date if summary.price else None,
            next_vest_date=summary.next_vest_date,
            next_vest_units=summary.next_vest_units,
            next_vest_value=next_value,
            awards=summary.awards,
            unscheduled=summary.unscheduled,
            complete=summary.complete,
        )


class HoldingsSummaryLineOut(BaseModel):
    symbol: str
    name: str | None
    source: str  # feed | manual
    position_id: uuid.UUID | None
    quantity: PlainDecimal | None
    price: PlainDecimal | None
    price_as_of: date_type | None
    price_source: str | None
    market_value: PlainDecimal | None  # null: no price, adds nothing
    cost_basis: PlainDecimal | None
    unrealized_gain: PlainDecimal | None  # null when the basis or the value is unknown
    gain_pct: PlainDecimal | None
    weight_pct: PlainDecimal | None  # share of `total`, cash included
    in_transit: PlainDecimal | None  # a trade's cash not yet on the account (decision 104)
    stale_price: bool
    no_price: bool
    unpriceable: bool
    value_out_of_range: bool
    # The symbol's type (#1211): a crypto line is a coin priced by the
    # crypto provider; its quantity is in coins.
    kind: Kind = "security"
    open_lots: int | None = None
    cost_source: str | None = Field(
        default=None,
        description="Where `cost_basis` comes from (decision 365): `lots` (the lots hold "
        "every share), `feed` (the bank's figure), `average` (the running cost of holdings "
        "entered in Purser); null when unknown.",
    )


class HoldingsSummaryOut(BaseModel):
    """One brokerage account's newest holdings as a table (#595). Every
    figure is computed server-side; ``cash`` plus ``market_value`` is
    ``total``, the account's reported balance."""

    account_id: uuid.UUID
    as_of: date_type | None
    source: str
    closed: bool
    cash: PlainDecimal
    cash_weight_pct: PlainDecimal | None
    market_value: PlainDecimal
    cost_basis: PlainDecimal | None  # over the lines whose gain is known
    unrealized_gain: PlainDecimal | None
    gain_pct: PlainDecimal | None
    total: PlainDecimal
    lines: list[HoldingsSummaryLineOut]
    unvested: list[UnvestedOut] = Field(default_factory=list)


@router.get("/accounts/{account_id}/holdings/summary", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, LEDGER)
def holdings_summary(
    account_id: uuid.UUID, token: ReadToken, session: DbSession
) -> HoldingsSummaryOut:
    """The account's newest holdings set, from SimpleFIN or entered in Purser,
    with each line's unrealized gain (amount and percent) and share of the
    account, a cash line and totals. Lines are largest first. ``cost_basis``
    and ``unrealized_gain`` total only the lines whose gain is known, so a
    line without a basis never counts as all gain. Brokerage accounts only."""
    from dataclasses import asdict

    from purser.holdings import summary

    consistent_read(session)
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.type != "brokerage":
        raise HTTPException(
            422,
            f"{account.path} is a {account.type} account; holdings belong to brokerage accounts",
        )
    result = summary.summarize(session, account)
    body = asdict(result)
    body["lines"] = [HoldingsSummaryLineOut(**line) for line in body["lines"]]
    body["unvested"] = [UnvestedOut.from_summary(item) for item in result.unvested]
    return HoldingsSummaryOut(**body)


@router.get("/accounts/{account_id}/positions", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, LEDGER)
def list_positions(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    include_closed: Annotated[bool, Query()] = False,
    symbol: str | None = None,
) -> list[PositionOut]:
    """The account's positions, each valued as of today. A feed-sourced
    account lists the positions entered while its holdings were entered in Purser, if
    any; they are read-only until it is switched back to manual. A `symbol`
    that is no ticker (a feed holding named by a description) lists none:
    no position can have it."""
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.is_virtual:
        raise HTTPException(422, f"{account.path} is a category; positions belong to accounts")
    if symbol is not None:
        try:
            holdings_core.normalize_symbol(symbol)
        except ValueError:
            return []
    try:
        states = service.position_states(
            session, account, include_closed=include_closed, stale_days=_stale_days(), symbol=symbol
        )
    except ledger.LedgerError as exc:  # a value out of range (a stored close): 422
        raise _handle(exc) from exc
    return [PositionOut.from_state(s) for s in states]


@router.post("/accounts/{account_id}/positions", status_code=status.HTTP_201_CREATED)
def create_position(
    account_id: uuid.UUID,
    body: PositionCreate,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> PositionOut:
    """Open a position on a brokerage account whose holdings are tracked by
    hand (`holdings_source` `manual`; 422 otherwise). 409 while an open
    position in that symbol exists, and 409 when the new position would hold
    shares on a day a CLOSED position in the symbol held them or sold out
    (positions never overlap: start the new one after it). With `quantity`,
    it also records the opening `set_quantity` on `as_of`. With `kind`, the
    symbol's type is set first (audited `price.symbol_settings` when it
    changes)."""
    try:
        if body.kind is not None:
            price_service.set_symbol_kind(session, body.symbol, body.kind, token=token)
        if body.quantity is not None:
            recorded = service.record_position(
                session,
                account_ref=str(account_id),
                symbol=body.symbol,
                quantity=body.quantity,
                as_of=body.as_of or clock.ledger_today(),
                cost_basis=body.cost_basis,
                name=body.name,
                note=body.note,
                source_note=body.source_note,
                token=token,
                require_new=True,
            )
            position = recorded.position
        else:
            if body.cost_basis is not None:
                raise ledger.LedgerError("cost_basis needs a quantity")
            position = service.create_position(
                session,
                account_ref=str(account_id),
                symbol=body.symbol,
                name=body.name,
                opened_on=body.as_of,
                token=token,
            )
        out = PositionOut.from_state(_state(session, position))
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return out


_REOPEN_CONFLICT = {
    "description": "Reopen refused: another position in the symbol is open on the account, "
    "or a later position in it exists (a symbol's positions never overlap in time)."
}


@router.patch("/positions/{position_id}", responses={409: _REOPEN_CONFLICT})
def update_position(
    position_id: uuid.UUID, body: PositionUpdate, token: WriteToken, session: DbSession
) -> PositionOut:
    """Rename a position, close one that holds nothing today, or reopen a
    closed one (`closed: false`) to correct its events: reverse the wrong
    event, record the right one, close it again."""
    try:
        position = service.update_position(
            session,
            position_id=position_id,
            name=body.name,
            close=body.closed is True,
            reopen=body.closed is False,
            token=token,
        )
        out = PositionOut.from_state(_state(session, position))
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return out


@router.get(
    "/positions/{position_id}/events",
    dependencies=[
        disclose(
            Emits(
                description=("[].note", "[].source_note"),
                # A trade's price and fees are single amounts: with its share
                # count they give the cash row's amount away, and a split's
                # cash-in-lieu sale is priced to give it exactly (#667).
                # The shares stay: they are not money.
                amount=("[].cost_basis", "[].price", "[].fees"),
            )
        )
    ],
)
@live(HOLDINGS, LEDGER)
def list_position_events(
    position_id: uuid.UUID, token: ReadToken, session: DbSession
) -> list[PositionEventOut]:
    """Every event of the position, reversals included, newest first."""
    try:
        rows = service.list_events(session, position_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    reversed_by = {r.reverses_id: r.id for r in rows if r.reverses_id is not None}
    return [PositionEventOut.from_model(r, reversed_by.get(r.id)) for r in rows]


@router.post(
    "/positions/{position_id}/events",
    status_code=status.HTTP_201_CREATED,
    responses={409: _CASH_CONFLICT},
)
def record_position_event(
    position_id: uuid.UUID,
    body: PositionEventCreate,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> PositionEventResult:
    """Record a `set_quantity`, `buy`, `sell`, `vest`, `transfer_out` or
    `split`.

    A `split` takes `split_numerator` and `split_denominator` (2 and 1 for a
    2:1 forward split, 1 and 10 for a 1:10 reverse one): at the start of
    `occurred_on` every share held the day before becomes that ratio of
    shares (six places), each lot keeping its total basis, acquisition date
    and term. With `cash_in_lieu`, the fractional share left leaves in a
    `sell` whose proceeds are that amount (`cash_in_lieu` in the answer),
    reversed with the split. Reversing the split restores the shares, the
    lots and the cash exactly.

    On a position that tracks lots, a `sell` or `transfer_out` names the
    lots it draws on (`lot_method` or `lots`; 422 `allocation_required`
    otherwise), except a `sell` whose shares are all in lots that day, which
    draws by the account's `lot_method` (`fifo` unless changed,
    `PATCH /accounts/{id}`); a `buy` opens a lot unless `unallocated` or it links the lot
    a capture already holds (`link_lot`: a purchase a statement snapshot
    already lists is linked: unlinked, it is refused (422 `coverage`) when a
    complete capture dated later already counts its shares, and otherwise
    adds them again; decision 191), and every write is
    refused (422 with `detail.code`) that would leave a lot below zero or
    the lots holding more than the position on any day. The whole history is checked
    after it: an event that would leave the position below zero on ANY date
    (a backdated sell, say) is refused with 422 naming that date. Any event,
    a backdate or not, that would leave this position holding shares on a
    day a CLOSED position in the same symbol held them or sold out is
    refused with 409 (positions never overlap).

    A sale moves its net proceeds to the account's cash unless `proceeds_to`
    is `none`; a buy takes its cost from the cash only with `funded_from`
    `cash`. That cash is one posted system row against `equity.securities`,
    or an existing row linked with
    `transaction_id`. When the account already shows a posted one-sided row
    of exactly that amount around the settlement date, the call is refused
    with 409 naming it, so the cash is never counted twice: link that row,
    or pass `force_cash` when it is a different payment."""
    try:
        allocation = service.resolve_allocation(
            session,
            position_id,
            method=body.lot_method,
            items=[a.item() for a in body.lots] if body.lots else None,
        )
        if body.kind == "split":
            return _record_split(session, position_id, body, allocation, token, background_tasks)
        if any(
            v is not None for v in (body.split_numerator, body.split_denominator, body.cash_in_lieu)
        ):
            raise ledger.LedgerError(
                "split_numerator, split_denominator and cash_in_lieu apply to a split"
            )
        if body.quantity is None:
            raise ledger.LedgerError(f"a {body.kind} needs a quantity")
        written = service._record_event(
            session,
            position_id=position_id,
            kind=body.kind,
            occurred_on=body.occurred_on,
            quantity=body.quantity,
            price=body.price,
            fees=body.fees,
            cost_basis=body.cost_basis,
            note=body.note,
            source_note=body.source_note,
            replaces=body.replaces,
            token=token,
            proceeds_to=body.proceeds_to,
            funded_from=body.funded_from,
            settle_on=body.settle_on,
            transaction_id=transaction_identity.resolve_reference(session, body.transaction_id),
            force_cash=bool(body.force_cash),
            allocation=allocation,
            lot=body.lot.spec() if body.lot is not None else None,
            unallocated=bool(body.unallocated),
            gross_quantity=body.gross_quantity,
            withheld_quantity=body.withheld_quantity,
            link_lot=body.link_lot,
        )
        position = service.get_position(session, position_id)
        out = PositionEventResult(
            event=PositionEventOut.from_model(written.event),
            position=PositionOut.from_state(_state(session, position)),
            lot_tracking_started=written.started_lots,
            unallocated_before_capture=[
                UnallocatedDisposalOut(event_id=e, occurred_on=on, unallocated_quantity=q)
                for e, on, q in written.unallocated_before_capture
            ],
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return out


def _record_split(
    session: Session,
    position_id: uuid.UUID,
    body: PositionEventCreate,
    allocation: service.AllocationRequest | None,
    token: Any,
    background_tasks: BackgroundTasks,
) -> PositionEventResult:
    """The split branch of ``record_position_event`` (#624)."""
    others = {
        "quantity": body.quantity,
        "price": body.price,
        "fees": body.fees,
        "cost_basis": body.cost_basis,
        "proceeds_to": body.proceeds_to,
        "funded_from": body.funded_from,
        "lot": body.lot,
        "unallocated": body.unallocated,
        "gross_quantity": body.gross_quantity,
        "withheld_quantity": body.withheld_quantity,
        "link_lot": body.link_lot,
    }
    given = sorted(k for k, v in others.items() if v is not None and v is not False)
    if given:
        raise ledger.LedgerError(
            f"a split takes split_numerator, split_denominator and an optional cash_in_lieu, "
            f"not {', '.join(given)}"
        )
    if body.split_numerator is None or body.split_denominator is None:
        raise ledger.LedgerError("a split needs split_numerator and split_denominator")
    recorded = service.record_split(
        session,
        position_id=position_id,
        occurred_on=body.occurred_on,
        numerator=body.split_numerator,
        denominator=body.split_denominator,
        cash_in_lieu=body.cash_in_lieu,
        note=body.note,
        source_note=body.source_note,
        replaces=body.replaces,
        settle_on=body.settle_on,
        transaction_id=transaction_identity.resolve_reference(session, body.transaction_id),
        force_cash=bool(body.force_cash),
        allocation=allocation,
        token=token,
    )
    position = service.get_position(session, position_id)
    out = PositionEventResult(
        event=PositionEventOut.from_model(recorded.split),
        position=PositionOut.from_state(_state(session, position)),
        cash_in_lieu=(
            PositionEventOut.from_model(recorded.in_lieu) if recorded.in_lieu is not None else None
        ),
    )
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return out


@router.post("/position-events/{event_id}/reverse")
def reverse_position_event(
    event_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
    body: PositionReverseRequest | None = None,
) -> PositionEventResult:
    """Reverse an event (corrections are reversals, never edits). Refused when
    the remaining history would go below zero on some date. A trade's cash
    goes with it, through the reversal pair every posted correction uses:
    Purser's own cash row is corrected to zero, and a linked row gets its
    category back. Reversing a split reverses its cash-in-lieu sale too
    (`cash_in_lieu` in the answer); that sale is never reversed alone. The
    body (a `note`) is optional."""
    try:
        reversal = service.reverse_event(
            session, event_id=event_id, note=body.note if body else None, token=token
        )
        position = service.get_position(session, reversal.position_id)
        in_lieu = service.in_lieu_reversal(session, reversal)
        out = PositionEventResult(
            event=PositionEventOut.from_model(reversal),
            position=PositionOut.from_state(_state(session, position)),
            cash_in_lieu=PositionEventOut.from_model(in_lieu) if in_lieu is not None else None,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return out


class PositionEventBatchItem(PositionEventCreate):
    """One event of a batch: the body of `POST /positions/{id}/events`, or a
    vest of an award (`kind` `vest` with `award`)."""

    award: str | None = Field(
        default=None,
        max_length=200,
        description="`vest` only: the award it vests (its id or grant reference), recorded as "
        "`POST /awards/{id}/vests` records it: `gross_quantity`, `withheld_quantity`, `price` "
        "as the fair market value, `quantity` as the net shares when given (a check), "
        "`link_lot` to link a lot the position already holds, `lot.external_ref` and "
        "`lot.plan` for the lot it opens.",
    )
    ordinal: int | None = Field(
        default=None,
        ge=1,
        description="With `award`: which of the award's vests on that date (default 1).",
    )

    def item(self) -> event_batch.BatchItem:
        return event_batch.BatchItem(
            kind=self.kind,
            occurred_on=self.occurred_on,
            quantity=self.quantity,
            price=self.price,
            fees=self.fees,
            cost_basis=self.cost_basis,
            note=self.note,
            source_note=self.source_note,
            replaces=self.replaces,
            proceeds_to=self.proceeds_to,
            funded_from=self.funded_from,
            settle_on=self.settle_on,
            transaction_id=self.transaction_id,
            force_cash=bool(self.force_cash),
            lot_method=self.lot_method,
            lots=tuple(a.item() for a in self.lots or ()),
            lot=self.lot.spec() if self.lot is not None else None,
            unallocated=bool(self.unallocated),
            gross_quantity=self.gross_quantity,
            withheld_quantity=self.withheld_quantity,
            link_lot=self.link_lot,
            split_numerator=self.split_numerator,
            split_denominator=self.split_denominator,
            cash_in_lieu=self.cash_in_lieu,
            award=self.award,
            ordinal=self.ordinal,
        )


class PositionEventBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[PositionEventBatchItem] = Field(
        min_length=1,
        max_length=event_batch.MAX_ITEMS,
        description="Applied in date order; events of one day keep the order given.",
    )
    note: str | None = Field(
        default=None,
        max_length=500,
        description="About the batch (its audit row and capture). Part of the request: the "
        "same events with another note are another batch.",
    )
    dry_run: bool = Field(default=True, description="Preview only (the default).")
    expect_hash: str | None = Field(
        default=None, description="Commit: the `plan_hash` of the dry run being committed."
    )
    detail_offset: int | None = Field(
        default=None,
        ge=0,
        description="Return the per-item detail from this item (50 a page); omitted, none.",
    )


class BatchRefusalOut(BaseModel):
    item: int | None = Field(
        description="The item refused (its index in `events`), or the first item dated on "
        "the day a rule over the whole history breaks; null when none is dated then."
    )
    code: str
    message: str
    day: date_type | None


class BatchItemOut(BaseModel):
    item: int
    kind: str
    occurred_on: date_type
    quantity: PlainDecimal | None
    cash: Literal["posted", "linked"] | None
    transaction_id: uuid.UUID | None  # the row a trade linked
    lot: Literal["opened", "linked"] | None
    dispositions: int
    vest: Literal["recorded", "already_recorded"] | None
    event_id: uuid.UUID | None  # null on a dry run: nothing stays


class PositionEventBatchOut(BaseModel):
    dry_run: bool
    applied: bool
    retry: bool = Field(description="The exact request was committed before: its answer.")
    plan_hash: str | None
    position_id: uuid.UUID | None
    capture_id: uuid.UUID | None
    items: int
    counts: dict[str, int]
    first_date: date_type | None
    last_date: date_type | None
    cash_posted: int
    cash_linked: int
    lots_opened: int
    lots_linked: int
    dispositions: int
    vests: int
    quantity_held: PlainDecimal | None
    refused: BatchRefusalOut | None
    detail: list[BatchItemOut] = []
    detail_offset: int | None = None
    next_detail_offset: int | None = None

    @classmethod
    def from_outcome(
        cls, outcome: event_batch.Outcome, detail_offset: int | None
    ) -> "PositionEventBatchOut":
        chunk, following = event_batch.page(outcome, detail_offset)
        refusal = outcome.refusal
        return cls(
            dry_run=outcome.dry_run,
            applied=outcome.applied,
            retry=outcome.retry,
            plan_hash=outcome.plan_hash,
            position_id=outcome.position_id,
            capture_id=outcome.capture_id,
            **outcome.summary,
            quantity_held=outcome.quantity_held,
            refused=None
            if refusal is None
            else BatchRefusalOut(
                item=refusal.item, code=refusal.code, message=refusal.message, day=refusal.day
            ),
            detail=[BatchItemOut(**r.__dict__) for r in chunk],
            detail_offset=detail_offset,
            next_detail_offset=following,
        )


def _batch_error(exc: ledger.LedgerError) -> HTTPException:
    if isinstance(exc, event_batch.BatchStale):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "preview_stale", "message": str(exc), "plan_hash": exc.plan_hash},
        )
    if isinstance(exc, event_batch.BatchRefused):
        refusal = exc.refusal
        inner = (
            HTTPException(status.HTTP_409_CONFLICT, str(refusal.error))
            if isinstance(refusal.error, award_service.VestConflict)  # as POST /awards/{id}/vests
            else _handle(refusal.error)
        )
        extra: dict[str, Any] = inner.detail if isinstance(inner.detail, dict) else {}
        return HTTPException(
            inner.status_code,
            detail={
                **extra,
                "code": refusal.code,
                "message": str(exc),
                "item": refusal.item,
                "day": refusal.day.isoformat() if refusal.day else None,
            },
        )
    return _handle(exc)


@router.post(
    "/positions/{position_id}/events/batch",
    responses={
        409: {
            "description": "`preview_stale` (the position changed since the dry run; "
            "`detail.plan_hash` is the new one), or an item's 409 (`cash_already_recorded`, "
            "a buy link's code) with `detail.item`."
        },
        422: {"description": "An item or the whole history refused: `detail.item` names it."},
    },
)
def record_position_event_batch(
    position_id: uuid.UUID,
    body: PositionEventBatch,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> PositionEventBatchOut:
    """Record up to 500 events of one position all or nothing (#909, decision
    368), on an account whose holdings are entered in Purser.

    Items are applied in date order (events of one day in the order given),
    each as `POST /positions/{id}/events` records it, its cash and the
    double-count check included, and the rules over the whole history (never
    below zero, the lots, buy links, positions never overlapping) are checked
    once, after the last item, so history can be loaded behind a lot capture
    (#908). An item with `award` records a vest of that award.

    A dry run (the default) writes nothing: it answers the counts, the first
    refusal (`refused`, naming the item) and `plan_hash`. Commit with
    `dry_run: false` and `expect_hash`: a position changed since is 409
    `preview_stale`, and any refusal writes nothing (422 or 409 with
    `detail.item`). The exact request again (the same events and `note`) is a
    no-op answered with the first commit (`retry`), even after its events
    were reversed; send another `note` to record them again. Per-item detail
    comes with `detail_offset`, 50 a page."""
    try:
        outcome = event_batch.record(
            session,
            event_batch.BatchIn(
                items=tuple(item.item() for item in body.events),
                position_id=position_id,
                note=body.note,
            ),
            dry_run=body.dry_run,
            expect_hash=body.expect_hash,
            token=token,
        )
        out = PositionEventBatchOut.from_outcome(outcome, body.detail_offset)
    except ledger.LedgerError as exc:
        raise _batch_error(exc) from exc
    if outcome.applied:
        session.commit()
        background_tasks.add_task(networth.consume_watermark)
    else:
        session.rollback()
    return out


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


class PriceOut(BaseModel):
    symbol: str
    date: date_type
    close: PlainDecimal
    source: str  # manual | tiingo
    fetched_at: datetime

    @classmethod
    def from_model(cls, p: SecurityPrice) -> "PriceOut":
        return cls(
            symbol=p.symbol,
            date=p.price_date,
            close=p.close,
            source=p.source,
            fetched_at=p.fetched_at,
        )


class PriceCreate(BaseModel):
    symbol: str = Field(min_length=1, max_length=15)
    date: date_type = Field(description="The close's date: today or earlier.")
    close: PlainDecimal = Field(gt=0, decimal_places=10, max_digits=24)


class PriceRecordedOut(BaseModel):
    symbol: str
    date: date_type
    close: PlainDecimal
    previous: PlainDecimal | None  # the manual close of that date it replaced
    accounts_reprojected: int
    # Accounts holding the symbol in a feed row the feed values at 0, valued
    # from the close from that date on (decision 92).
    feed_accounts_revalued: int = 0


class SymbolPriceOut(BaseModel):
    symbol: str
    close: PlainDecimal | None
    price_as_of: date_type | None
    source: str | None
    stale: bool  # older than stale_days, or no close at all
    # A crypto symbol is priced only by the crypto provider (#1211): with
    # crypto prices off it has no close unless one is entered by hand.
    kind: Kind = "security"


class FetchFailureOut(BaseModel):
    at: datetime
    symbol: str | None
    status: int | None
    # What went wrong, e.g. `not found`, `refused`, `1 close(s) out of range
    # dropped`, or the transport failure's class name; never request data.
    reason: str | None = None


class BenchmarkPriceOut(BaseModel):
    symbol: str
    price_as_of: date_type | None
    price_only: bool


class ClassBenchmarkPriceOut(BaseModel):
    """One class ETF of the blended benchmark (#1347, decision 374): its
    newest provider close (null until fetched), whether it is a price-only
    index, and whether a stored target weights its class (``in_use``: the
    price job fetches it then)."""

    asset_class: str = Field(alias="class")
    symbol: str
    price_as_of: date_type | None
    price_only: bool
    in_use: bool

    model_config = ConfigDict(populate_by_name=True)


class PriceStatusOut(BaseModel):
    provider: str
    fallback_provider: str = "none"  # asked for what the provider cannot answer (#686)
    crypto_provider: str = "none"  # prices the symbols typed crypto: none | coinbase (#1211)
    stale_days: int
    last_fetched_at: datetime | None  # newest provider close stored
    last_run_at: datetime | None = None  # the daily job's (or a fetch-now's) last run
    # The daily job's next run; null in a process that runs no scheduler
    # (PURSER_DISABLE_SCHEDULER, the API of a split serve/worker, #814).
    next_run_at: datetime | None = None
    # Every symbol an open manual position holds, and every symbol a feed
    # row is valued from a stored close (decision 92).
    symbols: list[SymbolPriceOut]
    # The configured benchmarks (#1344): each one's newest provider close
    # (null until the price job fetched it) and whether it is a price-only
    # index.
    benchmarks: list[BenchmarkPriceOut] = []
    # The blended benchmark's class ETFs (#1347), in class order.
    class_benchmarks: list[ClassBenchmarkPriceOut] = []
    last_failure: FetchFailureOut | None


class FetchFailedOut(BaseModel):
    symbol: str
    status: int | None
    reason: str | None = None  # as in FetchFailureOut


class StaleOut(BaseModel):
    symbol: str
    price_as_of: str | None


class FetchOut(BaseModel):
    provider: str
    # Why the securities provider was not asked; null when no stock or fund
    # needs a price (only coins, or nothing held).
    skipped: str | None
    fallback: str = "none"  # the fallback provider (#686)
    fallback_skipped: str | None = None  # why the selected fallback was not asked
    crypto_provider: str = "none"  # the crypto provider (#1211)
    # Why the crypto symbols were not asked, when there are any (e.g. crypto
    # prices are off).
    crypto_skipped: str | None = None
    symbols: int
    fetched: int  # closes stored
    failed: list[FetchFailedOut]
    accounts_projected: int
    accounts_failed: int
    stale: list[StaleOut]
    # Tickers only zero-valued feed rows need that the provider does not
    # know (#680): record their closes by hand; never a failure.
    not_covered: list[str] = []


@prices_router.get("", dependencies=[disclose(NOTHING)])
@live(HOLDINGS)
def list_prices(
    token: ReadToken,
    session: DbSession,
    symbol: Annotated[str, Query(min_length=1, max_length=15)],
    start: Annotated[date_type | None, Query()] = None,
    end: Annotated[date_type | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[PriceOut]:
    """Stored closes of one symbol (manual and provider), newest first.
    Feed-implied prices are computed on read and never stored, so they are
    not listed here."""
    try:
        rows = price_service.list_prices(session, symbol=symbol, start=start, end=end, limit=limit)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return [PriceOut.from_model(p) for p in rows]


@prices_router.post("")
def record_price(
    body: PriceCreate,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> PriceRecordedOut:
    """Record a symbol's close on a date by hand (replaces the manual close of
    that date, if any). It wins over a provider's close of the SAME date; a
    newer close of any source still supersedes it."""
    try:
        recorded = price_service.record_price(
            session, symbol=body.symbol, price_date=body.date, close=body.close, token=token
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return PriceRecordedOut(
        symbol=recorded.symbol,
        date=recorded.price_date,
        close=recorded.close,
        previous=recorded.previous,
        accounts_reprojected=recorded.accounts,
        feed_accounts_revalued=recorded.feed_accounts,
    )


@prices_router.get("/status", dependencies=[disclose(NOTHING)])
@live(HOLDINGS, SETTINGS, CLOCK)
def price_status(token: ReadToken, session: DbSession) -> PriceStatusOut:
    """The configured provider, the newest provider fetch, each open
    position's close in effect today, and the last fetch failure."""
    report = price_service.status(session, today=clock.ledger_today())
    failure = report["last_failure"]
    return PriceStatusOut(
        provider=report["provider"],
        fallback_provider=report["fallback_provider"],
        crypto_provider=report["crypto_provider"],
        stale_days=report["stale_days"],
        last_fetched_at=report["last_fetched_at"],
        last_run_at=report["last_run_at"],
        next_run_at=report["next_run_at"],
        symbols=[
            SymbolPriceOut(
                symbol=s.symbol,
                close=s.close,
                price_as_of=s.price_as_of,
                source=s.source,
                stale=s.stale,
                kind="crypto" if s.kind == "crypto" else "security",
            )
            for s in report["symbols"]
        ],
        benchmarks=[BenchmarkPriceOut(**b) for b in report["benchmarks"]],
        class_benchmarks=[ClassBenchmarkPriceOut(**b) for b in report["class_benchmarks"]],
        last_failure=FetchFailureOut(**failure) if failure is not None else None,
    )


class PriceTestIn(BaseModel):
    """A provider key test (#682). Both fields are optional: absent, the
    configured provider and the stored key are tested. The key is used for
    this one request and never stored, logged or echoed. `coinbase` (the
    crypto provider, #1211) takes no key: it is asked for `BTC-USD`."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["tiingo", "eodhd", "twelvedata", "coinbase"] | None = None
    api_key: str | None = None


class PriceTestOut(BaseModel):
    ok: bool
    provider: str
    status: int | None = None  # the provider's HTTP status, when it answered
    # A fixed phrase (e.g. `refused`, `not found`, `no API key is set`, or
    # a transport failure's class name); never request data.
    reason: str | None = None


@prices_router.post("/test")
def probe_price_provider(body: PriceTestIn, token: AdminToken) -> PriceTestOut:
    """Test a price provider key (admin): ask the provider for a few recent
    closes of one well-known symbol. Stores nothing."""
    from purser.api.config import _check_price_api_key

    _check_price_api_key(body.api_key)
    result = price_service.probe_provider(body.provider, body.api_key or None)
    return PriceTestOut(
        ok=result.ok, provider=result.provider, status=result.status, reason=result.reason
    )


class SymbolSettingIn(BaseModel):
    """One symbol's price settings (#686). ``aliases`` maps a provider to
    the symbol's ticker there (e.g. ``{"eodhd": "VOD.LSE"}``,
    ``{"coinbase": "BTC-USD"}``); an empty alias clears it. All at their
    defaults remove the setting."""

    model_config = ConfigDict(extra="forbid")

    skip_providers: bool = False
    aliases: dict[Literal["tiingo", "eodhd", "twelvedata", "coinbase"], str] = Field(
        default_factory=dict,
        description="The symbol's ticker per provider. `coinbase` is the Coinbase pair of a "
        "crypto symbol and must be a USD pair (`BTC-USD`): a symbol recorded as `BITCOIN` "
        "needs it; `BAT` is asked as `BAT-USD` without one.",
    )
    kind: Kind | None = Field(
        default=None,
        description="The symbol's type (#1211): `security` (the default) or `crypto`. A "
        "crypto symbol is priced only by the crypto provider, a security never by it. "
        "Omitted: the stored type is kept. A crypto symbol with no `coinbase` ticker must "
        "read as a USD pair itself (`BTC-USD`) or be a bare coin (`BAT`, asked as "
        "`BAT-USD`); another quote currency is refused.",
    )


class SymbolSettingOut(BaseModel):
    symbol: str
    # Never sent to a provider: its closes are entered by hand.
    skip_providers: bool
    aliases: dict[str, str]  # provider -> the symbol's ticker there
    kind: Kind = "security"  # security | crypto (#1211)


@prices_router.get("/symbols", dependencies=[disclose(NOTHING)])
@live(HOLDINGS)
def list_symbol_settings(token: ReadToken, session: DbSession) -> list[SymbolSettingOut]:
    """Every symbol with price settings: aliases, and whether the providers are skipped (#686)."""
    rows = price_service.symbol_settings(session)
    return [_setting_out(r) for _s, r in sorted(rows.items())]


def _setting_out(row: SecuritySetting) -> SymbolSettingOut:
    return SymbolSettingOut(
        symbol=row.symbol,
        skip_providers=row.price_by_hand,
        aliases=dict(row.aliases or {}),
        kind="crypto" if row.kind == "crypto" else "security",
    )


@prices_router.put("/symbols/{symbol}")
def put_symbol_settings(
    symbol: Annotated[str, Path(min_length=1, max_length=15)],
    body: SymbolSettingIn,
    token: WriteToken,
    session: DbSession,
) -> SymbolSettingOut:
    """Set one symbol's price settings (#686): its ticker per provider,
    whether the providers are skipped for it (its closes are entered by hand),
    and its type (#1211: `security` or `crypto`, kept when omitted). An
    existing symbol can be made crypto, its events and history unchanged.
    Changing a provider's alias makes the provider ask the corrected ticker
    again; changing the type makes the symbol's new provider ask for all its
    dates. Settings at their defaults remove the row."""
    try:
        row = price_service.set_symbol_settings(
            session,
            symbol=symbol,
            skip_providers=body.skip_providers,
            aliases={str(k): v for k, v in body.aliases.items()},
            kind=body.kind,
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if row is None:
        return SymbolSettingOut(symbol=service.symbol_of(symbol), skip_providers=False, aliases={})
    return _setting_out(row)


@prices_router.delete("/symbols/{symbol}")
def delete_symbol_settings(
    symbol: Annotated[str, Path(min_length=1, max_length=15)],
    token: WriteToken,
    session: DbSession,
) -> SymbolSettingOut:
    """Remove one symbol's price settings (#686): back to the provider's own
    spelling, a security (#1211), and asked of the provider again."""
    try:
        price_service.set_symbol_settings(
            session,
            symbol=symbol,
            skip_providers=False,
            aliases={},
            kind="security",
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return SymbolSettingOut(symbol=service.symbol_of(symbol), skip_providers=False, aliases={})


class ProviderClosesDroppedOut(BaseModel):
    symbol: str
    dropped: int  # provider closes deleted
    first: date_type | None  # the first and last date dropped
    last: date_type | None
    accounts_reprojected: int
    feed_accounts_revalued: int
    # Priced by hand: the providers are not asked again. Otherwise the next
    # fetch asks for the symbol again.
    skip_providers: bool


@prices_router.delete("/symbols/{symbol}/provider-closes")
def drop_provider_closes(
    symbol: Annotated[str, Path(min_length=1, max_length=15)],
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> ProviderClosesDroppedOut:
    """Delete every close the price providers stored for one symbol (#1017),
    say a listed security's closes for a holding priced by hand that shares
    its ticker. Closes recorded by hand stay, and the holding is valued from
    them again. What the providers answered is forgotten too: set
    `skip_providers` on the symbol first, or the next fetch asks for it
    again."""
    try:
        dropped = price_service.drop_provider_closes(session, symbol=symbol, token=token)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return ProviderClosesDroppedOut(
        symbol=dropped.symbol,
        dropped=dropped.dropped,
        first=dropped.first,
        last=dropped.last,
        accounts_reprojected=dropped.accounts,
        feed_accounts_revalued=dropped.feed_accounts,
        skip_providers=dropped.skip_providers,
    )


@prices_router.post("/fetch")
def fetch_prices(token: AdminToken, background_tasks: BackgroundTasks) -> FetchOut:
    """Fetch now: the daily price job's body, on demand (admin). Fetches new
    closes from the configured provider, re-projects every account with
    positions, and reports staleness."""
    result = price_service.run_fetch(actor_token_id=token.id)
    background_tasks.add_task(networth.consume_watermark)
    return FetchOut(
        provider=result.provider,
        skipped=result.skipped,
        fallback=result.fallback,
        fallback_skipped=result.fallback_skipped,
        crypto_provider=result.crypto_provider,
        crypto_skipped=result.crypto_skipped,
        symbols=result.symbols,
        fetched=result.fetched,
        failed=[FetchFailedOut(**f) for f in result.failed],
        accounts_projected=result.accounts_projected,
        accounts_failed=result.accounts_failed,
        stale=[StaleOut(**s) for s in result.stale],
        not_covered=result.not_covered,
    )
