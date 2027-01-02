"""Aggregate read tools — the ones that answer in three tiers.

Split from the compact reads because these carry widget metadata and
``CallToolResult`` envelopes (guardrail 10): headline text,
``structuredContent`` inside the token budget, and a ``purser://``
resource for full-resolution series. Registered on import.
"""

import json
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import Annotated, Any
from uuid import UUID

from mcp.types import CallToolResult
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import clock
from purser.db import consistent_read
from purser.ledger import PostingAccountFilters
from purser.mcp import presentation
from purser.mcp._registry import _amount, _run, audited_tool
from purser.mcp.resources import (
    balance_window_segment,
    explicit_balance_window,
    named_balance_window,
    named_net_worth_window,
)
from purser.mcp.toolschemas import (
    BalanceHistoryResult,
    ForecastResult,
    RecurringResult,
    WhatsNewResult,
)
from purser.privacy import Emits


def _payees_for(session: Session, transaction_ids: list[Any]) -> dict[Any, str | None]:
    """Payee names for specific transactions, THROUGH THE ORM — names are
    encrypted at rest and only the type decorator decrypts them (decision
    36), so a raw-SQL join would hand back ciphertext."""
    if not transaction_ids:
        return {}
    from purser.models import Transaction

    rows = session.execute(select(Transaction).where(Transaction.id.in_(transaction_ids))).scalars()
    return {t.id: (t.payee.name if t.payee else None) for t in rows}


@audited_tool(
    kind="read",
    entity="spending",
    scope="read",
    meta=presentation.widget_meta("spending"),
    emits=Emits(payee=True),
)
async def spending_summary(
    group_by: str = "category",
    start: str | None = None,
    end: str | None = None,
    category: str | None = None,
    period: str | None = None,
    baseline: str | None = None,
    tag: str | None = None,
    include_accounts: Annotated[
        list[UUID] | None,
        Field(description="Owning account IDs from list_accounts. [] matches none."),
    ] = None,
    exclude_accounts: Annotated[
        list[UUID] | None, Field(description="Owning account IDs to exclude.")
    ] = None,
    include_account_types: Annotated[
        list[str] | None, Field(description="Real account types to include. [] matches none.")
    ] = None,
    exclude_account_types: Annotated[
        list[str] | None, Field(description="Real account types to exclude, e.g. ['brokerage'].")
    ] = None,
) -> CallToolResult:
    """Server-side spending totals: use it for every total, never add up rows
    yourself. Totals are positive for spending; search_transactions amounts are
    negative.

    Classic mode: group_by is category (default), payee, month or tag, over
    start and end or a period: YYYY-MM, YYYY, this-month, last-month,
    this-quarter, this-year or last-12-months (neither: all dates).
    baseline=last_year, with any of those dates, adds the same dates a year
    earlier.

    tag (a name or id from list_tags) limits every figure to what that tag
    covers and adds income and left_over (income less spending): what a tagged
    trip cost is one call with tag. group_by='tag' compares tags; a transaction
    with two tags counts under each, so the total is grand_total, never the tags
    added up.

    Baseline mode (period='YYYY-MM' with baseline=avg_3mo, avg_12mo or
    same_month_last_year) answers 'where did my money go vs my usual?'. Drill a
    category with category=..., group_by='payee' and the same dates and filters.
    grand_total counts every row, even ones left out. include_accounts,
    exclude_accounts, include_account_types and exclude_account_types narrow
    both modes. Balance adjustments and transfers are never spending.

    Details:

    share_pct is a row's whole percent of grand_total. baseline=last_year adds
    previous for the totals, previous and change for each row. tag also adds
    transactions, how many it covers. A tag on a transaction covers all of it; a
    tag on a split line covers that line's amount. group_by='tag' gives each
    tag's total (key is its name) and no_tag, the rest. overlap says how many
    transactions carry more than one tag and what that adds, so the tags plus
    no_tag less overlap.total make grand_total. Baseline mode gives per-row
    amount/baseline/delta with top_payee_mover attribution; when period is the
    current month the baseline is pace-adjusted to like days elapsed;
    baseline_total, like grand_total, sums all matching spending. tag applies to
    both modes too. An account must match each supplied inclusion and no
    exclusion. Omit the filters for all accounts. A paycheck's category lines
    belong to the account the paycheck is split on. Balance adjustments
    (expenses.reconciliation_adjustments: a reconcile's difference, an import's
    balance-only lines) are never spending: they are in no row or total, and
    classic mode names them on their own (balance_adjustments). Renders as the
    spending widget in MCP Apps hosts."""

    def op(session: Session) -> CallToolResult:
        from purser import ledger as ledger_service
        from purser import tags

        last_year = baseline == "last_year"
        if tag is not None or group_by == "tag" or last_year:
            consistent_read(session)  # its figures come from several queries
        wanted = tags.find(session, tag)
        tag_id = wanted.id if wanted is not None else None
        account_filters = PostingAccountFilters(
            include_accounts=None if include_accounts is None else tuple(include_accounts),
            exclude_accounts=tuple(exclude_accounts or ()),
            include_account_types=(
                None if include_account_types is None else tuple(include_account_types)
            ),
            exclude_account_types=tuple(exclude_account_types or ()),
        )
        filter_args = {
            key: values
            for key, values in (
                (
                    "include_accounts",
                    None if include_accounts is None else [str(id_) for id_ in include_accounts],
                ),
                (
                    "exclude_accounts",
                    None if exclude_accounts is None else [str(id_) for id_ in exclude_accounts],
                ),
                ("include_account_types", include_account_types),
                ("exclude_account_types", exclude_account_types),
                ("tag", wanted.name if wanted is not None else None),
            )
            if values is not None
        }
        if baseline is not None and not last_year:
            if period is None:
                raise ValueError("baseline mode needs period='YYYY-MM'")
            payload: dict[str, Any] = ledger_service.spending_baseline(
                session,
                period=period,
                baseline=baseline,
                category_subtree=category,
                group_by=group_by if group_by in ("payee", "tag") else "category",
                account_filters=account_filters,
                tag_id=tag_id,
            )
            if category is not None or filter_args:
                payload["filter"] = {"category": category, **filter_args}
            links = presentation.grafana_links("cash-flow")
            if links:
                payload["links"] = links
            delta = Decimal(payload["grand_total"]) - Decimal(payload["baseline_total"])
            sign = "+" if delta >= 0 else ""
            headline = (
                f"{period} spending {payload['grand_total']} is {sign}{_cents(delta)} vs "
                f"{baseline.replace('_', ' ')} ({payload['baseline_total']})"
            )
            mover_row = max(
                (r for r in payload["rows"] if r.get("top_payee_mover")),
                key=lambda r: abs(Decimal(r["delta"])),
                default=None,
            )
            if mover_row and mover_row.get("top_payee_mover"):
                mover = mover_row["top_payee_mover"]
                headline += (
                    f" — biggest mover {mover_row['key']} ({mover_row['delta']}), mostly "
                    f"{mover['payee']} ({mover['count']} vs your usual "
                    f"{mover['baseline_count']})"
                )
            headline += "."
            return presentation.three_tier(headline, payload, widget="spending")

        if period is not None and (start or end):
            raise ValueError("give period, or start and end, not both")
        first: date | None
        last: date | None
        if period is not None:
            first, last = ledger_service.report_period(period)
        else:
            first = date.fromisoformat(start) if start else None
            last = date.fromisoformat(end) if end else None
        earlier = None
        if last_year:
            if first is None or last is None:
                raise ValueError("baseline='last_year' needs period, or start and end")
            if group_by == "month":
                raise ValueError("group_by='month' has nothing to compare with baseline")
            earlier = ledger_service.year_before(first, last)
        summarize = partial(
            ledger_service.spending_summary, account_filters=account_filters, tag_id=tag_id
        )
        result = summarize(
            session,
            group_by=group_by,
            start=first,
            end=last,
            category_subtree=category,
            previous=earlier,
            # Both years whole, so the largest group of either is listed.
            limit=_SPENDING_REPORT_ROWS if earlier is None else None,
        )
        filter_out = {
            **({"period": period} if period else {}),
            "start": first.isoformat() if first else None,
            "end": last.isoformat() if last else None,
            "category": category,
            **filter_args,
        }
        if wanted is not None or group_by == "tag" or earlier is not None:

            def income(window: tuple[date | None, date | None]) -> Decimal:
                received = summarize(
                    session,
                    group_by="category",
                    start=window[0],
                    end=window[1],
                    category_subtree="income",
                    limit=1,
                    with_adjustments=False,
                )
                return -Decimal(received["grand_total"])

            whole = wanted is not None and category is None
            return _spending_report(
                result,
                group_by=group_by,
                filters=filter_out,
                name=wanted.name if wanted is not None else None,
                income=income((first, last)) if whole else None,
                income_before=income(earlier) if whole and earlier is not None else None,
                earlier=earlier,
            )
        payload = {
            "group_by": group_by,
            "filter": filter_out,
            "grand_total": _amount(result["grand_total"]),
            "truncated": result["truncated"],
            "rows": [
                {
                    "key": r["key"],
                    "total": _amount(r["total"]),
                    "share_pct": r["share_pct"],
                    "transactions": r["transaction_count"],
                }
                for r in result["groups"]
            ],
        }
        scope = category or ("all expenses" if group_by != "payee" else "all payees")
        headline = (
            f"Spending for {scope}"
            f"{_dates(first, last)}: "
            f"{_cents(result['grand_total'])} across {len(payload['rows'])} "
            f"{group_by} group(s)."
        )
        adjustments = result["balance_adjustments"]
        if adjustments is not None and adjustments["transaction_count"]:
            payload["balance_adjustments"] = {
                "category": adjustments["category"],
                "total": _amount(adjustments["total"]),
                "transactions": adjustments["transaction_count"],
            }
            headline += (
                f" Balance adjustments, not counted as spending: "
                f"{_cents(adjustments['total'])} ({adjustments['transaction_count']})."
            )
        return presentation.three_tier(headline, payload, widget="spending")

    return await _run(op)


def _dates(first: date | str | None, last: date | str | None) -> str:
    return f" {first or ''}..{last or ''}" if first or last else ""


# What a tag's report, the tags side by side and a comparison with last year
# are fitted to (DESIGN 10.2): whole rows, the largest first.
_SPENDING_REPORT_CHARS = 1900
_SPENDING_REPORT_ROWS = 20


def _spending_report(
    result: dict[str, Any],
    *,
    group_by: str,
    filters: dict[str, Any],
    name: str | None,
    income: Decimal | None,
    income_before: Decimal | None,
    earlier: tuple[date, date] | None,
) -> CallToolResult:
    """``spending_summary``'s answer by tag, for one tag, or beside the same
    dates a year earlier. ``income`` is given for one tag's whole report."""

    def compared(g: dict[str, Any]) -> dict[str, Any]:
        if earlier is None:
            return {}
        return {"previous": _cents(g["previous"]), "change": _cents(g["change"])}

    def row(g: dict[str, Any]) -> dict[str, Any]:
        return {
            "key": g["tag"].name if group_by == "tag" else g["key"],
            "total": _cents(g["total"]),
            "share_pct": g["share_pct"],
            "transactions": g["transaction_count"],
            **compared(g),
        }

    groups = list(result["groups"])
    before = result["previous"]
    if before is not None:
        # And last year's groups with nothing in these dates.
        zero, listed = Decimal(0), {g["key"] for g in groups}
        groups += [
            {**g, "total": zero, "share_pct": 0, "transaction_count": 0}
            | {"previous": g["total"], "change": -g["total"]}
            for g in before["groups"]
            if g["key"] not in listed
        ]
        groups.sort(key=lambda g: max(abs(g["total"]), abs(g["previous"])), reverse=True)
    total = Decimal(result["grand_total"])
    payload: dict[str, Any] = {
        "group_by": group_by,
        "filter": filters,
        "grand_total": _cents(total),
    }
    scope = filters["category"] or name or "all expenses"
    if filters["category"] and name:
        scope = f"{name} in {scope}"
    headline = (
        f"Spending for {scope}{_dates_of(filters)}: {_cents(total)}"
        if name is None
        else f"{scope}{_dates_of(filters)}: {_cents(total)} spent in "
        f"{result['transaction_count']} transaction(s)"
    )
    if name is not None:
        payload["transactions"] = result["transaction_count"]
    if income is not None:
        payload |= {"income": _cents(income), "left_over": _cents(income - total)}
        headline += f", income {_cents(income)}, left over {_cents(income - total)}"
    if before is not None and earlier is not None:
        was = Decimal(before["grand_total"])
        payload["previous"] = {
            "start": earlier[0].isoformat(),
            "end": earlier[1].isoformat(),
            "grand_total": _cents(was),
        }
        headline += f"; a year earlier {_cents(was)}"
        if income_before is not None:
            left = _cents(income_before - was)
            payload["previous"] |= {"income": _cents(income_before), "left_over": left}
            headline += f" spent, income {_cents(income_before)}, left over {left}"
    headline += "."
    if (rest := result["no_tag"]) is not None:
        payload["no_tag"] = {
            "total": _cents(rest["total"]),
            "share_pct": rest["share_pct"],
            **compared(rest),
        }
        headline += f" No tag: {_cents(rest['total'])}."
    if (overlap := result["overlap"]) is not None:
        payload["overlap"] = {
            "transactions": overlap["transaction_count"],
            "most_tags": overlap["most_tags"],
            "total": _cents(overlap["total"]),
        }
        headline += (
            f" {overlap['transaction_count']} transaction(s) have more than one tag and count "
            f"under each, {_cents(overlap['total'])} beyond the total."
        )
    adjustments = result["balance_adjustments"]
    if adjustments is not None and adjustments["transaction_count"]:
        payload["balance_adjustments"] = {
            "category": adjustments["category"],
            "total": _cents(adjustments["total"]),
            "transactions": adjustments["transaction_count"],
        }
    # Cut before the fit, which measures the whole answer for each row it drops.
    rows = [row(g) for g in groups[:_SPENDING_REPORT_ROWS]]
    payload |= {"truncated": result["truncated"] or len(groups) > len(rows), "rows": rows}
    while rows and len(json.dumps(payload)) > _SPENDING_REPORT_CHARS:
        rows.pop()
        payload["truncated"] = True
    return presentation.three_tier(headline, payload, widget="spending")


def _dates_of(filters: dict[str, Any]) -> str:
    return _dates(filters["start"], filters["end"])


def _humanize_bucket(bucket: str) -> str:
    return bucket.replace("_", " ")


@audited_tool(
    kind="read",
    entity="networth",
    scope="read",
    meta=presentation.widget_meta("net-worth"),
    emits=Emits(payee=True),
)
async def net_worth(as_of: str | None = None, period: str | None = None) -> CallToolResult:
    """Net worth as a story, not just a number. Point mode (optional as_of,
    default today): assets, liabilities, per-account breakdown with method
    provenance. Series mode (period = 90d | 1y | all): adaptive-density
    series (weekly/monthly/quarterly — never raw daily; full resolution
    behind series_uri), the change over the period, and attribution — the
    delta decomposed by account class, buckets summing exactly to the
    change. all starts at the earliest ledger activity, at most ten years
    back. Renders as the net-worth widget in MCP Apps hosts. For ONE
    account's history use balance_history."""

    def op(session: Session) -> CallToolResult:
        from purser import networth as service

        today = clock.ledger_today()

        if period is None:
            result = service.net_worth_at(session, date.fromisoformat(as_of) if as_of else today)
            payload: dict[str, Any] = {
                "as_of": result["as_of"].isoformat(),
                "net_worth": _amount(result["net_worth"]),
                "assets": _amount(result["assets"]),
                "liabilities": _amount(result["liabilities"]),
                "breakdown": [
                    {"path": b["path"], "value": _amount(b["value"]), "method": b["method"]}
                    for b in result["breakdown"]
                ],
            }
            headline = (
                f"Net worth {_cents(result['net_worth'])} as of {payload['as_of']} "
                f"(assets {_cents(result['assets'])}, liabilities "
                f"{_cents(result['liabilities'])})."
            )
            return presentation.three_tier(headline, payload, widget="net-worth")

        # The resource resolves its `all` window with this same call, so the
        # series_uri serves at least the window summarized here and, for
        # `all`, exactly it (issue #343).
        start, today = named_net_worth_window(session, period, today=today)
        rows = service.series_sampled(session, start=start, end=today, max_points=20)
        first, current = rows[0], rows[-1]
        delta = current["net_worth"] - first["net_worth"]
        pct = (
            str((delta / first["net_worth"] * 100).quantize(Decimal("0.1")))
            if first["net_worth"] != 0
            else None
        )
        buckets = service.attribution(session, start=start, end=today)
        payload = {
            "current": _cents(current["net_worth"]),
            "change": {"period": period, "delta": _cents(delta), "pct": pct},
            "series": [
                {
                    "date": r["as_of"].isoformat(),
                    "assets": _cents(r["assets"]),
                    "liabilities": _cents(r["liabilities"]),
                    "net": _cents(r["net_worth"]),
                }
                for r in rows
            ],
            "attribution": [{"bucket": b["bucket"], "delta": _cents(b["delta"])} for b in buckets],
            "series_uri": "purser://net-worth/daily",
        }
        links = presentation.grafana_links("net-worth")
        if links:
            payload["links"] = links

        movers = ", ".join(
            f"{_humanize_bucket(b['bucket'])} {'+' if b['delta'] >= 0 else ''}{_cents(b['delta'])}"
            for b in buckets[:3]
        )
        sign = "+" if delta >= 0 else ""
        headline = (
            f"Net worth {payload['current']}, {sign}{_cents(delta)}"
            f"{f' ({sign}{pct}%)' if pct else ''} over {period}"
        )
        if movers:
            headline += f" — {movers}"
        headline += "."
        return presentation.three_tier(headline, payload, widget="net-worth")

    return await _run(op)


# The character budget the forecast payload is fitted to (guardrail 6, #354):
# 1,900 characters of JSON keeps it under the < 500-token target the contract
# tests measure as len(json.dumps(payload)) / 4, with room to spare.
_FORECAST_BUDGET_CHARS = 1900

# The bases an MCP forecast event names (decision 80): amounts a user or an
# agent supplied. An estimate's basis is the schedule's, one list_schedules
# away, and every key costs the fitted events; REST and the resource always
# carry basis.
# A card payment sized from its statement cycle (decision 136) also names
# where it sits in the cycle, which differs slot by slot: what remains of a
# closed statement, or the next statement projected to its close.
_SUPPLIED_BASES = frozenset(
    {"statement", "override", "statement_close", "cycle_to_date", "cycle_projection"}
)


def _cents(value: Decimal | None) -> str | None:
    """Presentation-tier money: cents precision (ledger stores NUMERIC(20,4);
    the extra places are always zero for USD and just burn token budget)."""
    return str(value.quantize(Decimal("0.01"))) if value is not None else None


def _fit_events(
    events: list[dict[str, Any]],
    *,
    low_index: int | None,
    materiality: Decimal | None,
    payload: dict[str, Any],
    budget: int = _FORECAST_BUDGET_CHARS,
) -> dict[str, Any]:
    """``payload`` with the chronological ``events`` fitted to ``budget``
    characters of JSON (#354, decision 77). It replaces a fixed count cap,
    which hid mid-size moves whenever ten larger ones were in range and could
    not see how long the names were.

    An event qualifies when |amount| >= ``materiality`` (every event when
    None). The event that produces the low (``low_index``) comes first,
    whatever it weighs: the headline names it. Qualifying events follow by
    |amount| descending, ties by date. They are added in that order while
    the serialized payload, ``omitted`` included, stays within ``budget``;
    the first that would overflow ends the fit, so the listed events are
    always the largest qualifying ones. They are presented in date order.

    ``truncated`` is true only when the budget left out a qualifying event.
    ``omitted`` ({count, net}) is present whenever any event is not listed,
    for either reason, so start_balance + Σ events.amount + omitted.net is
    end_balance."""
    amounts = [Decimal(e["amount"]) for e in events]

    def qualifies(i: int) -> bool:
        return materiality is None or abs(amounts[i]) >= materiality

    def build(kept: set[int]) -> dict[str, Any]:
        out = dict(payload)
        out["events"] = [events[i] for i in sorted(kept)]
        dropped = [i for i in range(len(events)) if i not in kept]
        out["truncated"] = any(qualifies(i) for i in dropped)
        if dropped:
            net = sum((amounts[i] for i in dropped), Decimal(0))
            out["omitted"] = {"count": len(dropped), "net": _cents(net)}
        return out

    ranked = sorted(
        (i for i in range(len(events)) if i == low_index or qualifies(i)),
        key=lambda i: (i != low_index, -abs(amounts[i]), events[i]["date"], i),
    )
    kept: set[int] = set()
    fitted = build(kept)
    for i in ranked:
        trial = build(kept | {i})
        if i != low_index and len(json.dumps(trial)) > budget:
            break
        kept.add(i)
        fitted = trial
    return fitted


def _materiality(raw: str | None) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"materiality must be a decimal string, got {raw!r}") from exc
    if not value.is_finite() or value < 0:
        raise ValueError(f"materiality must be a non-negative amount, got {raw!r}")
    return value


@audited_tool(
    kind="read",
    entity="forecast",
    scope="read",
    meta=presentation.widget_meta("forecast"),
    emits=Emits(
        payee=True,
        narrative=True,
        description=("events[].name", "schedules_ending[].name"),
        amount=("events[].amount",),
        balance=("events[].balance_after",),
    ),
)
async def forecast_balance(
    account: str, days: int = 30, materiality: str | None = None
) -> Annotated[CallToolResult, ForecastResult]:
    """Deterministic balance projection for one account with every move explained:
    never project one yourself. days is 1 to 365 (default 30). low is the
    projected minimum, end_balance the balance on the last day, and min_balance
    the account's floor (null when unset).

    events lists the largest movements that fit, always including the one that
    makes the low, each with the running balance_after. omitted {count, net} is
    the rest, so events is not every movement: start_balance + the listed
    amounts + omitted.net = end_balance. daily_uri, through read_series, is the
    full daily series. materiality (a decimal string) lists only movements at
    least that large.

    Read coverage before you explain the line: schedules_active == 0 means a
    flat line by construction, not a quiet month; suggestions_open is how many
    candidate schedules await a decision ; matches_pending how many instances
    are left out as already paid. opening_shortfall (only when true) says
    today's balance is already below the floor. schedules_ending names schedules
    whose last occurrence is inside the projection. amount_estimated and
    date_estimated mark estimates. Looking BACKWARD is balance_history(account,
    period).

    Details:

    The events array IS the chart: each entry carries the running balance_after,
    so the step line and the narration come from the same data. coverage says
    what the line is made of. matches_pending leaves instances out because the
    bank transaction of an open match proposal's payment is in the balance
    (matches_pending_net, their net, only when nonzero; list_unmatched names
    each one's proposed_posted_id and match on that pair confirms it). Events
    flagged projected are rule occurrences past the materialized horizon (no
    instance row yet); overdue ones are still due and land today. Schedule
    events carry certainty status and true-only amount_estimated/date_estimated
    flags (omitted flags mean false); the daily resource carries full evidence
    and original values. An event with basis 'statement' carries a card
    statement balance someone recorded (record_statement_balance) and one with
    'override' an amount the user set; 'statement_close' is a card payment whose
    statement has closed (what remains of it after credits since),
    'cycle_to_date' what is owed so far with no projection, and
    'cycle_projection' the next statement projected to its close (a card with a
    statement_close_day whose payment follows its statement). Without basis the
    amount is the schedule's own (fixed or an estimate — later card payments
    sized from the cycle are the average of past statements). opening_shortfall
    shows what the low on day 0 can hide when a deposit is due today.
    schedules_ending (present only when there are any) has last_date: income
    that stops there is why a later balance falls. Schedules that share a name
    are one entry, "Example Corp (3 schedules)", with the latest one's
    schedule_id and last_date. truncated is true when the budget, not
    materiality, left one out. daily_uri also reads with resources/read. Renders
    as the forecast widget in MCP Apps hosts."""

    def op(session: Session) -> CallToolResult:
        from purser import schedules as service

        horizon = service.validate_horizon(days)
        threshold = _materiality(materiality)
        from purser.feed.sync_window import start_forecast_snapshot

        start_forecast_snapshot(session)
        result = service.forecast_account(session, account_ref=account, horizon_days=horizon)
        fc = result["forecast"]
        path = result["account_path"]

        running = fc.start_balance
        events: list[dict[str, Any]] = []
        for day in fc.days:
            for event in day.events:
                running += event.amount
                events.append(
                    {
                        "date": day.date.isoformat(),
                        "name": event.label,
                        "amount": _cents(event.amount),
                        "balance_after": _cents(running),
                        "transaction_id": (
                            str(event.transaction_id) if event.transaction_id else None
                        ),
                        # Flags only when set — every key costs the fitted
                        # payload events (guardrail 6, #235).
                        **(
                            {
                                "certainty": {
                                    "status": event.certainty["status"],
                                    **{
                                        k: True
                                        for k in ("amount_estimated", "date_estimated")
                                        if event.certainty[k]
                                    },
                                }
                            }
                            if event.certainty
                            else {}
                        ),
                        **({"projected": True} if event.projected else {}),
                        **({"overdue": True} if event.overdue else {}),
                        # Only the amounts someone supplied (decision 80): the
                        # agent must be able to say where they came from.
                        **({"basis": event.basis} if event.basis in _SUPPLIED_BASES else {}),
                    }
                )

        minimum = min(fc.days, key=lambda d: d.balance)
        low_date = minimum.date.isoformat()
        # The event that produces the low: the last one on the low's day (a
        # low on day 0 with nothing landing there is the opening balance).
        low_index = next(
            (i for i in range(len(events) - 1, -1, -1) if events[i]["date"] == low_date), None
        )
        is_card = result["account_type"] == "credit_card"
        floor = fc.min_balance if fc.min_balance is not None else Decimal(0)
        coverage = dict(result["coverage"])
        if "matches_pending_net" in coverage:
            coverage["matches_pending_net"] = _cents(coverage["matches_pending_net"])
        base: dict[str, Any] = {
            "account": path,
            "as_of": fc.days[0].date.isoformat(),
            "horizon_days": horizon,
            "start_balance": _cents(fc.start_balance),
            "end_balance": _cents(fc.days[-1].balance),
            "min_balance": _cents(fc.min_balance),
            **({"is_credit_card": True} if is_card else {}),
            # The opening balance already under the floor (#1333): the
            # chart read's "below zero now". Only when true (guardrail 6).
            **({"opening_shortfall": True} if fc.opening_shortfall else {}),
            "low": {"date": low_date, "balance": _cents(minimum.balance)},
            "coverage": coverage,
            # Only when any ends (guardrail 6); the fitter counts its size.
            **(
                {
                    "schedules_ending": [
                        {
                            "schedule_id": str(e.schedule_id),
                            "name": e.name,
                            "last_date": e.last_date.isoformat(),
                        }
                        for e in result["schedules_ending"]
                    ]
                }
                if result["schedules_ending"]
                else {}
            ),
            "events": [],
            "truncated": False,
            "daily_uri": f"purser://forecast/{path}/{horizon}d",
        }
        links = presentation.grafana_links("upcoming-bills")
        if links:
            base["links"] = links
        payload = _fit_events(events, low_index=low_index, materiality=threshold, payload=base)

        causal = events[low_index] if low_index is not None else None
        notes = ""
        if coverage["matches_pending"]:
            net = coverage.get("matches_pending_net")
            notes = (
                f" {coverage['matches_pending']} instance(s)"
                f"{f' (net {net})' if net else ''} are left out as paid, pending "
                "confirmation of a proposed match (list_unmatched gives each one's "
                "proposed_posted_id; match confirms it)."
            )
        omitted = payload.get("omitted")
        if payload["truncated"] and omitted:
            notes += (
                f" {omitted['count']} more movement(s) (net {omitted['net']}) are not "
                "itemized; read_series(daily_uri) has every day."
            )
        if coverage["schedules_active"] == 0 and not events:
            # The chat's complaint (#235): "stays above its floor" with zero
            # events read as a calm month. Say what the line is.
            headline = (
                f"No schedules are modeled on {path}, so this projection is flat by "
                f"construction — the balance stays at {payload['start_balance']} for "
                f"{horizon} days only because nothing is expected."
            )
            if coverage["suggestions_open"]:
                headline += (
                    f" {coverage['suggestions_open']} suggestion(s) for this account await a "
                    "decision (list_suggestions)."
                )
            return presentation.three_tier(headline + notes, payload, widget="forecast")
        if is_card:
            headline = (
                f"{path} is projected to owe the most on {low_date}: {_cents(-minimum.balance)}."
            )
        elif minimum.balance < floor:
            headline = (
                f"{path} is projected to hit {payload['low']['balance']} "
                f"on {payload['low']['date']}"
            )
            if causal:
                headline += f" — {causal['name']} ({causal['amount']}) lands that day"
            headline += f"; the account floor is {floor}."
        else:
            headline = (
                f"{path} stays above its {floor} floor for the next {horizon} days; "
                f"projected low {payload['low']['balance']} on {payload['low']['date']}."
            )
        headline += (
            f" Modeled from {coverage['schedules_active']} schedule(s): "
            f"{coverage['instances']} instance(s), {coverage['projected']} projected."
        )
        return presentation.three_tier(headline + notes, payload, widget="forecast")

    return await _run(op)


@audited_tool(
    kind="read",
    entity="schedule",
    scope="read",
    meta=presentation.widget_meta("recurring"),
    emits=Emits(
        payee=True,
        narrative=True,
        amount=("items[].amount", "items[].monthly_equiv", "items[].last_change"),
    ),
)
async def list_recurring() -> Annotated[CallToolResult, RecurringResult]:
    """What am I paying every month, and what changed? Every active outflow
    schedule with an honest monthly_equiv (annual/semi-annual bills
    normalized), next due date, and last_change derived from confirmed-match
    price history. monthly_total/annualized_total/changes_12mo are computed
    server-side over ALL schedules — never sum rows yourself. items lists
    the largest monthly costs (truncated flag beyond); source is provenance
    only (manual, detected, agent), never a status. Only active schedules
    are listed; patterns awaiting a decision live in the suggestions inbox
    — suggestions_open counts them (list_suggestions kind=schedule).
    Renders as the recurring-radar widget in MCP Apps hosts."""

    def op(session: Session) -> CallToolResult:
        from purser import schedules as service

        payload = service.list_recurring(session)
        changes = payload["changes_12mo"]
        headline = (
            f"{payload['count']} recurring bills ≈ ${payload['monthly_total']}/mo "
            f"(${payload['annualized_total']}/yr)"
        )
        if changes["count"]:
            sign = "+" if not str(changes["delta"]).startswith("-") else ""
            headline += (
                f"; {changes['count']} price change(s) in 12mo ({sign}${changes['delta']}/mo)"
            )
        headline += "."
        return presentation.three_tier(headline, payload, widget="recurring")

    return await _run(op)


@audited_tool(
    kind="read",
    entity="system",
    scope="read",
    meta=presentation.widget_meta("digest"),
    emits=Emits(
        payee=True,
        narrative=True,
        description=(
            "transactions.notable[].description",
            "pendings_vanished.notable[].description",
            "matches[].name",
            "upcoming.items[].name",
        ),
        amount=(
            "transactions.notable[].amount",
            "pendings_vanished.notable[].amount",
            "matches[].amount",
            "matches[].variance",
            "upcoming.items[].amount",
            "price_changes[].delta",
            "suspect_true_ups[].amount",
            "splits_backed.lines[].amount",
            # A budget line's own figures, as budget_status withholds them;
            # the overage is the actual (an aggregate, kept) less the target,
            # so it goes with it (#979).
            "budget.lines[].budget",
            "budget.lines[].scheduled_remaining",
            "budget.lines[].overage",
        ),
    ),
)
async def whats_new(
    since_cursor: str | None = None, materiality: str | None = None
) -> Annotated[CallToolResult, WhatsNewResult]:
    """The morning brief: everything material since your last call in one compact
    payload. Pass the returned cursor as since_cursor on your next call to get
    only new material; a first call without one looks back 7 days. Transactions
    above materiality (default $50) are itemized. Every line carries its entity
    id, so you can drill in without a search. Narrate this in your own voice;
    the digest widget is the visual receipt.

    It covers new transactions, confirmed bill matches, subscription price
    changes, projected shortfalls, balance drift against the bank, pending
    transactions the bank dropped, stale and missing prices, budget lines over
    or projected to go over, matches Purser made or took back on its own, the
    week's expected bills, sync failures and the bank feed problems open now
    (repeated on every call until fixed).

    What the person must settle, tell them and change nothing yourself: a bank
    login to sign in to again (feed), or an account whose bank re-sent
    transactions with the opposite sign (sign_changes; its sign_change item in
    needs_attention says what to do). voided_pendings_posted names charges
    voided while pending that the bank has posted: the posted row counts.

    Details:

    What each part carries: new transactions (count/total, notable items above
    the materiality threshold), confirmed bill matches (variance breaches always
    itemized), subscription price changes, projected shortfalls, bank-reported
    balance drift against the ledger (each line names its basis: posted_only
    when that bank's balance leaves pending charges out, else pending_inclusive;
    pinned: true when an admin pinned that basis instead of it being learned),
    pending transactions the bank dropped without a usable bank posting
    (transfers needing review name the destination in review_transfer_to at any
    amount; retained_transfer_id identifies a transfer still in the register
    alongside any new bank transactions; other rows above the threshold are
    itemized), symbols entered in Purser whose price turned stale or that have
    none (stale_prices; record_price fixes one), feed positions the feed sends
    with no value that no recorded close prices (unpriced_holdings; record_price
    under the ticker values one, except one marked unpriceable: its feed symbol
    is no ticker, so no close can value it), brokerage accounts switched back to
    the feed whose holdings entered in Purser still count because no fetch has
    arrived since (open_manual_periods: check the connection or the account
    mapping), accounts whose bank re-sent transactions with the opposite sign
    (sign_changes), balance adjustments that equal what rows imported with the
    wrong sign produce (suspect_true_ups: the rows named may be backwards),
    charges voided while pending that the bank has posted
    (voided_pendings_posted: the posted row counts; void it if it should not),
    the active budget's spending lines that went over or are projected to
    (budget: a count and the largest overages, each with its period), bank
    transactions the import matched on its own to a split entry (splits_backed:
    a count and the largest, each with the split's transaction_id;
    get_transaction names its merge_id, unmerge undoes a wrong one), automatic
    matches taken back because the bank transaction turned out to be one side of
    a transfer (splits_unattached: it is back and a split_backing suggestion
    asks), the week's expected bills, sync failures, and bank feed problems open
    now (feed: logins that need the user to log in again at the bank, a
    connection whose SimpleFIN Bridge refused Purser's access (code con.access:
    renew it at the Bridge), accounts the bank fails to deliver, accounts whose
    bank balance has stopped updating)."""

    def op(session: Session) -> CallToolResult:
        from purser import digest as digest_service

        payload: dict[str, Any] = digest_service.whats_new(
            session,
            since_cursor=since_cursor,
            materiality=(
                Decimal(materiality) if materiality else digest_service.DEFAULT_MATERIALITY
            ),
        )
        parts: list[str] = []
        tx = payload["transactions"]
        if tx["count"]:
            parts.append(f"{tx['count']} new transaction(s) totaling ${tx['total']}")
        if payload["matches"]:
            parts.append(f"{len(payload['matches'])} bill(s) matched")
        for change in payload["price_changes"]:
            parts.append(f"{change['payee']} price change {change['delta']}")
        for flag in payload["forecast_flags"]:
            if flag.get("threshold_kind") == "credit_limit":
                peak = f" (peak owed {_cents(-Decimal(flag['low']))})" if flag.get("low") else ""
                parts.append(
                    f"{flag['account']} first projected over its credit limit on "
                    f"{flag['date']}{peak}"
                )
            else:
                low = f" (low {flag['low']})" if flag.get("low") else ""
                parts.append(f"{flag['account']} projected shortfall on {flag['date']}{low}")
        for drifted in payload["balance_drifts"]:
            basis = drifted.get("basis")
            pin = ", pinned" if drifted.get("pinned") else ""
            on = f" ({basis.replace('_', '-')} basis{pin})" if basis else ""
            parts.append(f"{drifted['account']} balance drift {drifted['delta']} vs bank{on}")
        vanished = payload["pendings_vanished"]
        if vanished["count"]:
            if any("retained_transfer_id" in line for line in vanished["notable"]):
                parts.append(
                    "Check the bank register against the retained transfer: both may count. "
                    "To undo its link, reopen any closed account and choose Unlink transfer."
                )
            elif any("review_transfer_to" in line for line in vanished["notable"]):
                parts.append(
                    "Check the posted bank transaction before assigning the original transfer "
                    "destination"
                )
            else:
                parts.append(f"{vanished['count']} pending transaction(s) dropped without posting")
        for stale in payload["stale_prices"]:
            since = stale.get("price_as_of")
            parts.append(
                f"{stale['symbol']} price stale since {since}"
                if since
                else f"{stale['symbol']} has no price"
            )
        for unpriced in payload["unpriced_holdings"]:
            parts.append(
                f"{unpriced['account']} {unpriced['symbol']} has no value and no ticker a price "
                "could be recorded for (the feed sent a description)"
                if unpriced.get("unpriceable")
                else f"{unpriced['account']} {unpriced['symbol']} has no price (the feed sends no "
                "value for it)"
            )
        for period in payload["open_manual_periods"]:
            parts.append(
                f"{period['account']} still shows the holdings entered in Purser: no feed fetch "
                f"since the switch back on {period['since']}"
            )
        for changed in payload["sign_changes"]:
            parts.append(
                f"{changed['account']}: the bank re-sent {changed['rows']} transaction(s) with "
                "the opposite sign — it may have changed how it signs amounts"
            )
        if payload["voided_pendings_posted"]:
            parts.append(
                f"{len(payload['voided_pendings_posted'])} charge(s) voided while pending have "
                "posted and count now: void the posted row if it should not count"
            )
        for suspect in payload["suspect_true_ups"]:
            parts.append(
                f"{suspect['account']} balance adjustment {suspect['amount']} is what "
                f"{len(suspect['transaction_ids'])} row(s) imported with the wrong sign "
                "would leave: check them"
            )
        budget = payload["budget"]
        if budget["count"]:
            top = budget["lines"][0]
            word = "over" if top["level"] == "over" else "projected over"
            parts.append(
                f"{budget['count']} budget line(s) over or projected to go over "
                f"(largest: {top['category']} {word} by {top['overage']} for {top['period']})"
            )
        backed = payload["splits_backed"]
        if backed["count"]:
            parts.append(f"{backed['count']} bank transaction(s) matched to a split entry")
        unattached = payload["splits_unattached"]
        if unattached["count"]:
            parts.append(
                f"{unattached['count']} automatic split entry match(es) taken back: the row looks "
                "like one side of a transfer; a suggestion asks"
            )
        upcoming = payload["upcoming"]
        if upcoming["count"]:
            parts.append(f"{upcoming['count']} bill(s) ≈ ${upcoming['total']} due this week")
        if payload["sync"]["failures"]:
            parts.append(f"{payload['sync']['failures']} sync failure(s)")
        feed = payload["feed"]
        for login in feed["needs_login"]:
            parts.append(f"{login['institution']} needs you to log in again (SimpleFIN Bridge)")
        for failing in feed["failing"]:
            parts.append(
                f"{failing['account']} could not be fetched completely ({failing['code']})"
            )
        for stale in feed["stale"]:
            parts.append(
                f"{stale['account']} has not updated since {stale['balance_date']} "
                f"({stale['days']} days)"
            )
        review_block = payload.get("review") or {}
        if review_block.get("needs_review"):
            from purser import review

            line = review.headline(
                {
                    "total": review_block["needs_review"],
                    review.REASON_UNCATEGORIZED: review_block.get("uncategorized", 0),
                    review.REASON_ADJUSTMENT: review_block.get("reconciliation_adjustments", 0),
                }
            )
            if line:
                parts.append(line)
        headline = ("; ".join(parts) + ".") if parts else "Quiet since your last check."
        return presentation.three_tier(headline, payload, widget="digest")

    return await _run(op)


_BALANCE_MOVER_CAP = 2


@audited_tool(
    kind="read",
    entity="account",
    scope="read",
    meta=presentation.widget_meta("balance-history"),
    emits=Emits(payee=True, amount=("movers[].amount",)),
)
async def balance_history(
    account: str,
    period: str = "90d",
    start: str | None = None,
    end: str | None = None,
) -> Annotated[CallToolResult, BalanceHistoryResult]:
    """One account's balance over time, in a single call. period = 30d | 90d
    | 1y | all (or pass start and end for an explicit window, which wins).
    Adaptive density chosen server-side and reported in `density` — 30d is a
    true daily series. `series`, `current`, `low` and `high` are the balance
    the account reports, by `method`: postings, or postings+holdings
    (brokerage: cash plus holdings market value). `low`/`high` are
    the lowest and highest END-OF-DAY balance over EVERY day with activity in
    the window (a transaction, and for brokerage a holdings snapshot), not
    just the returned points, so they stay true under
    downsampling, and the order of one day's rows (pay posted before its
    deductions) never creates one; `movers` names the biggest balance
    movements. Full per-transaction resolution is behind series_uri: the
    postings history, so for brokerage it is the cash alone and for a loan
    its postings. This is the historical counterpart to forecast_balance; for
    the whole portfolio use net_worth.
    Never reconstruct a balance series by walking transactions."""

    def op(session: Session) -> CallToolResult:
        from purser import balances as balance_service
        from purser import ledger as ledger_service
        from purser import networth as networth_service
        from purser.core import sampling

        target = ledger_service.resolve_account(session, account)
        if target.is_virtual:
            raise ledger_service.LedgerError(
                f"{target.path} is a category; balances apply to real accounts"
            )
        # The resource resolves its period segment with these same calls, so
        # the series_uri below always resolves (issue #289) and serves the
        # very window summarized here (issue #322).
        if start is not None and end is not None:
            window_start, window_end = explicit_balance_window(start, end)
            label = f"{window_start.isoformat()}..{window_end.isoformat()}"
            segment = balance_window_segment(window_start, window_end)
        else:
            window_start, window_end = named_balance_window(
                session, period, today=clock.ledger_today()
            )
            label = segment = period

        dates = sampling.sample_dates(
            window_start,
            window_end,
            intervals=balance_service.BALANCE_INTERVALS_DAYS,
            max_points=balance_service.BALANCE_MAX_POINTS,
        )
        series, method = networth_service.account_balance_series(session, target, dates=dates)
        points = {
            "dates": [d.isoformat() for d in dates],
            "balances": [_cents(series[d]) for d in dates],
        }
        opening, current = series[dates[0]], series[dates[-1]]
        delta = current - opening
        pct = str((delta / abs(opening) * 100).quantize(Decimal("0.1"))) if opening != 0 else None

        # On the series' own basis (decision 129): a brokerage or loan account
        # ranks its reported balance, not the postings store's cash.
        low, high = networth_service.account_window_extremes(
            session, target, start=window_start, end=window_end
        )
        rows, _truncated = balance_service.change_points(
            session, target.id, start=window_start, end=window_end
        )
        movers = balance_service.largest_moves(
            session,
            target.id,
            start=window_start,
            end=window_end,
            limit=_BALANCE_MOVER_CAP,
        )
        # Payee names are encrypted at rest and only the ORM's type decorator
        # decrypts them (decision 36) — resolve through the ORM, never by
        # joining payees in the raw SQL above.
        payees = _payees_for(session, [m.transaction_id for m in movers])

        payload: dict[str, Any] = {
            "account": target.path,
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "currency": target.currency.strip(),
            "method": method,
            "current": _cents(current),
            "change": {"period": label, "delta": _cents(delta), "pct": pct},
            "low": (
                {"date": low[0].isoformat(), "balance": _cents(low[1])} if low is not None else None
            ),
            "high": (
                {"date": high[0].isoformat(), "balance": _cents(high[1])}
                if high is not None
                else None
            ),
            "density": {
                "interval_days": (dates[-1] - dates[-2]).days if len(dates) > 1 else 0,
                "points": len(dates),
            },
            "transactions": len(rows),
            "series": points,
            "movers": [
                {
                    "date": m.date.isoformat(),
                    "payee": payees.get(m.transaction_id),
                    "amount": _cents(Decimal(m.delta)),
                    "transaction_id": str(m.transaction_id),
                }
                for m in movers
            ],
            "series_uri": f"purser://balance-history/{target.path}/{segment}",
        }

        sign = "+" if delta >= 0 else ""
        headline = (
            f"{target.path} is {payload['current']}, {sign}{_cents(delta)}"
            f"{f' ({sign}{pct}%)' if pct else ''} over {label}"
        )
        if low is not None and low[1] != current:
            headline += f" — low {_cents(low[1])} on {low[0].isoformat()}"
        if movers:
            top = movers[0]
            name = payees.get(top.transaction_id) or "a transaction"
            headline += (
                f"{';' if low is not None else ' —'} biggest move {name} "
                f"{_cents(Decimal(top.delta))} on {top.date.isoformat()}"
            )
        return presentation.three_tier(headline + ".", payload, widget="balance-history")

    return await _run(op)
