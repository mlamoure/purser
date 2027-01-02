"""Chart reads (#1333, DESIGN §2 "Chart reads"): one read per chart that
returns every figure and fact the chart shows, so every Purser app shows the
same numbers and only decides how to draw them.

Each read is built on the calculation its chart already used, never a second
copy: the account's history window (``networth.account_chart_history``, the
same as ``/balance/history``), the forecast (``schedules.forecast_account``,
the same as ``/forecast``), net worth history (``networth.net_worth_history``),
the spending summary (``ledger.spending_summary``) and budget status
(``budgets.budget_status``). Money stays ``Decimal`` here and decimal strings
on the wire (guardrail 1).
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from purser import clock, ledger, networth
from purser.core import forecasting as core_forecasting
from purser.decimals import whole_percent
from purser.ledger.accounts import FLOOR_TYPES
from purser.ledger.reporting import PostingAccountFilters
from purser.models import Account, Budget
from purser.suggestions import path_leaf_label

# The account types whose chart shows what is owed (a balance below zero
# plotted as a positive amount owed), as the web app's Balance card did.
OWED_TYPES = frozenset({"credit_card", "loan"})

# A window that opens near zero makes any percent absurd (+31,864%): from
# this magnitude on a change's percent is null and the amount speaks alone.
CHANGE_PCT_LIMIT = Decimal(1000)

ZERO = Decimal(0)


def shown_change_pct(pct: Decimal | None) -> Decimal | None:
    """A change's percent as a chart shows it: null from 1,000% either way."""
    if pct is None or abs(pct) >= CHANGE_PCT_LIMIT:
        return None
    return pct


# ---------------------------------------------------------------------------
# Account balance and forecast
# ---------------------------------------------------------------------------


@dataclass
class _Point:
    date: date
    balance: Decimal  # in the account's ledger sign
    forecast: bool = False
    day: core_forecasting.ForecastDay | None = None


def balance_chart(
    session: Session,
    account: Account,
    *,
    history: str | None,
    forecast_days: int | None,
) -> dict[str, Any]:
    """The account Balance chart: the history up to today (``history`` a
    named window, None for none) and the forecast after it (``forecast_days``
    days ahead, None for none; a closed account never forecasts).

    The caller opens the read's snapshot first (``start_forecast_snapshot``
    with a forecast, else ``consistent_read``), so history and forecast are
    one committed state. Values are plotted values: on a credit card or loan
    what is owed (the ledger balance negated); forecast events keep the
    account's ledger sign, as ``/forecast`` sends them."""
    from purser import schedules

    # One ledger day for the whole read (history, forecast, alerts).
    today = clock.ledger_today()
    owed = account.type in OWED_TYPES
    if account.closed_at is not None:
        forecast_days = None

    def shown(value: Decimal) -> Decimal:
        return -value if owed else value

    chart_history = None
    if history is not None:
        chart_history = networth.account_chart_history(session, account, range_=history, end=today)
    first_activity = networth.account_first_activity(session, account)
    ranges = networth.offered_ranges(first_activity, today)

    fc: core_forecasting.Forecast | None = None
    coverage: dict[str, Any] = {}
    ending: list[schedules.ScheduleEnding] = []
    if forecast_days is not None:
        result = schedules.forecast_account(
            session, account_ref=str(account.id), horizon_days=forecast_days, today=today
        )
        fc = result["forecast"]
        coverage = result["coverage"]
        ending = result["schedules_ending"]

    points: list[_Point] = []
    hist = chart_history.history if chart_history is not None else None
    if chart_history is not None and hist is not None:
        past = [_Point(d, b) for d, b in hist.points if fc is None or d < today]
        # The window's true low may fall between samples: it joins the line,
        # so the marker and the tile name a point that is drawn. With a
        # forecast, today's point is the forecast's opening balance, and a
        # low on today gives way to the earlier one.
        low = hist.low
        if fc is not None and low is not None and low[0] >= today:
            low = chart_history.low_before_end
        if low is not None and (fc is None or low[0] < today):
            dates = [p.date for p in past]
            if low[0] not in dates:
                # Before the first later sample, or after the last one (a
                # low between the last sample and today, with a forecast).
                at = next((i for i, p in enumerate(past) if p.date >= low[0]), len(past))
                past.insert(at, _Point(low[0], low[1]))
        points.extend(past)

    today_index: int | None = None
    if fc is not None:
        # The forecast opens from the live balance the account header shows;
        # its day 0 is today again, carrying what is due today or overdue,
        # so the line steps at Today.
        points.append(_Point(today, fc.start_balance))
        today_index = len(points) - 1
        points.extend(_Point(d.date, d.balance, forecast=True, day=d) for d in fc.days)

    markers: list[dict[str, Any]] = []
    lowest: dict[str, Any] | None = None
    if points:
        # The lowest balance, or the most owed: the same point either way
        # (the least ledger balance), the earliest on a tie.
        index = min(range(len(points)), key=lambda i: (points[i].balance, i))
        low_point = points[index]
        lowest = {
            "date": low_point.date,
            "value": shown(low_point.balance),
            "index": index,
            "forecast": low_point.forecast,
        }
        markers.append({"kind": "most_owed" if owed else "lowest", **lowest})
    if today_index is not None:
        markers.append({"kind": "today", "date": today, "index": today_index})
    minimum = account.min_balance if account.type in FLOOR_TYPES else None
    limit = account.credit_limit if account.type == "credit_card" else None
    if minimum is not None:
        markers.append({"kind": "minimum_balance", "value": minimum})
    for i, p in enumerate(points):
        if p.day is not None and p.day.events:
            markers.append(
                {"kind": "scheduled", "date": p.date, "index": i, "count": len(p.day.events)}
            )

    alerts: list[dict[str, Any]] = []
    if fc is not None:
        # Today's opening balance (the live balance, before what is due
        # today) comes first: an account already under a line is alerted
        # `opening`, "below zero now", even when a deposit due today lifts
        # day 0 back above it. The forecast reports the same condition for
        # its floor as `opening_shortfall` (core.forecasting.opening_below).
        fc_points = {d.date: d.balance for d in fc.days}

        def alert(
            kind: str, threshold: Decimal, first: date | None, shown_threshold: Decimal | None
        ) -> None:
            if core_forecasting.opening_below(fc.start_balance, threshold):
                at, balance, opening = today, fc.start_balance, True
            elif first is not None:
                at, balance, opening = first, fc_points[first], False
            else:
                return
            alerts.append(
                {
                    "kind": kind,
                    "date": at,
                    "value": shown(balance),
                    "threshold": shown_threshold,
                    "opening": opening,
                }
            )

        if not owed:
            # first_shortfall is the forecast's own floor check: the minimum
            # balance when one is set, else zero.
            zero_day = (
                fc.first_shortfall
                if fc.min_balance is None
                else core_forecasting.first_below(fc.days, ZERO)
            )
            alert("below_zero", ZERO, zero_day, ZERO)
            if fc.min_balance is not None:
                alert("below_minimum", fc.min_balance, fc.first_shortfall, fc.min_balance)
        if limit is not None:
            # The limit is the top-level `credit_limit`, withheld with
            # amounts; the alert does not repeat it (and the route drops it
            # when amounts are withheld: its day would bound the limit).
            alert("over_limit", -limit, core_forecasting.first_below(fc.days, -limit), None)

    # A brokerage account's dashed line, "Starting value plus money added"
    # (decision 325), on its history points, and the gap at today: the
    # account's performance series over the window drawn (#1344 D2).
    put_in: dict[date, Decimal] = {}
    if account.type == "brokerage" and hist is not None:
        put_in = _put_in(session, account, hist.points[0][0], today)

    tiles: dict[str, Any] = {
        "change": None,
        "change_pct": None,
        "opening": None,
        "current": None,
        "lowest": None,
        "at_end": None,
        "gain": None,
    }
    if hist is not None:
        tiles["change"] = shown(hist.change)
        # The gap at Today, on the point drawn there (with a forecast, the
        # live balance it opens from), so the tile and the day card agree.
        if today in put_in:
            at_today = [p for p in points if p.date == today and not p.forecast]
            base = at_today[-1].balance if at_today else hist.current
            tiles["gain"] = base - put_in[today]
        pct = shown_change_pct(hist.change_pct)
        tiles["change_pct"] = (-pct if owed else pct) if pct is not None else None
        tiles["opening"] = {"date": hist.points[0][0], "value": shown(hist.points[0][1])}
        tiles["current"] = shown(hist.current)
    if lowest is not None:
        value = lowest["value"]
        tiles["lowest"] = {
            "date": lowest["date"],
            "value": value,
            "forecast": lowest["forecast"],
            "below_minimum": minimum - value if minimum is not None and value < minimum else None,
            "over_limit": value - limit if limit is not None and value > limit else None,
        }
    if fc is not None and any(d.balance != fc.start_balance for d in fc.days):
        last = fc.days[-1]
        tiles["at_end"] = {"date": last.date, "value": shown(last.balance)}

    footnote: dict[str, Any] | None = None
    if fc is not None:
        scheduled = coverage["schedules_active"]
        footnote = {
            "scheduled_count": scheduled,
            "flat": scheduled == 0 and all(not d.events for d in fc.days),
            "suggestions_open": coverage["suggestions_open"],
            "matches_pending": coverage.get("matches_pending", 0),
        }

    def point_out(p: _Point) -> dict[str, Any]:
        out: dict[str, Any] = {
            "date": p.date,
            "value": shown(p.balance),
            "forecast": p.forecast,
            "put_in": None,
            "gain": None,
        }
        if not p.forecast and p.date in put_in:
            out["put_in"] = put_in[p.date]
            out["gain"] = p.balance - put_in[p.date]
        if p.day is not None:
            out.update(scheduled=len(p.day.events), events=p.day.events)
        return out

    return {
        "account_id": account.id,
        "currency": account.currency.strip(),
        "owed": owed,
        "today": today,
        "history": chart_history.label if chart_history is not None else None,
        "forecast": forecast_days,
        "method": hist.method if hist is not None else None,
        "first_activity": first_activity,
        "ranges": ranges,
        "credit_limit": limit,
        "points": [point_out(p) for p in points],
        "markers": markers,
        "alerts": alerts,
        "tiles": tiles,
        "footnote": footnote,
        "schedules_ending": ending,
    }


def _put_in(session: Session, account: Account, first: date, today: date) -> dict[date, Decimal]:
    """The dashed line of a brokerage account's chart opening on ``first``:
    its value that day plus the money added since, each day up to today, from
    the same performance series the account's Performance tab reads. Empty
    when the account has no value in the window."""
    from purser.core import performance as perf
    from purser.investments import performance

    found = performance.compute(
        session,
        account_id=account.id,
        start=first + timedelta(days=1),
        end=today,
        benchmarks=[],
    )
    if found.daily is None:
        return {}
    return {day: total.quantize(performance.MONEY) for day, total in perf.put_in(found.daily)}


# ---------------------------------------------------------------------------
# Net worth
# ---------------------------------------------------------------------------


def net_worth_chart(session: Session, range_: str | None) -> dict[str, Any]:
    """The Overview's Net worth chart: today's net worth, assets and
    liabilities (``net_worth_at``, as ``/networth``), the sampled history and
    its change (``net_worth_history``, as ``/networth/history``), and the
    windows the history covers. Liabilities are signed as net worth adds
    them (negative: owed)."""
    today = clock.ledger_today()
    window = networth.net_worth_chart_history(session, range_=range_, today=today)
    history = window.history
    now = networth.net_worth_at(session, today)
    return {
        "today": today,
        "range": window.label,
        "ranges": window.ranges,
        "history_start": window.first,
        "start": history.start,
        "end": history.end,
        "points": [{"date": d, "value": v} for d, v in history.points],
        "tiles": {
            "net_worth": now["net_worth"],
            "assets": now["assets"],
            "liabilities": -now["liabilities"],
            "change": history.change,
            "change_pct": shown_change_pct(history.change_pct),
        },
    }


# ---------------------------------------------------------------------------
# Spending by category
# ---------------------------------------------------------------------------


def spending_chart(
    session: Session,
    *,
    start: date,
    end: date,
    limit: int,
    previous: tuple[date, date] | None,
    account_filters: PostingAccountFilters,
    tag_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Spending by top-level category for a period: the largest ``limit``
    categories as bars with their share of the total, the rest as one
    "everything else" bar, income, what is left over, and, with
    ``previous``, each figure's change from that period. Every figure is
    ``ledger.spending_summary``'s, as ``/spending/summary`` reports it. With
    ``tag_id`` every figure is that tag's."""

    def summary(
        window: tuple[date, date],
        *,
        category: str | None,
        count: int,
        previous: tuple[date, date] | None = None,
        adjustments: bool = False,
    ) -> dict[str, Any]:
        return ledger.spending_summary(
            session,
            group_by="category",
            start=window[0],
            end=window[1],
            category_subtree=category,
            limit=count,
            rollup=True,
            account_filters=account_filters,
            previous=previous,
            with_adjustments=adjustments,
            tag_id=tag_id,
        )

    # The period's balance adjustments are read once, beside its spending.
    now = summary((start, end), category=None, count=limit, previous=previous, adjustments=True)
    income_now = summary((start, end), category="income", count=1)
    total: Decimal = now["grand_total"]
    income = -income_now["grand_total"]
    left = income - total

    before = now["previous"]
    before_income = summary(previous, category="income", count=1) if previous is not None else None

    labels = ledger.category_labels(session, [g["key"] for g in now["groups"]])
    bars = []
    for g in now["groups"]:
        label = labels.get(g["key"], {})
        bars.append(
            {
                "key": g["key"],
                "name": label.get("name") or path_leaf_label(g["key"]),
                "has_children": bool(label.get("has_children")),
                "total": g["total"],
                "share_pct": g["share_pct"],
                "transaction_count": g["transaction_count"],
                "previous": g["previous"],
                "change": g["change"],
            }
        )
    everything_else = None
    if now["group_count"] > len(bars):
        rest = total - sum((b["total"] for b in bars), ZERO)
        if rest != 0:
            everything_else = {"total": rest, "share_pct": whole_percent(max(rest, ZERO), total)}

    tiles: dict[str, Any] = {
        "spending": total,
        "income": income,
        "left_over": left,
        # What is left as a share of income, when both are worth a percent.
        "left_over_pct": whole_percent(left, income) if income > 0 and left >= 0 else None,
        "previous": None,
    }
    if before is not None and before_income is not None:
        spent_before: Decimal = before["grand_total"]
        received_before = -before_income["grand_total"]
        left_before = received_before - spent_before
        tiles["previous"] = {
            "spending": spent_before,
            "income": received_before,
            "left_over": left_before,
            "spending_change": total - spent_before,
            "income_change": income - received_before,
            "left_over_change": left - left_before,
        }

    return {
        "start": start,
        "end": end,
        "previous_start": previous[0] if previous else None,
        "previous_end": previous[1] if previous else None,
        "total": total,
        "group_count": now["group_count"],
        "bars": bars,
        "everything_else": everything_else,
        "tiles": tiles,
        "balance_adjustments": now["balance_adjustments"],
    }


# ---------------------------------------------------------------------------
# Budget against actual
# ---------------------------------------------------------------------------


# Between the names of a category's path, as the apps write one.
PATH_SEPARATOR = " \u203a "


def category_names(session: Session, paths: list[str]) -> dict[str, str]:
    """The names of the categories shown together, by path: each its
    category's, after as many parents' names as it needs to be unlike every
    other (decision 467). A name no other has stays as it is, and so does one
    no parent tells apart. For a budget chart's bars and the lines of the
    agent's budget and digest widgets."""
    levels = {
        path: [".".join(parts[: i + 1]) for i in range(len(parts))]
        for path in paths
        for parts in [path.split(".")]
    }
    labels = ledger.category_labels(session, sorted({p for up in levels.values() for p in up}))
    full = {
        path: tuple(labels.get(p, {}).get("name") or path_leaf_label(p) for p in up)
        for path, up in levels.items()
    }
    # How many categories end in the same last n names, for every n.
    alike = Counter(names[-n:] for names in full.values() for n in range(1, len(names) + 1))
    return {
        path: PATH_SEPARATOR.join(
            next(names[-n:] for n in range(1, len(names) + 1) if alike[names[-n:]] == alike[names])
        )
        for path, names in full.items()
    }


def name_budget_lines(session: Session, status: dict[str, Any]) -> None:
    """Gives every line of a ``budgets.budget_status`` answer, and the line
    that covers a filtered view, its ``name`` beside the others
    (``category_names``)."""
    covering = status["covering_line"]
    rows = [*status["lines"], *status["yearly_lines"], *([covering] if covering else [])]
    names = category_names(session, [row["category"] for row in rows])
    for row in rows:
        row["name"] = names[row["category"]]


def budget_chart(
    session: Session,
    budget: Budget,
    *,
    period: str | None,
    start: date | None,
    end: date | None,
) -> dict[str, Any]:
    """The Budgets page's chart: a bar per top-most line, grouped as
    spending, income and (month view) yearly lines judged on the year to
    date, with the counts and legend facts the chart states. Every figure is
    ``budgets.budget_status``'s for the same view."""
    from purser import budgets

    status = budgets.budget_status(session, budget, period=period, start=start, end=end)
    monthly = [line for line in status["lines"] if line["top_most"]]
    yearly = [line for line in status["yearly_lines"] if line["top_most"]]
    groups_in = [
        ("expense", "Spending", [line for line in monthly if line["kind"] == "expense"]),
        ("income", "Income", [line for line in monthly if line["kind"] == "income"]),
        ("yearly", "Yearly lines, year to date", yearly),
    ]
    shown = [line for _, _, lines in groups_in for line in lines]
    names = category_names(session, [line["category"] for line in shown])

    def bar(line: dict[str, Any]) -> dict[str, Any]:
        return {
            "category": line["category"],
            "name": names[line["category"]],
            "kind": line["kind"],
            "period": line["period"],
            "budget": line["budget"],
            "actual": line["actual"],
            "variance": line["variance"],
            "scheduled_remaining": line["scheduled_remaining"],
            "expected_to_date": line["expected_to_date"],
            "state": line["state"],
        }

    def is_(line: dict[str, Any], state: str) -> bool:
        return bool(line["kind"] == "expense" and line["state"] == state)

    return {
        "budget_id": status["budget"]["id"],
        "view": status["view"],
        "period": status["period"],
        "start": status["start"],
        "end": status["end"],
        "paced": status["paced"],
        "groups": [
            {"kind": kind, "label": label, "bars": [bar(line) for line in lines]}
            for kind, label, lines in groups_in
            if lines
        ],
        "counts": {
            "bars": len(shown),
            "over": sum(1 for line in shown if is_(line, "over")),
            "projected_over": sum(1 for line in shown if is_(line, "projected_over")),
        },
        "legend": {
            "scheduled": any((line["scheduled_remaining"] or ZERO) > 0 for line in shown),
            "paced": any(line["expected_to_date"] is not None for line in shown),
        },
    }
