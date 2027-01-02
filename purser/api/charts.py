"""Chart reads over REST (#1333, DESIGN §2 "Chart reads").

One read per chart, returning everything the chart shows already computed
(points, markers, alerts, tile values, the windows on offer and the footnote
facts), so the web app and every native client show the same figures and
insights and decide only how to draw them. The calculations live in
``purser.charts`` on top of the existing ones; ``/balance/history``,
``/forecast`` and the MCP tools are unchanged.
"""

import uuid
from datetime import date as date_type
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field

from purser import charts, ledger
from purser.admin.auth import ReadToken
from purser.api.accounts import ChartRange
from purser.api.budgets import Kind, Period, State, _read_ref
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.api.posting_accounts import PostingAccountsQuery
from purser.api.schedules import (
    RETIRED_RANGE,
    SCHEDULES_ENDING_DESCRIPTION,
    ForecastEventOut,
    ScheduleEndingOut,
    forecast_event_out,
)
from purser.api.spending import BalanceAdjustmentsOut, SpendingTagQuery, spending_tag
from purser.api.tags import TagBrief
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.feed.sync_window import ForecastUpdating, start_forecast_snapshot
from purser.live.topics import BUDGETS, FINANCE, LEDGER, SCHEDULES, live
from purser.schedules import FORECAST_MAX_DAYS

router = APIRouter(tags=["charts"])


class ChartDateValue(BaseModel):
    date: date_type
    value: PlainDecimal


# ---------------------------------------------------------------------------
# Account balance and forecast
# ---------------------------------------------------------------------------


class BalanceChartPointOut(BaseModel):
    date: date_type
    value: PlainDecimal = Field(description="The plotted value: what is owed on a card or loan.")
    forecast: bool = Field(description="A forecast day (drawn dashed); false for history and Today")
    put_in: PlainDecimal | None = Field(
        default=None,
        description=(
            "A brokerage account's history and Today: the starting value plus money added "
            "(the window's first value and every deposit less withdrawal since, #1344); null "
            "on other accounts, forecast days and days before its first value"
        ),
    )
    gain: PlainDecimal | None = Field(
        default=None,
        description="Where `put_in` is given: the value less it, the gain that day",
    )
    low: PlainDecimal | None = Field(default=None, description=RETIRED_RANGE)
    high: PlainDecimal | None = Field(default=None, description=RETIRED_RANGE)
    scheduled: int | None = Field(
        default=None, description="Forecast days: how many scheduled transactions land that day"
    )
    events: list[ForecastEventOut] | None = Field(
        default=None,
        description="Forecast days: the day's events as /forecast sends them (ledger sign)",
    )


MarkerKind = Literal["lowest", "most_owed", "today", "minimum_balance", "scheduled"]


class BalanceChartMarkerOut(BaseModel):
    kind: MarkerKind = Field(
        description=(
            "lowest (most_owed on a card or loan): the plot's extreme, earliest on a tie; "
            "today: where history ends and the forecast begins (only with a forecast); "
            "minimum_balance: a reference line at `value`; scheduled: a "
            "forecast day with `count` scheduled transactions"
        )
    )
    date: date_type | None = None
    value: PlainDecimal | None = None
    index: int | None = Field(default=None, description="The marked point's index in `points`")
    forecast: bool | None = None
    count: int | None = None


class BalanceChartAlertOut(BaseModel):
    kind: Literal["below_zero", "below_minimum", "over_limit"]
    date: date_type = Field(
        description=(
            "Today when the opening balance is already past the line (`opening`), else the "
            "first forecast day the point forecast is"
        )
    )
    value: PlainDecimal = Field(description="The plotted value that day (the opening balance)")
    threshold: PlainDecimal | None = Field(
        description=(
            "Zero or the minimum balance; null on over_limit, whose threshold is the read's "
            "credit_limit (withheld with amounts)"
        )
    )
    opening: bool = Field(
        description=(
            "Today's opening balance (the live balance, before what is due today) is already "
            "past the line: 'below zero now'. /forecast reports the floor's case as "
            "opening_shortfall"
        )
    )


class BalanceChartLowestOut(ChartDateValue):
    forecast: bool
    below_minimum: PlainDecimal | None = Field(
        description="How far the lowest point is under the minimum balance; null when not under"
    )
    over_limit: PlainDecimal | None = Field(
        description="How far the most owed is over the credit limit; null when not over"
    )


class BalanceChartTilesOut(BaseModel):
    change: PlainDecimal | None = Field(
        description="The history window's change (as owed on a card or loan); null without history"
    )
    change_pct: PlainDecimal | None = Field(
        description="Its percent of the opening value; null at a zero opening or from 1,000%"
    )
    opening: ChartDateValue | None = Field(description="The window's first history point")
    current: PlainDecimal | None = Field(description="The history's value today")
    lowest: BalanceChartLowestOut | None
    at_end: ChartDateValue | None = Field(
        description="The forecast's last day, when the forecast moves the balance at all"
    )
    gain: PlainDecimal | None = Field(
        default=None,
        description=(
            "A brokerage account: the gain over the window, today's value less the starting "
            "value plus money added (the gap between the two lines); null on other accounts"
        ),
    )


class BalanceChartFootnoteOut(BaseModel):
    scheduled_count: int = Field(description="Active schedules on the account")
    flat: bool = Field(description="No schedules and no events: the forecast is flat")
    banded: bool = Field(
        default=False,
        description=(
            "Retired, always false: the forecast has no estimate range. "
            "Kept for apps up to 2027.1.0"
        ),
    )
    suggestions_open: int
    matches_pending: int
    could_dip: ChartDateValue | None = Field(default=None, description=RETIRED_RANGE)


class BalanceChartOut(BaseModel):
    """Everything the account Balance chart shows (#1333)."""

    account_id: uuid.UUID
    currency: str
    owed: bool = Field(description="A card or loan: values are what is owed")
    today: date_type
    history: ChartRange | None = Field(
        description="The window answered (a window the history does not cover answers as all)"
    )
    forecast: int | None = Field(description="Days ahead answered; null: no forecast")
    method: str | None = Field(description="postings, or postings+holdings (cash and holdings)")
    first_activity: date_type | None = Field(description="Null: the account has no history yet")
    ranges: list[ChartRange] = Field(description="The history windows the account covers")
    credit_limit: PlainDecimal | None = Field(
        default=None,
        description="A card's limit, a reference line (what is owed); withheld with amounts",
    )
    points: list[BalanceChartPointOut]
    markers: list[BalanceChartMarkerOut]
    alerts: list[BalanceChartAlertOut]
    tiles: BalanceChartTilesOut
    footnote: BalanceChartFootnoteOut | None = Field(description="With a forecast only")
    schedules_ending: list[ScheduleEndingOut] = Field(
        default=[], description=SCHEDULES_ENDING_DESCRIPTION
    )


_BALANCE_EMITS = Emits(
    payee=True,
    narrative=True,
    description=(
        "points[].events[].label",
        "points[].events[].certainty.amount.note",
        "points[].events[].certainty.date.note",
        "schedules_ending[].name",
    ),
    amount=(
        # The card's limit, as every account read withholds it, and the
        # distance over it, which would give it away.
        "credit_limit",
        "tiles.lowest.over_limit",
        "points[].events[].amount",
        "points[].events[].certainty.amount.value",
        "points[].events[].certainty.amount.evidence_value",
        "points[].events[].certainty.amount_source",
        "points[].events[].certainty.original.amount",
        "points[].events[].certainty.actual.amount",
        "points[].events[].certainty.actual.variance.amount",
    ),
)


@router.get(
    "/accounts/{account_id}/charts/balance",
    responses={503: {"description": "The forecast is updating after a bank sync."}},
    dependencies=[disclose(_BALANCE_EMITS)],
)
@live(*FINANCE)
def balance_chart(
    account_id: uuid.UUID,
    request: Request,
    token: ReadToken,
    session: DbSession,
    history: Annotated[
        ChartRange | Literal["off"],
        Query(description="the history window ending today, or off for the forecast alone"),
    ] = "1y",
    forecast: Annotated[
        int | None,
        Query(ge=1, le=FORECAST_MAX_DAYS, description="days ahead; omit for no forecast"),
    ] = None,
) -> BalanceChartOut:
    """The account Balance chart in one read: history and forecast in one
    committed snapshot, the lowest point (or most owed), the markers, the
    first day the forecast goes below zero, below the minimum balance or
    over the credit limit, the tile values and the footnote facts. A card or
    loan charts what is owed. A closed account has no forecast."""
    if history == "off" and forecast is None:
        raise HTTPException(422, "ask for a history window, a forecast, or both")
    try:
        if forecast is not None:
            start_forecast_snapshot(session)
        else:
            consistent_read(session)
    except ForecastUpdating as exc:
        raise HTTPException(
            503,
            {"code": "forecast_updating", "message": str(exc)},
            headers={"Retry-After": "2"},
        ) from exc
    try:
        account = ledger.get_account(session, account_id)
    except ledger.NotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    if account.is_virtual:
        raise HTTPException(422, f"{account.path} is a category; balances apply to real accounts")
    try:
        out = charts.balance_chart(
            session,
            account,
            history=None if history == "off" else history,
            forecast_days=forecast,
        )
    except ledger.LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    for point in out["points"]:
        if "events" in point:
            point["events"] = [forecast_event_out(e) for e in point["events"]]
    out["schedules_ending"] = [ScheduleEndingOut.model_validate(e) for e in out["schedules_ending"]]
    disclosure = getattr(request.state, "disclosure", None)
    if disclosure is not None and "amount" in disclosure.requested:
        # An over-limit alert belongs to the withheld limit: its day and the
        # owed amounts beside it would bound the limit.
        out["alerts"] = [a for a in out["alerts"] if a["kind"] != "over_limit"]
    return BalanceChartOut(**out)


# ---------------------------------------------------------------------------
# Net worth
# ---------------------------------------------------------------------------


class NetWorthChartTilesOut(BaseModel):
    net_worth: PlainDecimal = Field(description="Today's net worth, as GET /networth")
    assets: PlainDecimal
    liabilities: PlainDecimal = Field(description="Signed as net worth adds it: negative, owed")
    change: PlainDecimal = Field(description="The window's change")
    change_pct: PlainDecimal | None = Field(
        description="Null at zero opening or from 1,000% either way"
    )


class NetWorthChartOut(BaseModel):
    """Everything the Overview's Net worth chart shows (#1333)."""

    today: date_type
    range: ChartRange = Field(description="The window answered")
    ranges: list[ChartRange] = Field(description="The windows the history covers; empty: none")
    history_start: date_type | None = Field(description="The ledger's first day; null: no history")
    start: date_type
    end: date_type
    points: list[ChartDateValue]
    tiles: NetWorthChartTilesOut


@router.get("/charts/net-worth", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def net_worth_chart(
    token: ReadToken,
    session: DbSession,
    range_: Annotated[
        ChartRange | None,
        Query(alias="range", description="default 1y when history covers it, else all"),
    ] = None,
) -> NetWorthChartOut:
    """The Net worth chart in one read: today's net worth, assets and
    liabilities, the sampled history (as /networth/history) and its change."""
    consistent_read(session)
    return NetWorthChartOut(**charts.net_worth_chart(session, range_))


# ---------------------------------------------------------------------------
# Spending by category
# ---------------------------------------------------------------------------


class SpendingChartBarOut(BaseModel):
    key: str = Field(description="The top-level category path")
    name: str
    has_children: bool
    total: PlainDecimal
    share_pct: int | None = Field(
        description="Whole percent of the total, half up; null when the total is not positive"
    )
    transaction_count: int
    previous: PlainDecimal | None = Field(
        description="With previous_start/previous_end: the earlier total; null when unknown"
    )
    change: PlainDecimal | None = Field(description="total less previous")


class SpendingChartRestOut(BaseModel):
    total: PlainDecimal
    share_pct: int | None


class SpendingChartPreviousOut(BaseModel):
    spending: PlainDecimal
    income: PlainDecimal
    left_over: PlainDecimal
    spending_change: PlainDecimal
    income_change: PlainDecimal
    left_over_change: PlainDecimal


class SpendingChartTilesOut(BaseModel):
    spending: PlainDecimal
    income: PlainDecimal = Field(description="Money received (positive)")
    left_over: PlainDecimal = Field(description="income less spending")
    left_over_pct: int | None = Field(
        description="left_over as a whole percent of income; null unless both are positive"
    )
    previous: SpendingChartPreviousOut | None


class SpendingChartOut(BaseModel):
    """Everything the spending-by-category chart shows (#1333)."""

    tag: TagBrief | None = Field(description="The tag every figure is limited to, when one is")
    start: date_type
    end: date_type
    previous_start: date_type | None
    previous_end: date_type | None
    total: PlainDecimal
    group_count: int = Field(description="Categories with spending, before `limit`")
    bars: list[SpendingChartBarOut] = Field(description="The largest categories first")
    everything_else: SpendingChartRestOut | None = Field(
        description="The categories past `limit`, as one bar; null when none or zero"
    )
    tiles: SpendingChartTilesOut
    balance_adjustments: BalanceAdjustmentsOut | None


@router.get("/charts/spending", dependencies=[disclose(NOTHING)])
@live(LEDGER, SCHEDULES, BUDGETS)
def spending_chart(
    token: ReadToken,
    session: DbSession,
    account_filters: PostingAccountsQuery,
    start: Annotated[date_type, Query(description="First day counted.")],
    end: Annotated[date_type, Query(description="Last day counted.")],
    limit: Annotated[int, Query(ge=1, le=ledger.SPENDING_GROUPS_MAX)] = 5,
    previous_start: Annotated[
        date_type | None, Query(description="With previous_end: the period each change is from.")
    ] = None,
    previous_end: Annotated[date_type | None, Query()] = None,
    tag: SpendingTagQuery = None,
) -> SpendingChartOut:
    """Spending by top-level category for a period in one read: the
    largest categories as bars with their shares, everything else as one
    bar, income and what is left over, and each change from the previous
    period when one is given. With `tag` all of it is that tag's report."""
    if end < start:
        raise HTTPException(422, "end must be >= start")
    if (previous_start is None) != (previous_end is None):
        raise HTTPException(422, "previous_start and previous_end go together")
    previous = (
        (previous_start, previous_end)
        if previous_start is not None and previous_end is not None
        else None
    )
    if previous is not None and previous[1] < previous[0]:
        raise HTTPException(422, "previous_end must be >= previous_start")
    consistent_read(session)
    wanted = spending_tag(session, tag)
    return SpendingChartOut(
        tag=TagBrief.of_one(wanted),
        **charts.spending_chart(
            session,
            start=start,
            end=end,
            limit=limit,
            previous=previous,
            account_filters=account_filters,
            tag_id=wanted.id if wanted is not None else None,
        ),
    )


# ---------------------------------------------------------------------------
# Budget against actual
# ---------------------------------------------------------------------------


class BudgetChartBarOut(BaseModel):
    category: str
    name: str = Field(
        description="The category's name, after as many of its parents' names as it "
        "needs to be unlike every other bar's: 'Auto \u203a Insurance'"
    )
    kind: Kind
    period: Period
    budget: PlainDecimal
    actual: PlainDecimal
    variance: PlainDecimal
    scheduled_remaining: PlainDecimal | None
    expected_to_date: PlainDecimal | None = Field(
        description="Paced periods: where spending would be at an even pace"
    )
    state: State


class BudgetChartGroupOut(BaseModel):
    kind: Literal["expense", "income", "yearly"]
    label: str
    bars: list[BudgetChartBarOut]


class BudgetChartCountsOut(BaseModel):
    bars: int
    over: int = Field(description="Expense bars over budget")
    projected_over: int


class BudgetChartLegendOut(BaseModel):
    scheduled: bool = Field(description="A bar has scheduled bills still to come")
    paced: bool = Field(description="A bar has an even-pace tick")


class BudgetChartOut(BaseModel):
    """Everything the budget-against-actual chart shows (#1333)."""

    budget_id: uuid.UUID
    view: Literal["month", "year", "range"]
    period: str | None
    start: date_type
    end: date_type
    paced: bool
    groups: list[BudgetChartGroupOut] = Field(description="Only groups with bars")
    counts: BudgetChartCountsOut
    legend: BudgetChartLegendOut


# The line amounts budget status withholds (budgets.LINE_AMOUNTS); `actual`
# is an aggregate there and here.
_BUDGET_KEYS = ("budget", "variance", "scheduled_remaining", "expected_to_date")
_BUDGET_EMITS = Emits(amount=tuple(f"groups[].bars[].{key}" for key in _BUDGET_KEYS))


@router.get("/budgets/{budget_id}/charts/actual", dependencies=[disclose(_BUDGET_EMITS)])
@live(BUDGETS, LEDGER, SCHEDULES)
def budget_chart(
    budget_id: Annotated[str, Path(description="A budget id, or active")],
    token: ReadToken,
    session: DbSession,
    period: Annotated[
        str | None, Query(description="YYYY-MM (default the current ledger month) or YYYY.")
    ] = None,
    start: Annotated[date_type | None, Query(description="A range's first day, with end.")] = None,
    end: Annotated[date_type | None, Query(description="A range's last day, with start.")] = None,
) -> BudgetChartOut:
    """Budget against actual in one read: a bar per top-most line (budget,
    actual, scheduled still to come, the even-pace mark, its state), grouped
    as spending, income and yearly lines, with the counts the chart states."""
    consistent_read(session)
    found = _read_ref(session, budget_id)
    try:
        out = charts.budget_chart(session, found, period=period, start=start, end=end)
    except ledger.LedgerError as exc:
        status_code = 404 if isinstance(exc, ledger.NotFoundError) else 422
        raise HTTPException(status_code, str(exc)) from exc
    return BudgetChartOut(**out)
