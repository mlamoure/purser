"""Budget tools (issue #706, DESIGN §3.8, decision 143).

Four tools over the service in ``purser.budgets`` (shared with REST):
``list_budgets``, ``budget_status`` (three tiers, the ``budget`` widget),
``suggest_budget`` and ``save_budget``. There is no delete tool: deleting a
budget is REST only.

The service returns every row plus exact totals, so each read fits its rows
to the response budget here (guardrail 6) without re-querying: totals are
always exact, ``truncated`` says rows were left out, and the complete table
sits behind a ``purser://`` resource (``read_series``). Registered on import.
"""

import json
from collections.abc import Callable, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from mcp.types import CallToolResult
from sqlalchemy.orm import Session

from purser import privacy
from purser.mcp import asking, presentation
from purser.mcp._registry import _principal, _run, _token_row, audited_tool, withheld_now
from purser.mcp.resources import (
    budget_history_uri,
    budget_status_uri,
    budget_suggestions_uri,
    budget_view_segment,
)
from purser.mcp.toolschemas import BudgetLineInput, BudgetStatusResult
from purser.privacy import Emits

# The character budget each read is fitted to: the forecast's (#354), which
# keeps a payload under the < 500-token target the contract tests measure as
# len(json.dumps(payload)) / 4, with room for `withheld`.
BUDGET_CHARS = 1900
# budget_status lists its compact rows up to this ceiling instead (#738).
# Guardrail 6's 500 tokens is a target for typical answers, and a budget's
# table is already the summary: one row a line, totals computed. A typical
# twenty-line budget measures about 3200 characters, so it is whole in one
# answer; a larger one lists the top-ranked lines and says `truncated`.
# Only the rows use the extra room: the detail an over or projected-over
# row can carry is still added within BUDGET_CHARS, so a short budget's
# answer stays inside the target.
STATUS_CHARS = 3400
# How much of a budget's notes a listing or a save echoes; the whole note is
# the user's own text and stays in the Purser UI and REST.
NOTES_ECHO = 160
NOTES_MAX = 4000  # as POST /budgets
UNBUDGETED_SHOWN = 3
# Warnings a tool answer lists (guardrail 6); warning_count has them all and
# the complete list sits behind status_uri.
WARNINGS_SHOWN = 3
_LINE_KEYS = frozenset(BudgetLineInput.__annotations__)

# A status row's own figures (its budget and everything derived from it, and
# what its schedules still expect) are withheld with amount; its actual is an
# aggregate, like a spending_summary row, and totals always stay exact.
_ROW_AMOUNTS = (
    "budget",
    "scheduled_remaining",
    "left",
    "vs_expected",
    "per_day",
    "ytd_variance",
    "everything_else.budget",
)
_WARNING_AMOUNTS = ("warnings[].budget", "warnings[].allocated")
_COVERING_AMOUNTS = ("covering_line.budget", "covering_line.left")


def fit_rows[T](
    ranked: Sequence[T],
    build: Callable[[list[T]], dict[str, Any]],
    *,
    budget: int = BUDGET_CHARS,
) -> dict[str, Any]:
    """``build(kept)`` for the longest prefix of ``ranked`` whose serialized
    payload stays within ``budget`` characters. The first row that would
    overflow ends the fit, so the listed rows are always the top-ranked ones;
    ``truncated`` is set when any row was left out."""
    kept: list[T] = []
    fitted = {**build(kept), "truncated": bool(ranked)}
    for row in ranked:
        trial = {**build([*kept, row]), "truncated": True}  # measured at its longest
        if len(json.dumps(trial)) > budget:
            break
        kept.append(row)
        fitted = trial
    fitted["truncated"] = len(kept) < len(ranked)
    return fitted


def _resolve(session: Session, ref: str | None) -> Any:
    """``budget`` as the read tools take it: an id, an exact name or
    ``active``; omitted means the active budget."""
    from purser import budgets
    from purser.ledger import LedgerError, NotFoundError

    if ref is None or not ref.strip():
        try:
            return budgets.resolve_budget(session, budgets.ACTIVE_REF)
        except NotFoundError:
            raise LedgerError(
                "no budget is active: pass budget (an id or exact name from list_budgets), "
                "or make one active with save_budget(budget=..., activate=true)"
            ) from None
    return budgets.resolve_budget(session, ref)


def _naming[T](op: Callable[[Session], T]) -> Callable[[Session], T]:
    """``op`` with an unknown budget name answered by the names that exist
    (a few), unless the call withholds descriptions (a budget's name is the
    user's text). Read the withheld set here, on the request's context."""
    with_names = privacy.DESCRIPTION not in withheld_now()

    def wrapped(session: Session) -> T:
        from purser import budgets
        from purser.ledger import NotFoundError

        try:
            return op(session)
        except budgets.UnknownBudgetName as exc:
            raise NotFoundError(exc.render(with_names=with_names)) from None

    return wrapped


def _day(value: str | None, what: str) -> date | None:
    from purser.ledger import LedgerError

    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise LedgerError(f"{what} must be a YYYY-MM-DD date, got {value!r}") from None


def _clip(text: str | None) -> str | None:
    if not text:
        return None
    return text if len(text) <= NOTES_ECHO else text[: NOTES_ECHO - 1].rstrip() + "…"


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    """A budget's headline figures as a listing and a save show them."""
    equivalent = row["monthly_equivalent"]
    out: dict[str, Any] = {
        "id": str(row["id"]),
        "name": row["name"],
        "is_active": row["is_active"],
        "starts_on": row["starts_on"].isoformat(),
        "line_count": row["line_count"],
        "monthly_equivalent": {k: str(equivalent[k]) for k in ("income", "expense", "net")},
    }
    notes = _clip(row.get("notes"))
    if notes:
        out["notes"] = notes
    if row.get("archived_at") is not None:
        out["archived"] = True
    return out


def _warnings(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The first ``WARNINGS_SHOWN`` warnings (the caller adds the count)."""
    return [
        {
            "code": w["code"],
            "category": w["category"],
            "budget": str(w["budget"]),
            "allocated": str(w["allocated"]),
        }
        for w in rows[:WARNINGS_SHOWN]
    ]


# ---------------------------------------------------------------------------
# list_budgets
# ---------------------------------------------------------------------------


@audited_tool(
    kind="read",
    entity="budget",
    scope="read",
    emits=Emits(description=("budgets[].name", "budgets[].notes")),
)
async def list_budgets(include_archived: bool = False) -> dict[str, Any]:
    """Every budget that is not archived (include_archived=true adds the
    archived ones), the active budget first: id, name, whether it is active,
    starts_on, line_count and monthly_equivalent {income, expense, net}:
    its current top-most lines as monthly figures, a yearly line at one
    twelfth (budget_status totals leave yearly lines out; its history
    prorates them by days). Target amounts are positive: spending for
    expense lines, money received for income lines; net is income less
    expense. A line carved out of an ancestor of another period counts
    beside it; a line not started yet is not counted. At most one budget is
    active; the others are scenarios. active is the active budget's id
    (null when none is). notes are clipped to 160 characters. To compare
    scenarios: these headline figures, then budget_status(budget=...) on
    each for the same period (a copy starts when its source does)."""

    def op(session: Session) -> dict[str, Any]:
        from purser import budgets

        rows = budgets.list_budgets(session, include_archived=include_archived)
        active = next((str(r["id"]) for r in rows if r["is_active"]), None)
        listed = [_summary(r) for r in rows]

        def build(kept: list[dict[str, Any]]) -> dict[str, Any]:
            return {"count": len(listed), "active": active, "budgets": kept}

        return fit_rows(listed, build)

    return await _run(op)


# ---------------------------------------------------------------------------
# budget_status
# ---------------------------------------------------------------------------


# Keys a compact status row carries: enough to say how each line is doing.
# An over or projected-over row adds the detail keys while the response
# budget allows; every row has everything behind status_uri.
_DETAIL_STATES = frozenset({"over", "projected_over"})


def _shown_name(row: dict[str, Any]) -> dict[str, str]:
    """A row's ``name`` (``charts.name_budget_lines``), left out when it is
    only the category's last label as words, which the widget writes itself:
    most rows, and a row's room is short."""
    from purser.suggestions import path_leaf_label

    return {} if row["name"] == path_leaf_label(row["category"]) else {"name": row["name"]}


def _compact_line(
    row: dict[str, Any],
    *,
    view: str,
    detail: bool = False,
    implied: tuple[date, date] | None = None,
) -> dict[str, Any]:
    """A status row inline: category, budget, actual, left and state, the
    name when it says more than the category (``_shown_name``), the markers
    (income, period outside the month view, parent for a sub-allocation,
    carved_from, covered_from/covered_to on a shorter window) and
    scheduled_remaining when something is still expected (it explains
    ``left``). A span equal to ``implied`` (the budget started inside the
    view: its start to the view's end, which the answer states once as
    budget.starts_on) is not repeated on the row. ``detail`` adds the pace,
    year to date and everything-else figures."""
    out: dict[str, Any] = {"category": row["category"], **_shown_name(row)}
    if row["kind"] == "income":
        out["kind"] = "income"
    if view != "month":
        out["period"] = row["period"]
    if row["parent"]:
        out["parent"] = row["parent"]
    if row.get("carved_from"):
        out["carved_from"] = row["carved_from"]
    covered_from, covered_to = row.get("covered_from"), row.get("covered_to")
    if (
        covered_from is not None
        and covered_to is not None
        and (covered_from, covered_to) != implied
    ):
        out["covered_from"] = covered_from.isoformat()
        out["covered_to"] = covered_to.isoformat()
    out["budget"] = str(row["budget"])
    out["actual"] = str(row["actual"])
    scheduled = row["scheduled_remaining"]
    if scheduled is not None and scheduled != 0:
        out["scheduled_remaining"] = str(scheduled)
    out["left"] = str(row["left"])
    out["state"] = row["state"]
    if not detail:
        return out
    if row.get("carved_out"):
        out["carved_out"] = list(row["carved_out"])
    if row["vs_expected"] is not None:
        out["vs_expected"] = str(row["vs_expected"])
    if row["per_day"] is not None:
        out["per_day"] = str(row["per_day"])
    if view == "month" and row["period"] == "monthly" and row["ytd"] is not None:
        out["ytd_variance"] = str(row["ytd"]["variance"])
        if row["ytd"].get("covered_from"):
            out["ytd_covered_from"] = row["ytd"]["covered_from"].isoformat()
    rest = row["everything_else"]
    if rest is not None:
        out["everything_else"] = {"budget": str(rest["budget"]), "actual": str(rest["actual"])}
    return out


def _compact_totals(totals: dict[str, Any], *, sides: Sequence[str]) -> dict[str, Any]:
    """Totals inline. A figure that adds nothing is left out: nothing still
    scheduled, or actual_with_unbudgeted equal to actual."""
    expense = totals["expense"]
    out: dict[str, Any] = {"budget": str(expense["budget"]), "actual": str(expense["actual"])}
    if expense["scheduled_remaining"] is not None and expense["scheduled_remaining"] != 0:
        out["scheduled_remaining"] = str(expense["scheduled_remaining"])
    out["left"] = str(expense["left"])
    if expense.get("days_remaining") is not None:
        out["days_remaining"] = expense["days_remaining"]
    if expense.get("per_day") is not None:
        out["per_day"] = str(expense["per_day"])
    with_unbudgeted = expense.get("actual_with_unbudgeted")
    if with_unbudgeted is not None and with_unbudgeted != expense["actual"]:
        out["actual_with_unbudgeted"] = str(with_unbudgeted)
    shaped = {
        "income": {k: str(totals["income"][k]) for k in ("budget", "actual")},
        "expense": out,
        "net": {k: str(totals["net"][k]) for k in ("budget", "actual")},
    }
    return {side: shaped[side] for side in sides}


def _rank(row: dict[str, Any]) -> tuple[int, Decimal, Decimal, str]:
    """Over lines first (largest overage first), then projected-over ones
    (largest projected overage), then the rest by size. An income line above
    plan is not an overage: it ranks with the rest."""
    budget, actual = row["budget"], row["actual"]
    scheduled = row["scheduled_remaining"] or Decimal(0)
    if row["state"] == "over":
        return (0, -(actual - budget), -budget, row["category"])
    if row["state"] == "projected_over":
        return (1, -(actual + scheduled - budget), -budget, row["category"])
    return (2, -max(budget, actual), -budget, row["category"])


def _fits(payload: dict[str, Any], budget: int) -> bool:
    return len(json.dumps(payload)) <= budget


def fit_status_rows(
    ranked: Sequence[tuple[str, dict[str, Any]]],
    build: Callable[[list[tuple[str, dict[str, Any]]]], dict[str, Any]],
    *,
    view: str,
    budget: int = BUDGET_CHARS,
    detail_budget: int | None = None,
    implied: tuple[date, date] | None = None,
) -> dict[str, Any]:
    """Every row compact first (``fit_rows``: the top-ranked ones, truncated
    when some do not fit ``budget``); then, in rank order, an over or
    projected-over row kept is given its detail while the payload still fits
    ``detail_budget`` (``budget`` when omitted, and never more than it)."""
    room = budget if detail_budget is None else min(budget, detail_budget)
    compact = [(group, _compact_line(row, view=view, implied=implied)) for group, row in ranked]
    fitted = fit_rows(compact, build, budget=budget)
    kept = compact[: len(fitted["lines"]) + len(fitted["yearly_lines"])]
    truncated = fitted["truncated"]
    for index, (group, row) in enumerate(ranked[: len(kept)]):
        if row["state"] not in _DETAIL_STATES:
            continue
        trial = list(kept)
        trial[index] = (group, _compact_line(row, view=view, detail=True, implied=implied))
        payload = {**build(trial), "truncated": truncated}
        if _fits(payload, room):
            kept, fitted = trial, payload
    return fitted


@audited_tool(
    kind="read",
    entity="budget",
    scope="read",
    meta=presentation.widget_meta("budget"),
    emits=Emits(
        description=("budget.name",),
        amount=(
            *(f"{group}[].{key}" for group in ("lines", "yearly_lines") for key in _ROW_AMOUNTS),
            *_COVERING_AMOUNTS,
            *_WARNING_AMOUNTS,
        ),
    ),
)
async def budget_status(
    budget: str | None = None,
    period: str | None = None,
    start: str | None = None,
    end: str | None = None,
    category: str | None = None,
) -> Annotated[CallToolResult, BudgetStatusResult]:
    """Budget against actual, computed server-side: never add rows yourself. budget
    is an id or exact name (list_budgets); omitted, the active budget. period is
    'YYYY-MM' (default this month) or 'YYYY'; or start and end (YYYY-MM-DD) for
    any range. category keeps one subtree.

    Amounts are positive: spending for expense lines, money received for income
    lines (kind 'income'). In a month view, lines are the monthly lines and
    totals count them only; yearly_lines (yearly_totals) are judged on the year
    to date, against the whole year's target.

    Each row has budget, actual, left and state. left is budget less actual less
    scheduled_remaining, what schedules still expect this period. state is over
    (actual above budget), projected_over (actual plus scheduled_remaining above
    it) or on_track; for income, above_plan (never an overage) or on_track. A
    line with parent is a sub-allocation already inside its parent. unbudgeted
    is spending no line counts. A month before the budget's starts_on has no
    lines.

    Rows come over first, then projected_over, then the largest; truncated is
    true when some were left out (counts has them all): status_uri, through
    read_series, is the complete table.

    Details:

    With start and end every target is prorated by days (prorated: true), with
    no pacing. With category, a line above the subtree that covers it is
    covering_line (its activity inside the subtree against the whole line's
    budget: not a target for the subtree; never unbudgeted).

    Refunds reduce their category, transfers never count. Year view: every line
    over the year. A line counts actuals only on days it has a target: when that
    is less than the view, covered_from/covered_to name the span ("since
    November"; budget.starts_on instead when the budget started inside the view
    and the line covers all of it since) and the rest is unbudgeted. A line with
    parent has its parent's period; a line whose period differs from its nearest
    budgeted ancestor's is carved out (carved_from) and counts beside it. Totals
    count top-most lines only, as sums of the rounded rows.

    Each row: category, name (what to call the line, present when the category's
    last part does not say it: two lines called Insurance carry their parents'
    names), budget, actual, left, state; an absent scheduled_remaining means
    none. Income stays on_track while nothing has arrived until the period ends.
    Over and projected_over rows add, as far as the response allows: vs_expected
    (actual less an even pace's share of the budget by today; positive is ahead
    of pace: spent more, or for income received more; it never changes state),
    per_day (left per remaining day, month view), ytd_variance (year-to-date
    budget less actual), ytd_covered_from, carved_out and everything_else (a
    parent's budget and actual less its sub-allocations'; informational, no
    state). totals.expense adds scheduled_remaining, per_day and
    actual_with_unbudgeted when they apply; unbudgeted is expense activity no
    line counts (total, largest categories, category_count). warnings (up to 3
    over_allocated parents, warning_count all) appear only when there are any.

    About twenty rows fit. status_uri has every field of every row; history_uri
    the last 12 months, whose monthly targets prorate yearly lines by days (so
    they differ from totals and from list_budgets' monthly_equivalent):
    resources/read or read_series(uri). Renders as the budget widget in MCP Apps
    hosts."""

    def op(session: Session) -> CallToolResult:
        from purser import budgets, charts
        from purser.ledger import LedgerError

        target = _resolve(session, budget)
        if period and (start or end):
            raise LedgerError("pass period, or start and end, not both")
        out = budgets.budget_status(
            session,
            target,
            period=period or None,
            start=_day(start, "start"),
            end=_day(end, "end"),
            category=category or None,
        )
        charts.name_budget_lines(session, out)
        view = out["view"]
        ranked = sorted(
            [("lines", r) for r in out["lines"]]
            + [("yearly_lines", r) for r in out["yearly_lines"]],
            key=lambda pair: _rank(pair[1]),
        )
        unbudgeted = out["unbudgeted"]
        ref: dict[str, Any] = {
            "id": str(target.id),
            "name": target.name,
            "is_active": target.is_active,
        }
        # A budget that starts inside the view says so once; its lines that
        # cover exactly its start to the view's end carry no span of their own.
        implied = None
        if out["start"] < target.starts_on <= out["end"]:
            ref["starts_on"] = target.starts_on.isoformat()
            implied = (target.starts_on, out["end"])
        base: dict[str, Any] = {
            "budget": ref,
            "view": view,
            "period": out["period"],
            "start": out["start"].isoformat(),
            "end": out["end"].isoformat(),
            "ledger_day": out["ledger_day"].isoformat(),
            "paced": out["paced"],
        }
        if out["prorated"]:
            base["prorated"] = True
        if out["category"]:
            base["category"] = out["category"]
        base["totals"] = _compact_totals(out["totals"], sides=("income", "expense", "net"))
        if out["yearly_totals"] is not None and out["yearly_lines"]:
            # The income side only when a yearly income line exists.
            yearly_income = any(r["kind"] == "income" for r in out["yearly_lines"])
            base["yearly_totals"] = _compact_totals(
                out["yearly_totals"],
                sides=("income", "expense", "net") if yearly_income else ("expense",),
            )
        covering = out["covering_line"]
        if covering is not None:
            base["covering_line"] = {
                "category": covering["category"],
                **_shown_name(covering),
                **({"kind": "income"} if covering["kind"] == "income" else {}),
                "period": covering["period"],
                "budget": str(covering["budget"]),
                "actual": str(covering["actual"]),
                "line_actual": str(covering["line_actual"]),
                "left": str(covering["left"]),
                "state": covering["state"],
            }
        tail: dict[str, Any] = {
            "unbudgeted": {
                "total": str(unbudgeted["total"]),
                "categories": [
                    {"category": c["category"], "actual": str(c["actual"])}
                    for c in unbudgeted["categories"][:UNBUDGETED_SHOWN]
                ],
                "category_count": unbudgeted["category_count"],
            },
        }
        adjustments = out.get("balance_adjustments")
        if adjustments is not None and adjustments["transaction_count"]:
            # Never spending (decision 182): beside the totals, never in them.
            tail["balance_adjustments"] = {
                "total": str(adjustments["total"]),
                "transactions": adjustments["transaction_count"],
            }
        if out["warnings"]:
            tail["warnings"] = _warnings(out["warnings"])
            tail["warning_count"] = len(out["warnings"])
        tail |= {
            "counts": out["counts"],
            "status_uri": budget_status_uri(
                target.id,
                budget_view_segment(out["period"], out["start"], out["end"]),
                out["category"],
            ),
            "history_uri": budget_history_uri(target.id),
        }

        def build(kept: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
            return {
                **base,
                "lines": [row for group, row in kept if group == "lines"],
                "yearly_lines": [row for group, row in kept if group == "yearly_lines"],
                **tail,
            }

        payload = fit_status_rows(
            ranked,
            build,
            view=view,
            budget=STATUS_CHARS,
            detail_budget=BUDGET_CHARS,
            implied=implied,
        )
        return presentation.three_tier(out["headline"], payload, widget="budget")

    return await _run(_naming(op))


# ---------------------------------------------------------------------------
# suggest_budget
# ---------------------------------------------------------------------------


# The figures that make two suggestion rows the same: a rollup equal to one
# child on all of them adds nothing inline.
_FACTS = (
    "months_active",
    "total",
    "mean",
    "median",
    "low",
    "high",
    "trailing_12_total",
    "scheduled_monthly",
)


def _facts(row: dict[str, Any]) -> tuple[Any, ...]:
    suggested = row["suggested"]
    return (
        *(row[key] for key in _FACTS),
        None if suggested is None else (suggested["period"], Decimal(suggested["amount"])),
    )


def _inline_suggestions(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows worth listing inline, in order: spending before income,
    each largest first, without a rollup whose figures equal one of its
    children's (the child stands for it: income with salary its only
    source, say)."""
    children: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("parent"):
            children.setdefault(row["parent"], []).append(row)
    listed = [
        row
        for row in rows
        if not (
            row["rollup"]
            and any(_facts(child) == _facts(row) for child in children.get(row["category"], []))
        )
    ]
    return sorted(
        listed,
        key=lambda r: (r["kind"] == "income", -Decimal(r["total"]), str(r["category"])),
    )


def _compact_suggestion(row: dict[str, Any]) -> dict[str, Any]:
    """A suggestion inline: the category, its markers, how regular it is,
    its median month, what schedules cost a month (when any) and Purser's
    suggestion. Total, mean, low, high and the trailing figures are in the
    table behind table_uri."""
    out: dict[str, Any] = {"category": row["category"]}
    if row["kind"] == "income":
        out["kind"] = "income"
    if row["rollup"]:
        out["rollup"] = True
    out["months_active"] = row["months_active"]
    out["median"] = str(row["median"])
    if row["scheduled_monthly"] != 0:
        out["scheduled_monthly"] = str(row["scheduled_monthly"])
    suggested = row["suggested"]
    out["suggested"] = (
        {
            "period": suggested["period"],
            "amount": str(Decimal(suggested["amount"]).quantize(Decimal("0.01"))),
            "basis": suggested["basis"],
        }
        if suggested is not None
        else None
    )
    return out


@audited_tool(
    kind="read",
    entity="budget",
    scope="read",
    emits=Emits(amount=("rows[].scheduled_monthly", "rows[].suggested.amount")),
)
async def suggest_budget(lookback_months: int = 12, category: str | None = None) -> dict[str, Any]:
    """The facts from history for proposing a budget, one row per category: Purser
    computes, you interpret, and save_budget saves a proposal. lookback_months
    is 3 to 36 (default 12) complete calendar months; category keeps one
    subtree. months is how many were read.

    Amounts are positive: spending for expense rows, money received for income
    rows (kind 'income'). A row covers its category's whole subtree: rollup:
    true means its children are rows too, so never add a parent to its children.
    suggested {period, amount, basis} is Purser's rule for the row; you may
    propose other amounts from the facts. median counts a month without activity
    as zero. scheduled_monthly is what active schedules in the subtree cost a
    month (absent means none).

    omitted is how many categories were left out for space (count has them all):
    tell the user. table_uri, through read_series, is the complete table.

    Details:

    The current month is excluded, and the window starts with the first month
    that begins on or after the ledger's first activity; note says so plainly
    when none is complete yet.

    months_active counts months with activity; median is over every month of the
    window; scheduled_monthly counts schedules as list_recurring does. Purser's
    rule for suggested: a category active in more than half of the months is
    monthly at its median month (one large purchase does not skew it), any other
    yearly at the last twelve complete months' total (annualized from fewer
    months of history: basis annualized_from_N_months); never below the
    scheduled monthly figure, and never 0 for a category with activity.

    rows lists spending before income, each largest first, as many as fit; a
    rollup whose figures equal one child's is not listed (the child stands for
    it). table_uri is the complete table with total, mean, low, high and
    trailing figures (resources/read or read_series)."""

    def op(session: Session) -> dict[str, Any]:
        from purser import budgets

        out = budgets.suggest_budget(
            session, lookback_months=lookback_months, category=category or None
        )
        rows = [_compact_suggestion(r) for r in _inline_suggestions(out["rows"])]
        base = {
            "lookback_months": out["lookback_months"],
            "months": out["months"],
            **({"note": out["note"]} if out.get("note") else {}),
            "start": out["start"].isoformat() if out["start"] else None,
            "end": out["end"].isoformat() if out["end"] else None,
            **({"category": out["category"]} if out["category"] else {}),
            "count": len(out["rows"]),
        }
        uri = budget_suggestions_uri(out["lookback_months"], out["category"])

        def build(kept: list[dict[str, Any]]) -> dict[str, Any]:
            return {**base, "rows": kept, "omitted": len(rows) - len(kept), "table_uri": uri}

        return fit_rows(rows, build)

    return await _run(op)


# ---------------------------------------------------------------------------
# save_budget
# ---------------------------------------------------------------------------


def _money(value: Any, what: str) -> Decimal:
    from purser.ledger import LedgerError

    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise LedgerError(f"{what} must be a decimal string such as '450.00'")
    try:
        return Decimal(str(value).strip())
    except InvalidOperation:
        raise LedgerError(f"{what} must be a decimal string, got {value!r}") from None


def _line_change(entry: Any) -> Any:
    """One batch entry as the service's LineChange; refusals name the field."""
    from purser import budgets
    from purser.ledger import LedgerError

    if not isinstance(entry, dict):
        raise LedgerError("each line is an object with at least a category")
    unknown = set(entry) - _LINE_KEYS
    if unknown:
        raise LedgerError(f"unknown fields {sorted(unknown)}; a line takes {sorted(_LINE_KEYS)}")
    category = entry.get("category")
    if not isinstance(category, str) or not category.strip():
        raise LedgerError("category is required (a category path or id)")
    month_amounts = entry.get("month_amounts")
    # Absent keeps the line's seasonal amounts; an explicit null clears them.
    parsed_months: Any = budgets.KEEP if "month_amounts" not in entry else None
    if month_amounts is not None:
        if not isinstance(month_amounts, list):
            raise LedgerError("month_amounts is a list of 12 decimal strings, January first")
        parsed_months = [
            None if v is None else _money(v, f"month_amounts[{i}]")
            for i, v in enumerate(month_amounts)
        ]
    remove = entry.get("remove", False)
    if not isinstance(remove, bool):
        raise LedgerError("remove is true or false")
    amount = entry.get("amount")
    return budgets.LineChange(
        category=category.strip(),
        period=entry.get("period"),
        amount=None if amount is None else _money(amount, "amount"),
        month_amounts=parsed_months,
        effective_from=_day(entry.get("effective_from"), "effective_from"),
        remove=remove,
    )


def _line_changes(lines: Sequence[Any]) -> list[Any]:
    from purser.ledger import LedgerError

    changes = []
    for index, entry in enumerate(lines):
        try:
            changes.append(_line_change(entry))
        except LedgerError as exc:
            label = entry.get("category") if isinstance(entry, dict) else None
            raise LedgerError(f"line {index + 1} ({label}): {exc}") from None
    return changes


def _change(entry: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"category": entry["category"], "period": entry["period"]}
    if entry["amount"] is not None:
        out["amount"] = str(entry["amount"])
    if entry["seasonal"]:
        out["seasonal"] = True
    out["effective_from"] = entry["effective_from"].isoformat()
    out["action"] = entry["action"]
    return out


def _saved(detail: dict[str, Any], *, lines_changed: int) -> dict[str, Any]:
    out = _summary(detail)
    out["archived"] = detail["archived_at"] is not None
    if detail.get("copied_from_id") is not None:
        out["copied_from_id"] = str(detail["copied_from_id"])
    out["lines_changed"] = lines_changed
    out["warnings"] = _warnings(detail["warnings"])
    out["warning_count"] = len(detail["warnings"])
    upcoming = detail.get("upcoming_lines") or []
    if upcoming:
        out["upcoming"] = [
            {"category": u["category"], "starts": u["effective_from"].isoformat()}
            for u in upcoming[:WARNINGS_SHOWN]
        ]
    ident = out["id"]
    if out["archived"]:
        out["state"] = "archived"
        out["note"] = (
            f"Archived: never active and hidden from list_budgets; save_budget(budget='{ident}', "
            "archive=false) restores it."
        )
    elif out["is_active"]:
        out["state"] = "active"
        out["note"] = "The active budget: budget_status() reports on it by default."
    else:
        out["state"] = "scenario"
        out["note"] = (
            f"A scenario, not the active budget: budget_status(budget='{ident}') reports on it; "
            f"save_budget(budget='{ident}', activate=true) makes it the active budget."
        )
    # What the batch did, line by line, as many as fit the response budget.
    changes = [_change(c) for c in detail.get("changes") or []]
    if changes:

        def build(kept: list[dict[str, Any]]) -> dict[str, Any]:
            listed = {**out, "changes": kept}
            if len(kept) < len(changes):
                listed["changes_omitted"] = len(changes) - len(kept)
            return listed

        fitted = fit_rows(changes, build)
        fitted.pop("truncated")
        return fitted
    return out


def _activate_question(session: Session, kwargs: dict[str, Any]) -> str | None:
    """The question before a save that makes another budget the active one
    (#722), in the Budgets page's words ("Make active"). Nothing to ask when
    no budget is active, or the active one is the budget being saved."""
    from sqlalchemy import select

    from purser import budgets
    from purser.models import Budget

    if not kwargs.get("activate", False) or kwargs.get("archive") is True:
        return None
    active = session.execute(select(Budget).where(Budget.is_active)).scalar_one_or_none()
    if active is None:
        return None
    ref = kwargs.get("budget")
    if ref is None or not str(ref).strip():
        name = (kwargs.get("name") or "").strip()
        if not name:
            return None
    else:
        target = budgets.resolve_budget(session, str(ref))
        if target.id == active.id:
            return None
        name = target.name
    return (
        f"Make {name!r} the active budget? It replaces {active.name!r}, which stays as a scenario."
    )


@audited_tool(
    kind="write",
    entity="budget",
    scope="write",
    emits=Emits(description=("name", "notes"), amount=(*_WARNING_AMOUNTS, "changes[].amount")),
    ask=asking.Ask(
        what="replace the active budget",
        question=_activate_question,
        where="on Purser's Budgets page (Make active)",
    ),
)
async def save_budget(
    budget: str | None = None,
    name: str | None = None,
    notes: str | None = None,
    starts_on: str | None = None,
    copy_from: str | None = None,
    lines: list[BudgetLineInput] | None = None,
    activate: bool = False,
    archive: bool | None = None,
) -> dict[str, Any]:
    """Create or edit a budget: targets on existing categories, measured against
    the ledger (it never moves money or creates categories).

    Create: leave budget out and give name. starts_on (YYYY-MM-01, default this
    month) NEVER CHANGES later. A NEW BUDGET IS A SCENARIO until activated: pass
    activate=true only when the user asked for it to be the budget they track.
    Edit: budget is an id, exact name or 'active'.

    lines is a batch of {category, period, amount, month_amounts,
    effective_from, remove}; only the listed lines change. category is an
    existing path or id, period monthly or yearly, and amount the target per
    period, a positive decimal string for spending and for income. An edit
    applies FROM THE CURRENT MONTH (a yearly line from January 1 of this year),
    so past months keep their targets; effective_from (the first of a month)
    dates it otherwise. remove=true ends a line; on a yearly line THIS YEAR'S
    target goes too, so to keep it pass effective_from=<next year>-01-01.

    One invalid line refuses the whole call and names the line. Confirm to the
    user from changes in the answer. There is no delete tool: archive=true.

    Details:

    Create (budget omitted): name is required (an existing name is refused: pass
    budget='<name>' to edit that one; an archived budget's name may be reused).
    starts_on cannot change later: monthly lines have no target before it, so
    budget_status for an earlier month reports nothing. To see how earlier
    months would have gone, pass an earlier starts_on now. copy_from (an id,
    exact name or 'active') starts it as a copy of that budget's lines, starting
    when the source does unless starts_on is given, so the two compare month for
    month. When editing, name renames, notes replaces the notes ('' clears
    them), activate=true makes it the active budget (the previous one stays a
    scenario; activate=false never deactivates), archive=true archives it (never
    active; archiving the active budget leaves none active), archive=false
    restores it, refused while another budget has its name: pass a new name with
    it.

    category can be at any level (a parent's line covers its subtree; a child's
    line of the same period is a sub-allocation of it, one of another period is
    carved out of it and judged on its own). amount is spending for an expense
    category, money received for an income category. period defaults to the
    line's current period, monthly for a new one; a yearly line is judged on the
    calendar year, year to date. month_amounts (monthly only) is twelve seasonal
    amounts, January first, null meaning amount; left out, an edit keeps them;
    null clears them.

    When an undated line takes effect: lines given WHEN CREATING take effect
    from starts_on (a yearly line from January 1 of that year); a line that has
    not started yet is edited where it starts. Pass effective_from (the first of
    a month, never before starts_on's month; January 1 for a yearly line, never
    before starts_on's year) to date it otherwise, earlier only to restate
    history on purpose. A change between monthly and yearly takes effect on a
    January 1 only. remove=true ends the line from effective_from; undated, a
    yearly line ends from January 1 of this year (removing it at or before its
    first version erases it).

    Returns the budget's summary (monthly_equivalent of its current top-most
    lines), state (active, scenario or archived), lines_changed, changes (per
    line: category, period, the amount now set, effective_from and action:
    added, changed, ended or removed; changes_omitted counts any left out),
    upcoming (lines that start later) and warnings (up to 3 over_allocated
    sub-allocations, saved anyway; warning_count has them all)."""

    def op(session: Session) -> dict[str, Any]:
        from purser import budgets
        from purser.ledger import LedgerError

        token = _token_row(session, _principal())
        if notes is not None and len(notes) > NOTES_MAX:
            raise LedgerError(f"notes are at most {NOTES_MAX} characters")
        changes = _line_changes(lines) if lines else []

        if budget is None or not budget.strip():
            if not name or not name.strip():
                raise LedgerError(
                    "name is required to create a budget (or pass budget to edit one)"
                )
            if archive is not None:
                raise LedgerError("archive applies to an existing budget: pass budget")
            try:
                created = budgets.create_budget(
                    session,
                    name=name,
                    notes=notes or None,
                    starts_on=_day(starts_on, "starts_on"),
                    copy_from=copy_from or None,
                    lines=changes,
                    activate=activate,
                    token=token,
                )
            except budgets.BudgetConflict as exc:
                if "already exists" not in str(exc):
                    raise
                raise budgets.BudgetConflict(
                    f"{exc}: to edit it, pass budget='{name.strip()}' (and leave name out, or "
                    "pass a new name to rename it)"
                ) from None
            return _saved(created, lines_changed=len(changes))

        if starts_on is not None:
            raise LedgerError("starts_on is set when a budget is created and never changes")
        if copy_from is not None:
            raise LedgerError("copy_from applies when creating a budget: leave budget out")
        if activate and archive is True:
            raise LedgerError(
                "an archived budget is never active: send activate or archive, not both"
            )
        target = budgets.resolve_budget(session, budget)
        header: dict[str, Any] = {}
        if name is not None:
            header["name"] = name
        if notes is not None:
            header["notes"] = notes
        if archive is False:
            header["archived"] = False
        if not (header or changes or activate or archive is True):
            raise LedgerError(
                "nothing to change: pass name, notes, lines, activate=true or archive"
            )
        detail: dict[str, Any] | None = None
        if header:
            detail = budgets.update_budget(
                session, budget_id=target.id, changes=header, token=token
            )
        if changes:
            detail = budgets.save_lines(session, budget_id=target.id, lines=changes, token=token)
        state: dict[str, Any] = {}
        if activate:
            state["active"] = True
        if archive is True:
            state["archived"] = True
        if state:
            detail = budgets.update_budget(session, budget_id=target.id, changes=state, token=token)
        if detail is None:  # unreachable: the "nothing to change" refusal above
            raise LedgerError("nothing to change")
        return _saved(detail, lines_changed=len(changes))

    return await _run(_naming(op))
