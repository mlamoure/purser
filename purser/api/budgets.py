"""Budgets API (issue #706, DESIGN §3.8, decision 143).

Tracking budgets: targets on existing categories measured against the
ledger. Reads are ``read`` scope and take ``active`` for ``{budget}``; every
write is ``write`` scope and writes its audit rows (``budget.create``,
``budget.update``, ``budget.lines``, ``budget.activate``,
``budget.deactivate``, ``budget.archive``, ``budget.delete``). Money is a
decimal string, rounded to cents in reports.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from purser import budgets as service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.api.spending import BalanceAdjustmentsOut
from purser.db import DbSession
from purser.decimals import PlainDecimal
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import BUDGETS, LEDGER, SCHEDULES, live
from purser.models import Budget

router = APIRouter(prefix="/budgets", tags=["budgets"])

Period = Literal["monthly", "yearly"]
Kind = Literal["expense", "income"]
# Expense lines: on_track, over, projected_over. Income lines: on_track or
# above_plan (more received than planned; informational, never an overage).
State = Literal["on_track", "over", "projected_over", "above_plan"]
Money = Annotated[Decimal, Field(ge=0, max_digits=20, decimal_places=4)]

# What the reads emit that a caller can withhold (#613), the same fields the
# MCP budget tools declare (decision 143, #706 fix round): a budget's name and
# notes are the user's text (description); a line's own targets are single
# amounts. Actuals, history facts and totals are aggregates and stay.
_VERSION_AMOUNTS = ("amount", "month_amounts", "next_change.amount", "next_change.month_amounts")
LIST_EMITS = Emits(description=("[].name", "[].notes"))
DETAIL_EMITS = Emits(
    description=("name", "notes"),
    amount=(
        *(f"{group}[].{key}" for group in ("lines", "upcoming_lines") for key in _VERSION_AMOUNTS),
        *(
            f"{group}[].versions[].{key}"
            for group in ("lines", "upcoming_lines")
            for key in ("amount", "month_amounts")
        ),
        "warnings[].budget",
        "warnings[].allocated",
    ),
)


def _handle(exc: LedgerError) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, service.BudgetConflict):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


_REF_DOC = "A budget id, or `active` for the active budget."


def _read_ref(session: Session, ref: str) -> Budget:
    """A read route's ``{budget}``: an id or ``active`` (never a name: a
    name in a URL is ambiguous with an id)."""
    if ref.strip().lower() != service.ACTIVE_REF:
        try:
            uuid.UUID(ref)
        except ValueError:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"budget must be an id or 'active', got {ref!r}",
            ) from None
    try:
        return service.resolve_budget(session, ref)
    except LedgerError as exc:
        raise _handle(exc) from exc


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class BudgetLineIn(BaseModel):
    """One line of a batch: only the listed lines change."""

    model_config = ConfigDict(extra="forbid")

    category: str = Field(description="A category path (expenses.dining) or id, at any level.")
    period: Period | None = Field(
        default=None,
        description="Default: the line's current period, monthly for a new line. A change "
        "between monthly and yearly takes effect on a January 1 only.",
    )
    amount: Money | None = Field(
        default=None,
        description="The target per period, never negative (an income line is money received). "
        "Required unless remove.",
    )
    month_amounts: list[Money | None] | None = Field(
        default=None,
        min_length=12,
        max_length=12,
        description="Monthly lines only: twelve per-calendar-month amounts, January first; "
        "null falls back to amount. Left out, an edit keeps the seasonal amounts the line "
        "already has; an explicit null clears them.",
    )
    effective_from: date | None = Field(
        default=None,
        description="The first of a month (monthly, never before the budget's start) or "
        "January 1 (yearly, never before the start's year). Default: for a line given when "
        "the budget is created, the budget's start (January 1 of its year for a yearly "
        "line); for a later edit, the current ledger month (January 1 of the current year "
        "for a yearly line); for a line that has not started yet, its start. An existing "
        "date updates that version; an earlier date restates history on purpose.",
    )
    remove: bool = Field(
        default=False,
        description="End the line from effective_from (later versions go; a line removed on or "
        "before its first version is deleted). Undated, a yearly line ends from January 1 of "
        "the current year, so this year's target goes too; to keep this year's and end it "
        "after, pass effective_from as next January 1.",
    )

    def change(self) -> service.LineChange:
        return service.LineChange(
            category=self.category,
            period=self.period,
            amount=self.amount,
            month_amounts=(
                self.month_amounts if "month_amounts" in self.model_fields_set else service.KEEP
            ),
            effective_from=self.effective_from,
            remove=self.remove,
        )


class BudgetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=service.NAME_MAX)
    notes: str | None = Field(default=None, max_length=4000)
    starts_on: date | None = Field(
        default=None,
        description="The first of a month; default the current ledger month (a copy: its "
        "source's start). Monthly lines have no budget before it. It never changes later.",
    )
    copy_from: str | None = Field(
        default=None,
        description="Start as a copy of this budget (id, exact name or `active`): each line's "
        "version in effect at starts_on, re-dated to it, and every later dated change.",
    )
    lines: list[BudgetLineIn] | None = Field(
        default=None,
        max_length=service.LINES_MAX,
        description="Lines to start with. An undated line takes effect from starts_on "
        "(January 1 of its year for a yearly line).",
    )
    activate: bool = Field(
        default=False,
        description="Make it the active budget (the previous active one stays as a scenario).",
    )


class BudgetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=service.NAME_MAX)
    notes: str | None = Field(default=None, max_length=4000, description="null clears the notes.")
    active: bool | None = Field(
        default=None,
        description="true makes it the active budget (deactivating the previous one); false "
        "leaves no budget active.",
    )
    archived: bool | None = Field(
        default=None,
        description="true archives it (an archived budget is never active); false restores "
        "it, refused (409) while another budget has its name: rename it first, or send name "
        "with the restore.",
    )


class BudgetLinesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lines: list[BudgetLineIn] = Field(min_length=1, max_length=service.LINES_MAX)


class BudgetMonthlyEquivalentOut(BaseModel):
    income: PlainDecimal
    expense: PlainDecimal
    net: PlainDecimal


class BudgetOut(BaseModel):
    id: uuid.UUID
    name: str
    notes: str | None
    starts_on: date
    is_active: bool
    archived_at: datetime | None
    copied_from_id: uuid.UUID | None
    line_count: int = Field(
        description="Lines with an amount in effect now (a line that has not started yet is "
        "not counted)."
    )
    monthly_equivalent: BudgetMonthlyEquivalentOut = Field(
        description="The current lines that count as top-most (a line carved out of its "
        "ancestor, because its period differs, counts beside it) as monthly figures (a yearly "
        "line over twelve, seasonal amounts averaged): income, expense and net."
    )
    created_at: datetime
    updated_at: datetime


class BudgetLineVersionOut(BaseModel):
    effective_from: date
    period: Period
    amount: PlainDecimal | None = Field(description="null: the line ends from effective_from.")
    month_amounts: list[PlainDecimal | None] | None


class BudgetLineOut(BudgetLineVersionOut):
    category: str
    category_id: uuid.UUID
    kind: Kind
    ended: bool
    next_change: BudgetLineVersionOut | None
    versions: list[BudgetLineVersionOut] | None = Field(
        description="Every version, with history=true."
    )


class BudgetWarningOut(BaseModel):
    code: Literal["over_allocated"]
    category: str
    budget: PlainDecimal
    allocated: PlainDecimal
    message: str


class BudgetDetailOut(BudgetOut):
    lines: list[BudgetLineOut] = Field(description="Current lines; amounts to cents.")
    upcoming_lines: list[BudgetLineOut] = Field(
        default_factory=list,
        description="Lines whose versions all lie ahead: the first version (effective_from is "
        "when the line starts) and the change after it.",
    )
    warnings: list[BudgetWarningOut] = Field(
        description="Sub-allocations of the same period adding up to more than their "
        "ancestor, now. A warning, never an error."
    )


class BudgetLineChangeOut(BaseModel):
    """What one line of the batch did: confirm it to the user from this."""

    category: str
    period: Period
    amount: PlainDecimal | None = Field(
        description="The target now set from effective_from; null when the line ended or was "
        "removed."
    )
    seasonal: bool = Field(description="The version carries month_amounts.")
    effective_from: date
    action: Literal["added", "changed", "ended", "removed"] = Field(
        description="added (no target was in effect on that date), changed, ended (no target "
        "from effective_from; earlier months keep theirs) or removed (deleted outright: it "
        "was removed on or before its first month)."
    )


class BudgetSavedOut(BudgetDetailOut):
    changes: list[BudgetLineChangeOut] = Field(
        default_factory=list, description="Per line of the batch, what now applies from when."
    )


class BudgetHeaderOut(BaseModel):
    id: uuid.UUID
    name: str
    is_active: bool
    starts_on: date


class BudgetAmountsOut(BaseModel):
    budget: PlainDecimal
    actual: PlainDecimal
    variance: PlainDecimal = Field(description="budget less actual.")


class BudgetYtdOut(BudgetAmountsOut):
    covered_from: date | None = Field(
        default=None,
        description="When the line covers only part of January 1 to the month's end: the "
        "first day it has a target (the coverage rule); null when it covers it all.",
    )
    covered_to: date | None = Field(default=None, description="The last such day.")


class BudgetStatusLineOut(BaseModel):
    category: str
    category_id: uuid.UUID
    kind: Kind
    period: Period
    parent: str | None = Field(
        description="The nearest budgeted ancestor when this line is a sub-allocation of it "
        "(same period)."
    )
    top_most: bool = Field(description="Counted in totals: no parent, or carved out.")
    carved_from: str | None = Field(
        default=None,
        description="The nearest budgeted ancestor this line is carved out of (its period "
        "differs): judged on its own, counted beside the ancestor in totals.",
    )
    carved_out: list[str] = Field(
        default_factory=list,
        description="Lines carved out of this one: their subtrees leave this line's actual, "
        "scheduled_remaining and everything_else; its budget stays as set.",
    )
    covered_from: date | None = Field(
        default=None,
        description="When the line has a target on only part of the window (it started or "
        "ended inside it): the first day it covers. Its actual counts only on covered days; "
        "the subtree's activity outside them is unbudgeted. null when it covers the window.",
    )
    covered_to: date | None = Field(default=None, description="The last day it covers.")
    budget: PlainDecimal
    actual: PlainDecimal = Field(
        description="Category-leg postings in the subtree, pending and posted, dated in the "
        "window on days the line covers, less carved-out subtrees: spending positive for an "
        "expense line, money received for an income line."
    )
    variance: PlainDecimal
    expected_to_date: PlainDecimal | None = Field(
        description="Paced periods: the budget for the elapsed part of the period (today included)."
    )
    vs_expected: PlainDecimal | None = Field(
        description="actual less expected_to_date: positive means spent (or received) more "
        "than an even pace would have by today."
    )
    scheduled_remaining: PlainDecimal | None = Field(
        description="Paced periods: this period's occurrences still to come of active "
        "schedules in the subtree, as the forecast counts them."
    )
    left: PlainDecimal = Field(description="budget less actual less scheduled_remaining.")
    days_remaining: int | None
    per_day: PlainDecimal | None = Field(
        description="Month view only: left over days_remaining (monthly lines)."
    )
    state: State = Field(
        description="Expense: over (actual above budget), projected_over (actual plus "
        "scheduled_remaining above it) or on_track. Income: above_plan (more received than "
        "planned; good news, never an overage) or on_track."
    )
    ytd: BudgetYtdOut | None = Field(
        description="Month view: January 1 to the month's end (a yearly line's budget prorated)."
    )
    everything_else: BudgetAmountsOut | None = Field(
        description="A line with sub-allocations: its budget and actual less theirs."
    )


class BudgetTotalsSideOut(BaseModel):
    budget: PlainDecimal
    actual: PlainDecimal
    variance: PlainDecimal
    scheduled_remaining: PlainDecimal | None
    left: PlainDecimal


class BudgetExpenseTotalsOut(BudgetTotalsSideOut):
    days_remaining: int | None
    per_day: PlainDecimal | None
    actual_with_unbudgeted: PlainDecimal | None = None


class BudgetNetOut(BaseModel):
    budget: PlainDecimal
    actual: PlainDecimal


class BudgetTotalsOut(BaseModel):
    income: BudgetTotalsSideOut
    expense: BudgetExpenseTotalsOut
    net: BudgetNetOut = Field(description="income less expenses.")


class BudgetUnbudgetedCategoryOut(BaseModel):
    category: str
    actual: PlainDecimal


class BudgetUnbudgetedOut(BaseModel):
    total: PlainDecimal = Field(description="Expense activity outside every line's subtree.")
    categories: list[BudgetUnbudgetedCategoryOut]
    category_count: int
    truncated: bool


class BudgetCountsOut(BaseModel):
    lines: int
    over: int = Field(description="Expense lines over budget.")
    projected_over: int
    above_plan: int = Field(default=0, description="Income lines above plan (not an overage).")


class BudgetCoveringLineOut(BaseModel):
    """With ``category``: the budgeted line above the subtree that covers it."""

    category: str
    category_id: uuid.UUID
    kind: Kind
    period: Period
    budget: PlainDecimal = Field(
        description="The covering line's own budget: a target for the whole line, not for "
        "the filtered subtree."
    )
    actual: PlainDecimal = Field(description="Its activity inside the filtered subtree.")
    line_actual: PlainDecimal = Field(description="Its actual over the whole line.")
    left: PlainDecimal = Field(description="The whole line's left.")
    state: State = Field(description="The whole line's state.")


class BudgetStatusOut(BaseModel):
    budget: BudgetHeaderOut
    view: Literal["month", "year", "range"]
    period: str | None
    start: date
    end: date
    ledger_day: date
    paced: bool
    prorated: bool
    category: str | None
    headline: str
    lines: list[BudgetStatusLineOut] = Field(
        description="Month view: monthly lines on the month. Year and range: every line."
    )
    yearly_lines: list[BudgetStatusLineOut] = Field(
        description="Month view: yearly lines judged on the year to date."
    )
    covering_line: BudgetCoveringLineOut | None = Field(
        default=None,
        description="With category: the line above the subtree that covers it, limited to the "
        "subtree. Its spending there is covered, never unbudgeted; totals leave it out.",
    )
    totals: BudgetTotalsOut = Field(
        description="Over the top-most `lines`: the sum of the rounded rows shown."
    )
    yearly_totals: BudgetTotalsOut | None
    unbudgeted: BudgetUnbudgetedOut
    balance_adjustments: BalanceAdjustmentsOut | None = Field(
        default=None,
        description="Balance adjustments in the view's dates (decision 182): never spending, "
        "so in no line, total or unbudgeted figure; shown here on their own.",
    )
    warnings: list[BudgetWarningOut]
    counts: BudgetCountsOut


class BudgetHistoryPointOut(BaseModel):
    month: str
    budget: PlainDecimal
    actual: PlainDecimal = Field(
        description="0.00 in a month the line has no target (not covered)."
    )
    covered: bool = Field(default=True, description="The line has a target that month.")


class BudgetHistoryAmountsOut(BaseModel):
    budget: PlainDecimal
    actual: PlainDecimal


class BudgetHistoryMonthOut(BaseModel):
    month: str
    partial: bool
    income: BudgetHistoryAmountsOut
    expense: BudgetHistoryAmountsOut
    net: BudgetHistoryAmountsOut


class BudgetHistoryLineOut(BaseModel):
    category: str
    kind: Kind
    parent: str | None
    series: list[BudgetHistoryPointOut]


class BudgetHistoryOut(BaseModel):
    budget: BudgetHeaderOut
    months: list[BudgetHistoryMonthOut]
    lines: list[BudgetHistoryLineOut]


class BudgetSuggestedOut(BaseModel):
    period: Period
    amount: PlainDecimal
    basis: str = Field(
        description="median_month, scheduled_monthly_equivalent, trailing_12_months, or "
        "annualized_from_N_months (a yearly figure from fewer than twelve complete months).",
        pattern=r"^(median_month|scheduled_monthly_equivalent|trailing_12_months|"
        r"annualized_from_\d+_months)$",
    )


class BudgetSuggestionRowOut(BaseModel):
    category: str
    category_id: uuid.UUID
    kind: Kind
    depth: int
    parent: str | None
    rollup: bool = Field(description="Its figures include child categories listed too.")
    months_active: int
    total: PlainDecimal
    mean: PlainDecimal
    median: PlainDecimal
    low: PlainDecimal
    high: PlainDecimal
    trailing_12_total: PlainDecimal = Field(
        description="The last twelve complete months, whatever the lookback (fewer when "
        "history is shorter: trailing_months)."
    )
    trailing_months: int = Field(default=12, description="Months trailing_12_total covers.")
    scheduled_monthly: PlainDecimal = Field(
        description="Active schedules in the subtree as a monthly figure (as list_recurring)."
    )
    suggested: BudgetSuggestedOut | None


class BudgetSuggestOut(BaseModel):
    lookback_months: int
    months: int = Field(description="Complete months read (bounded by the history available).")
    start: date | None
    end: date | None
    category: str | None
    note: str | None = Field(default=None, description="Set when no month is complete yet.")
    rows: list[BudgetSuggestionRowOut]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("", dependencies=[disclose(LIST_EMITS)])
@live(BUDGETS, LEDGER, SCHEDULES)
def list_budgets(
    _: ReadToken, session: DbSession, include_archived: bool = False
) -> list[BudgetOut]:
    """Every unarchived budget (archived ones with include_archived), the
    active one first, with monthly-equivalent totals for comparing scenarios."""
    return [
        BudgetOut(**row) for row in service.list_budgets(session, include_archived=include_archived)
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_budget(body: BudgetCreate, token: WriteToken, session: DbSession) -> BudgetSavedOut:
    """Create a budget: blank or a copy (copy_from, starting when its source
    does unless starts_on is given), with optional lines. Not active unless
    activate."""
    try:
        out = service.create_budget(
            session,
            name=body.name,
            notes=body.notes,
            starts_on=body.starts_on,
            copy_from=body.copy_from,
            lines=[line.change() for line in body.lines or []],
            activate=body.activate,
            token=token,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return BudgetSavedOut(**out)


@router.get("/suggest", dependencies=[disclose(service.SUGGESTIONS_EMITS)])
@live(BUDGETS, LEDGER)
def suggest_budget(
    _: ReadToken,
    session: DbSession,
    lookback_months: Annotated[int, Query(ge=service.LOOKBACK_MIN, le=service.LOOKBACK_MAX)] = 12,
    category: str | None = None,
) -> BudgetSuggestOut:
    """Per-category facts from complete months of history and a suggested
    period and amount for each: monthly at the median month for a category
    active in more than half of the complete months, otherwise yearly at the
    last twelve months' total (annualized from fewer); never below the
    scheduled monthly equivalent."""
    try:
        out = service.suggest_budget(session, lookback_months=lookback_months, category=category)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return BudgetSuggestOut(**out)


@router.get("/{budget_id}", dependencies=[disclose(DETAIL_EMITS)])
@live(BUDGETS, LEDGER, SCHEDULES)
def get_budget(
    budget_id: Annotated[str, Path(description=_REF_DOC)],
    _: ReadToken,
    session: DbSession,
    history: bool = False,
) -> BudgetDetailOut:
    """A budget with its current lines and the lines that have not started
    yet (upcoming_lines); history=true adds every version and the lines
    that have ended."""
    found = _read_ref(session, budget_id)
    return BudgetDetailOut(**service.get_budget(session, found, history=history))


@router.patch("/{budget_id}")
def update_budget(
    budget_id: uuid.UUID, body: BudgetUpdate, token: WriteToken, session: DbSession
) -> BudgetDetailOut:
    """Rename, change notes, make active or not, archive or restore."""
    try:
        out = service.update_budget(
            session,
            budget_id=budget_id,
            changes=body.model_dump(exclude_unset=True),
            token=token,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return BudgetDetailOut(**out)


@router.delete("/{budget_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_budget(budget_id: uuid.UUID, token: WriteToken, session: DbSession) -> None:
    """Delete a budget and its lines; refused while it is active."""
    try:
        service.delete_budget(session, budget_id=budget_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()


@router.put("/{budget_id}/lines")
def save_lines(
    budget_id: uuid.UUID, body: BudgetLinesIn, token: WriteToken, session: DbSession
) -> BudgetSavedOut:
    """Add, change or end lines in one atomic batch: one invalid line refuses
    the call and names it. Returns the budget with any over-allocation
    warnings and `changes`: per line, the amount now set, from when, and
    whether it was added, changed, ended or removed."""
    try:
        out = service.save_lines(
            session,
            budget_id=budget_id,
            lines=[line.change() for line in body.lines],
            token=token,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return BudgetSavedOut(**out)


@router.get("/{budget_id}/status", dependencies=[disclose(service.STATUS_EMITS)])
@live(BUDGETS, LEDGER, SCHEDULES)
def budget_status(
    budget_id: Annotated[str, Path(description=_REF_DOC)],
    _: ReadToken,
    session: DbSession,
    period: Annotated[
        str | None, Query(description="YYYY-MM (default the current ledger month) or YYYY.")
    ] = None,
    start: Annotated[date | None, Query(description="A range's first day, with end.")] = None,
    end: Annotated[date | None, Query(description="A range's last day, with start.")] = None,
    category: Annotated[
        str | None, Query(description="Keep the lines inside this category subtree.")
    ] = None,
) -> BudgetStatusOut:
    """Budget against actual for a month, a year or a prorated range, with
    pacing when the period holds the ledger day, totals that add up the
    rows shown, unbudgeted spending and warnings. A line's actual counts on
    the days it has a target (covered_from/covered_to when that is less than
    the window); a line whose period differs from its ancestor's is carved
    out of it (carved_from, carved_out)."""
    found = _read_ref(session, budget_id)
    try:
        out = service.budget_status(
            session, found, period=period, start=start, end=end, category=category
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    return BudgetStatusOut(**out)


@router.get("/{budget_id}/history", dependencies=[disclose(service.HISTORY_EMITS)])
@live(BUDGETS, LEDGER, SCHEDULES)
def budget_history(
    budget_id: Annotated[str, Path(description=_REF_DOC)],
    _: ReadToken,
    session: DbSession,
    months: Annotated[int, Query(ge=1, le=service.HISTORY_MAX_MONTHS)] = 12,
) -> BudgetHistoryOut:
    """Monthly budget against actual for the months ending with the current
    one: totals over the top-most lines and each line's series."""
    found = _read_ref(session, budget_id)
    try:
        out = service.budget_history(session, found, months=months)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return BudgetHistoryOut(**out)
