"""Pickable kinds, ledger resolvers and their tool catalog references."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import clock, ledger, occurrences, privacy, schedules, transaction_identity
from purser.agent_ui.errors import RequestError
from purser.agent_ui.schemas import (
    AccountAnchor,
    AllocationAnchor,
    Anchor,
    BreakdownAnchor,
    BudgetAnchor,
    ChartAnchor,
    FigureAnchor,
    HoldingAnchor,
    LotAnchor,
    PageAnchor,
    PerformanceAnchor,
    Ref,
    SaleAnchor,
    ScheduleAnchor,
    SellEstimateAnchor,
    TaxSummaryAnchor,
    TransactionAnchor,
)
from purser.investments import allocation
from purser.investments.allocation import ASSET_CLASS_NAMES
from purser.ledger.errors import LedgerError
from purser.models import (
    Account,
    Budget,
    BudgetLine,
    HoldingsCapture,
    HoldingsSnapshot,
    Lot,
    Position,
    Rule,
    Schedule,
)

if TYPE_CHECKING:
    from purser.core.performance import Rate
    from purser.investments import tax
    from purser.investments.allocation import AssetMix
    from purser.investments.performance import Result, Scope

type Facts = dict[str, Any]


@dataclass(frozen=True)
class Kind:
    anchor: type[Any]
    resolve: Callable[[Session, Any], Facts]
    template: str
    tools: tuple[str, ...]
    variables: frozenset[str] = frozenset({"label", "context", "tools"})
    # The write tools a change request names (#1341 2c), from
    # ``<template>.change.md``: its ``$changes``, empty in question mode.
    changes: tuple[str, ...] = ()


def _account_row(session: Session, account_id: UUID) -> Account:
    found = session.get(Account, account_id)
    if found is None:
        raise LedgerError("account not found")
    return found


def _category(session: Session, path: str) -> Account:
    category = ledger.resolve_account(session, path)
    if not category.is_virtual:
        raise LedgerError("category not found")
    return category


# Non-default display precision from the same en-US currency format the
# frontend's formatMoney uses. The server image does not include JavaScript.
_WHOLE_UNITS = {
    "ADP",
    "AFN",
    "ALL",
    "BIF",
    "BYR",
    "CLP",
    "COP",
    "DJF",
    "ESP",
    "GNF",
    "HUF",
    "IDR",
    "IQD",
    "IRR",
    "ISK",
    "ITL",
    "JPY",
    "KMF",
    "KPW",
    "KRW",
    "LAK",
    "LBP",
    "LUF",
    "MGA",
    "MGF",
    "MMK",
    "MRO",
    "PYG",
    "RWF",
    "SLL",
    "SOS",
    "STD",
    "SYP",
    "TMM",
    "TRL",
    "UGX",
    "UYI",
    "VND",
    "VUV",
    "XAF",
    "XOF",
    "XPF",
    "YER",
    "ZMK",
    "ZWD",
}
_EXTRA_PLACES = {"BHD": 3, "JOD": 3, "KWD": 3, "LYD": 3, "OMR": 3, "TND": 3, "CLF": 4, "UYW": 4}


def display_amount(amount: Decimal, currency: str) -> str:
    places = 0 if currency in _WHOLE_UNITS else _EXTRA_PLACES.get(currency, 2)
    shown = amount.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return f"{shown if shown else shown.copy_abs():.{places}f}"


def _transaction(session: Session, anchor: TransactionAnchor) -> Facts:
    from purser.api.transactions import TransactionOut

    tx = ledger.get_transaction(
        session, transaction_identity.resolve(session, anchor.transaction_id)
    )
    if anchor.account_id is not None:
        account = _account_row(session, anchor.account_id)
        if not any(
            posting.account_id == account.id
            or (account.is_virtual and posting.account.path.startswith(account.path + "."))
            for posting in tx.postings
        ):
            raise LedgerError("transaction not found on that account")
    from purser import memos

    row = TransactionOut.from_model(
        tx, perspective_account_id=anchor.account_id, memo=memos.effective(session, tx)
    )
    currency = next(
        (
            posting.account.currency.strip().upper()
            for posting in tx.postings
            if posting.account.path == row.account_path
        ),
        None,
    )
    return {
        "transaction_id": str(row.id),
        "name": row.payee or row.description or "Transaction",
        "payee": row.payee,
        "description": row.description,
        "memo": row.memo,
        "amount": display_amount(row.amount, currency)
        if row.amount is not None and currency is not None
        else None,
        "currency": currency,
        "date": row.date.isoformat(),
        "account": row.account_path,
    }


def _account(session: Session, anchor: AccountAnchor) -> Facts:
    account = _account_row(session, anchor.account_id)
    return {"name": account.name, "account": account.path}


def _budget(session: Session, anchor: BudgetAnchor) -> Facts:
    budget = session.get(Budget, anchor.budget_id)
    category = _category(session, anchor.category)
    if budget is None:
        raise LedgerError("budget not found")
    year = int(anchor.period[:4])
    month = int(anchor.period[5:]) if len(anchor.period) == 7 else 1
    beginning = date(year, month, 1)
    end = date(year, 12, 31) if len(anchor.period) == 4 else beginning
    lines = session.scalars(
        select(BudgetLine)
        .where(
            BudgetLine.budget_id == budget.id,
            BudgetLine.account_id == category.id,
            BudgetLine.effective_from <= end,
        )
        .order_by(BudgetLine.effective_from.desc())
    )
    for line in lines:
        if line.amount is not None:
            return {"name": category.name, "budget": budget.name, "period": anchor.period}
        if line.effective_from <= beginning:
            break
    raise LedgerError("budget line not found for that period")


def _schedule(session: Session, anchor: ScheduleAnchor) -> Facts:
    schedule = session.get(Schedule, anchor.schedule_id)
    if schedule is None:
        raise LedgerError("schedule not found")
    if anchor.occurrence_date is not None:
        occurrences.describe_slot(session, schedule_id=schedule.id, slot=anchor.occurrence_date)
    return {
        "name": schedules.display_label(schedule),
        "date": str(anchor.occurrence_date) if anchor.occurrence_date else None,
    }


_CHART_NAMES = {
    "balance_history": "Balance history",
    "forecast": "Forecast",
    "net_worth": "Net worth",
    "spending": "Spending",
    "budget": "Budget",
    "investment_performance": "Investment performance",
    "asset_mix": "Asset mix over time",
}
_CHART_MODES = {"value": "Value", "growth": "Growth %", "price": "Price"}


def _chart(session: Session, anchor: ChartAnchor) -> Facts:
    if anchor.chart == "investment_performance":
        return _performance_chart(session, anchor)
    if anchor.chart == "asset_mix":
        return _asset_mix_chart(session, anchor)
    account = _account_row(session, anchor.account_id) if anchor.account_id is not None else None
    category = _category(session, anchor.category) if anchor.category is not None else None
    budget = session.get(Budget, anchor.budget_id) if anchor.budget_id is not None else None
    if anchor.budget_id is not None and budget is None:
        raise LedgerError("budget not found")
    if not isinstance(anchor.range, str) and anchor.range.start > anchor.range.end:
        raise LedgerError("chart start is after its end")
    return {
        "name": _CHART_NAMES[anchor.chart],
        "account": account.path if account else None,
        "category": category.path if category else None,
        "budget": budget.name if budget else None,
        "range_label": anchor.range
        if isinstance(anchor.range, str)
        else f"{anchor.range.start} to {anchor.range.end}",
    }


def _page(_session: Session, anchor: PageAnchor) -> Facts:
    return {"name": anchor.title}


# ---------------------------------------------------------------------------
# Investment performance (#1344, decision 331): every figure is the
# service's, figured again when the request is sent, never the page's.
# ---------------------------------------------------------------------------

_GROUP_NAMES = {"brokerage": "Brokerage", "retirement": "Retirement", "other": "Other"}
_TAX_NAMES = {"taxable": "Taxable", "tax_deferred": "Tax-deferred", "tax_free": "Tax-free"}
_FIGURE_NAMES = {
    "your_gain": "Your gain",
    "your_return": "Your return",
    "benchmark_return": "Benchmark return",
    "investment_return": "Investment return",
    "gain_on_holding": "Your gain on it",
    "lot_return": "Lot total return",
}
_BREAKDOWN_NAMES = {
    "steps": "Where the change came from",
    "account": "By account",
    "holding": "By holding",
    "tax_treatment": "By tax type",
    "asset_class": "By asset class",
}
_STEP_NAMES = {
    "start": "Starting value",
    "joined": "Accounts that joined or left tracking",
    "added": "Money added, less withdrawals",
    "market": "Market gain",
    "income": "Dividends and other income",
    "fees": "Fees",
    "end": "Ending value",
}


def _scope_name(session: Session, scope: "Scope") -> str:
    account = session.get(Account, scope.account_id) if scope.account_id is not None else None
    if scope.group is not None:
        where = f"{_GROUP_NAMES[scope.group]} accounts"
    elif scope.tax_treatment is not None:
        where = f"{_TAX_NAMES[scope.tax_treatment]} accounts"
    elif account is not None:
        where = account.path
    else:
        where = "All investment accounts"
    if scope.symbol is None:
        return where
    if scope.lot_id is not None:
        return f"{scope.symbol} lot in {where}"
    return f"{scope.symbol} in {where}"


def _currency(scope: "Scope") -> str:
    return scope.accounts[0].currency.strip().upper() if scope.accounts else "USD"


def _rate(rate: "Rate | None") -> str | None:
    percent = rate.percent() if rate is not None else None
    if rate is None or percent is None:
        return None
    return f"{percent}%" + (" a year" if rate.basis == "yearly" else "")


def _compute(
    session: Session,
    anchor: PerformanceAnchor | ChartAnchor,
    *,
    lot_id: UUID | None = None,
    breakdown: str | None = None,
) -> "Result":
    from purser.investments import performance

    if isinstance(anchor, ChartAnchor):
        dates = anchor.range if not isinstance(anchor.range, str) else None
        period = anchor.range if isinstance(anchor.range, str) else None
        if period is not None and period not in performance.PERIODS:
            raise LedgerError(f"range must be one of {', '.join(performance.PERIODS)} or dates")
        start, end = (dates.start, dates.end) if dates is not None else (None, None)
    else:
        period, start, end = anchor.period, anchor.start, anchor.end
    return performance.compute(
        session,
        account_id=anchor.account_id,
        group=anchor.group,
        tax_treatment=anchor.tax_treatment,
        symbol=anchor.symbol,
        lot_id=lot_id,
        period=None if start is not None else period,
        start=start,
        end=end,
        benchmarks=anchor.benchmark,
        breakdown=breakdown,
    )


def _performance_facts(session: Session, result: "Result") -> Facts:
    return {
        "scope": _scope_name(session, result.scope),
        "dates": f"{result.start} to {result.end}",
        "compared_with": [b.label for b in result.benchmarks] or None,
        "currency": _currency(result.scope),
    }


def _figure(session: Session, anchor: FigureAnchor) -> Facts:
    figure = anchor.figure
    if (figure == "lot_return") != (anchor.lot_id is not None) and figure != "benchmark_return":
        raise LedgerError("lot_return is a lot's figure; a lot has lot_return and benchmark_return")
    if figure == "gain_on_holding" and anchor.symbol is None:
        raise LedgerError("gain_on_holding needs a holding: name its symbol")
    result = _compute(session, anchor, lot_id=anchor.lot_id)
    facts = _performance_facts(session, result)
    money = facts["currency"]
    fig, holding, lot = result.figures, result.holding, result.lot
    first = result.benchmarks[0] if result.benchmarks else None
    value: str | None = None
    reason: str | None = None
    rate: Rate | None
    # A lot has only its own figures (checked above); a holding has its own.
    if figure == "lot_return":
        assert lot is not None
        value, reason = _rate(lot.total_return), lot.total_return.reason
    elif figure == "gain_on_holding":
        assert holding is not None
        value = display_amount(holding.gain_on_it, money)
    elif figure == "your_gain":
        assert fig is not None
        value = display_amount(fig.gain, money)
    elif figure == "your_return":
        assert fig is not None
        rate = holding.row_return if holding is not None else fig.your_return
        value, reason = _rate(rate), rate.reason
    elif figure == "investment_return":
        assert fig is not None
        if holding is not None:  # a security's own total return
            value, reason = _rate(holding.security_return), holding.security_return.reason
        else:
            chain = fig.investment_return
            value, reason = _rate(chain.total), chain.total.reason
            facts["yearly"] = _rate(chain.yearly)
    else:  # benchmark_return
        if first is None:
            raise LedgerError("benchmark_return needs a benchmark")
        if holding is not None:
            rate, points = holding.benchmark_return, holding.security_vs_benchmark_points
        elif lot is not None:
            rate, points = lot.benchmark_return, None
        else:
            rate = first.figures.your_return if first.figures is not None else None
            points = first.figures.difference_points if first.figures is not None else None
        value = _rate(rate)
        reason = first.reason or (rate.reason if rate is not None else None)
        facts["versus_points"] = str(points) if points is not None else None
    name = _FIGURE_NAMES[figure]
    if figure == "benchmark_return" and first is not None:
        name = f"{name} ({first.label})"
    facts["name"] = name
    facts["value"] = value
    if value is None:
        facts["reason"] = reason
    return facts


def _breakdown(session: Session, anchor: BreakdownAnchor) -> Facts:
    if anchor.lot_id is not None:
        raise LedgerError("a lot has no breakdown")
    by = anchor.by
    if by != "steps" and anchor.symbol is not None:
        raise LedgerError("a holding has no breakdown by account, holding, tax type or asset class")
    result = _compute(session, anchor, breakdown=None if by == "steps" else by)
    facts = _performance_facts(session, result)
    facts["breakdown"] = _BREAKDOWN_NAMES[by]
    money = facts["currency"]
    if anchor.row is None:
        facts["name"] = _BREAKDOWN_NAMES[by]
        return facts
    if by == "steps":
        step = next((s for s in result.steps if s.kind == anchor.row), None)
        if step is None:
            raise LedgerError("that step is not in this breakdown")
        facts.update(name=_STEP_NAMES[step.kind], value=display_amount(step.amount, money))
        return facts
    row = next((r for r in result.rows if r.key == anchor.row), None)
    if row is None:
        raise LedgerError("that row is not in this breakdown")
    if row.kind == "tax_treatment":
        name = _TAX_NAMES.get(row.key, row.name)
    elif row.kind == "asset_class":
        name = ASSET_CLASS_NAMES[row.key]
    else:
        name = row.name
    facts.update(
        name=name,
        gain=display_amount(row.gain, money),
        your_return=_rate(row.your_return),
        end_value=display_amount(row.end_value, money),
        versus_points=str(row.vs_benchmark_points) if row.vs_benchmark_points is not None else None,
    )
    return facts


def _performance_chart(session: Session, anchor: ChartAnchor) -> Facts:
    if anchor.category is not None or anchor.budget_id is not None:
        raise LedgerError("the investment performance chart has no category or budget")
    result = _compute(session, anchor)
    facts = _performance_facts(session, result)
    facts.update(
        name=_CHART_NAMES[anchor.chart],
        range_label=facts.pop("dates"),
        shown=_CHART_MODES[anchor.mode] if anchor.mode is not None else None,
    )
    return facts


# ---------------------------------------------------------------------------
# Holdings and lots (#1341 step 2c, decision 331): the holding and the lot
# are read again when the request is sent, through the reads the pages use
# (the portfolio and the lots reads), never taken from the page.
# ---------------------------------------------------------------------------


def _plain(value: Decimal) -> str:
    return f"{value.normalize():f}" if value else "0"


def _benchmark(asked: list[str] | None) -> str | None:
    """The benchmark as the reads take it: none named, the first
    configured; an empty list, none."""
    if asked is None:
        from purser import appsettings

        return next(iter(appsettings.effective().price_benchmarks), None)
    return asked[0] if asked else None


def _where(account: Account | None, group: str | None, tax_treatment: str | None) -> str:
    """A holdings scope's name: an account's path, its tax type and account
    group's accounts, or every investment account."""
    if account is not None:
        return account.path
    if group is None and tax_treatment is None:
        return "All investment accounts"
    words = [
        _TAX_NAMES[tax_treatment] if tax_treatment else None,
        _GROUP_NAMES[group] if group else None,
    ]
    return " ".join(word for word in words if word) + " accounts"


def _holding(session: Session, anchor: HoldingAnchor) -> Facts:
    from purser.holdings.portfolio import portfolio

    # A tax type within an account group is the Investments page scoped to
    # the group and grouped by tax type; an account is its own scope.
    if anchor.account_id is not None and (anchor.group or anchor.tax_treatment):
        raise LedgerError("an account is its own scope: name no account group or tax type")
    if anchor.as_of is not None and anchor.as_of > clock.ledger_today():
        raise LedgerError("as_of cannot be after today")
    account = _account_row(session, anchor.account_id) if anchor.account_id else None
    if account is not None and account.type != "brokerage":
        raise LedgerError(f"{account.path} holds no investments")
    period = anchor.period
    benchmark = _benchmark(anchor.benchmark) if period is not None else None
    try:
        result = portfolio(
            session,
            group=anchor.group,
            account_id=anchor.account_id,
            group_by="tax_treatment" if anchor.tax_treatment is not None else "holding",
            period=period,
            benchmark=benchmark,
            as_of=anchor.as_of,
        )
    except ValueError as exc:  # a benchmark that is no symbol
        raise LedgerError(str(exc)) from None
    wanted = anchor.symbol.strip().upper()
    section = next(
        (
            s
            for s in result.sections
            if anchor.tax_treatment is None or s.key == anchor.tax_treatment
        ),
        None,
    )
    holding = next(
        (h for h in section.holdings if h.symbol.upper() == wanted) if section else iter(()),
        None,
    )
    if holding is None:
        raise LedgerError(f"{anchor.symbol} is not held there")
    where = _where(account, anchor.group, anchor.tax_treatment)
    money = holding.currency.strip().upper()

    def amount(value: Decimal | None) -> str | None:
        return display_amount(value, money) if value is not None else None

    facts: Facts = {
        "name": f"{holding.symbol} in {where}",
        "security": holding.name,
        "as_of": result.as_of.isoformat(),
        "shares": _plain(holding.quantity),
        "value": amount(holding.market_value),
        "cost_basis": amount(holding.cost_basis),
        "unrealized_gain": amount(holding.unrealized_gain),
        "short_term_gain": amount(holding.short_term_gain),
        "long_term_gain": amount(holding.long_term_gain),
        "weight": f"{holding.weight_pct}%" if holding.weight_pct is not None else None,
        "accounts": len(holding.account_ids) if account is None else None,
        "currency": money,
        "no_price": True if holding.no_price else None,
        # Where each account line's cost comes from (decision 365).
        "cost_source": sorted(
            {
                str(a.lines[p.line].line.cost_source)
                for a in result.accounts
                for p in holding.parts
                if p.account_id == a.account_id and a.lines[p.line].line.cost_source
            }
        )
        or None,
        "stale_price": True if holding.stale_price else None,
    }
    figures = holding.performance
    if figures is not None:
        facts.update(
            gain=amount(figures.gain),
            your_return=_rate(figures.your_return),
            added=amount(figures.added),
            versus_points=str(figures.vs_benchmark_points)
            if figures.vs_benchmark_points is not None
            else None,
            compared_with=[result.benchmark.name or result.benchmark.symbol]
            if result.benchmark
            else None,
            # Why there is no comparison: the benchmark's own reason
            # (``scope_only`` for the target mix, decision 374).
            benchmark_reason=result.benchmark.reason if result.benchmark else None,
            reason=figures.reason,
        )
    return facts


def _lot(session: Session, anchor: LotAnchor) -> Facts:
    from purser import appsettings
    from purser.api.lots import LotReadOut
    from purser.core import holdings as holdings_core
    from purser.holdings import lots as lot_service
    from purser.holdings import service as holdings
    from purser.investments import performance

    account = _account_row(session, anchor.account_id)
    try:
        symbol = holdings_core.normalize_symbol(anchor.symbol)
    except ValueError as exc:
        raise LedgerError(str(exc)) from None
    today = clock.ledger_today()
    stale_days = appsettings.effective().price_stale_days
    money = account.currency.strip().upper()
    if anchor.lot_id is None:
        position = session.scalars(
            select(Position).where(
                Position.account_id == account.id,
                Position.symbol == symbol,
                Position.closed_at.is_(None),
            )
        ).first()
        if position is None:
            raise LedgerError(f"{account.path} holds no {symbol} position")
        summary = lot_service.summary(session, position, today=today)
        if summary.unallocated <= 0 and summary.over_count > 0:
            # Lots beyond the feed's count (#1324): a sale whose closed
            # lots are not captured yet. Purser records no sale from it.
            return {
                "name": f"{symbol} lots beyond the count",
                "account": account.path,
                "shares": _plain(summary.over_count),
                "count": _plain(summary.quantity),
                "count_source": summary.count_source,
            }
        if summary.unallocated <= 0:
            raise LedgerError(f"every share of {symbol} is in a lot")
        state = holdings.position_state(session, position, stale_days=stale_days, today=today)
        value = holdings_core.valued(summary.unallocated, state.price).value
        return {
            "name": f"{symbol} not in a lot",
            "account": account.path,
            "shares": _plain(summary.unallocated),
            "value": display_amount(value, money) if value is not None else None,
            "currency": money,
        }
    lot = session.get(Lot, anchor.lot_id)
    position = session.get(Position, lot.position_id) if lot is not None else None
    if lot is None or position is None or position.account_id != account.id:
        raise LedgerError("lot not found in that account")
    if position.symbol != symbol:
        raise LedgerError(f"that lot is not a {symbol} lot")
    view = lot_service.lot_detail(session, lot.id).view
    state = holdings.position_state(session, position, stale_days=stale_days, today=today)
    shown = LotReadOut.from_current(view, state.price, today, withhold=False)
    chosen = _benchmark(anchor.benchmark)
    returns = performance.lot_returns(session, symbol, [view], chosen, today)[lot.id]

    def result_name(benchmark: str) -> str:
        return performance.TARGET_MIX_NAME if benchmark == performance.TARGET_MIX else benchmark

    def amount(value: Decimal | None) -> str | None:
        return display_amount(value, money) if value is not None else None

    return {
        "name": f"{symbol} lot of {lot.acquired_on}",
        "account": account.path,
        "status": shown.status,
        "acquired": lot.acquired_on.isoformat(),
        "acquisition": shown.acquisition,
        "plan": shown.plan,
        "shares": _plain(shown.remaining),
        "acquired_shares": _plain(shown.opened_quantity)
        if shown.opened_quantity is not None
        else None,
        "cost_basis": amount(shown.remaining_basis),
        "value": amount(shown.market_value),
        "unrealized_gain": amount(shown.unrealized_gain),
        "term": shown.term,
        "long_on": shown.long_on.isoformat() if shown.long_on else None,
        "total_return": _rate(returns.total_return),
        "benchmark_return": _rate(returns.benchmark_return),
        "benchmark_reason": returns.benchmark_return.reason
        if returns.benchmark_return is not None and returns.benchmark_return.value is None
        else None,
        "compared_with": [result_name(chosen)] if chosen else None,
        "currency": money,
    }


# ---------------------------------------------------------------------------
# Allocation (#1345, decisions 331 and 349): the mix is read again when the
# request is sent, through the read the Allocation tab uses, never taken from
# the page; each scope and day once per request.
# ---------------------------------------------------------------------------

_LOCATION_NAMES = {"tax_treatment": "By tax type", "group": "By account group"}
_COLUMN_NAMES = {**_TAX_NAMES, **_GROUP_NAMES}


@dataclass(frozen=True)
class _MixRead:
    answer: "AssetMix"
    scope: str
    currency: str


def _mix_read(session: Session, anchor: AllocationAnchor) -> _MixRead:
    """``allocation.mix`` for the anchor's scope and day, read once per
    transaction (until a mix is set): "Have Agent classify them" sends an
    anchor per fund, and twenty anchors on one scope are one portfolio
    pass."""
    from purser.investments import performance

    session.connection()  # begins the transaction the reads are kept for
    transaction = session.get_transaction()
    kept = session.info.get(allocation.MIX_READS)
    if kept is None or kept[0] is not transaction:
        kept = (transaction, {})
        session.info[allocation.MIX_READS] = kept
    reads: dict[tuple[Any, ...], _MixRead] = kept[1]
    key = (anchor.account_id, anchor.group, anchor.tax_treatment, anchor.as_of)
    if key not in reads:
        if anchor.as_of is not None and anchor.as_of > clock.ledger_today():
            raise LedgerError("as_of cannot be after today")
        scope = performance.scope_of(
            session,
            account_id=anchor.account_id,
            group=anchor.group,
            tax_treatment=anchor.tax_treatment,
        )
        account = session.get(Account, anchor.account_id) if anchor.account_id else None
        reads[key] = _MixRead(
            allocation.mix(
                session,
                account_id=anchor.account_id,
                group=anchor.group,
                tax_treatment=anchor.tax_treatment,
                as_of=anchor.as_of,
            ),
            _where(account, anchor.group, anchor.tax_treatment),
            _currency(scope),
        )
    return reads[key]


def _percent(share: Decimal | None) -> str | None:
    return f"{share}%" if share is not None else None


# What a drift is, beside a target in the facts (decision 373): a distance
# from the person's own target, never advice.
DRIFT_WORDS = "Drift is the share less the target, in points and in dollars"


def _target_words(target: allocation.Target) -> str:
    """A scope's target as one line: "US stocks 60%, Bonds 40% (set by you)"."""
    shares = ", ".join(
        f"{ASSET_CLASS_NAMES[c]} {format(w.normalize(), 'f')}%"
        for c, w in target.weights.items()
        if w
    )
    return f"{shares} (set by {'your agent' if target.origin == 'agent' else 'you'})"


def _drift(found: allocation.MixClass, money: str) -> dict[str, str]:
    """A class's target and drift, when the scope has a target (Unclassified
    never has one)."""
    if found.target_share is None:
        return {}
    out = {"target": f"{found.target_share}%"}
    if found.drift_points is not None:
        out["drift_points"] = str(found.drift_points)
    if found.drift_value is not None:
        out["drift_value"] = display_amount(found.drift_value, money)
    return out


# The views each optional field belongs to.
_VIEW_FIELDS = {
    "asset_class": ("mix", "location"),
    "location_by": ("location",),
    "symbol": ("unclassified",),
}


def _allocation(session: Session, anchor: AllocationAnchor) -> Facts:
    for name, views in _VIEW_FIELDS.items():
        if getattr(anchor, name) is not None and anchor.view not in views:
            raise LedgerError(f"{name} belongs to view {' or '.join(views)}")
    read = _mix_read(session, anchor)
    answer, money = read.answer, read.currency
    facts: Facts = {
        "scope": read.scope,
        "as_of": answer.as_of.isoformat(),
        "total": display_amount(answer.total, money),
        "currency": money,
        "mixes": allocation.TODAYS_MIXES,
    }
    classes = {c.asset_class: c for c in answer.classes}
    if anchor.asset_class is not None and anchor.asset_class not in classes:
        raise LedgerError("that class is not in this mix")
    if anchor.view == "mix":
        if answer.target is not None:
            facts["target_mix"] = _target_words(answer.target)
            facts["drift"] = DRIFT_WORDS
        if anchor.asset_class is None:
            facts["name"] = "Asset mix"
            facts["classes"] = [
                {
                    "class": ASSET_CLASS_NAMES[c.asset_class],
                    "value": display_amount(c.value, money),
                    "share": _percent(c.share),
                    **_drift(c, money),
                }
                for c in answer.classes
            ]
            return facts
        found = classes[anchor.asset_class]
        facts.update(
            name=ASSET_CLASS_NAMES[found.asset_class],
            shown="Asset mix",
            value=display_amount(found.value, money),
            share=_percent(found.share),
            holdings=found.holdings,
            **_drift(found, money),
        )
        return facts
    if anchor.view == "location":
        by = anchor.location_by or "tax_treatment"
        rows = getattr(answer.location, by)
        if anchor.asset_class is not None:
            rows = [r for r in rows if r.asset_class == anchor.asset_class]
        facts.update(
            name="Where each class sits",
            columns=_LOCATION_NAMES[by],
            grid=[
                {
                    "class": ASSET_CLASS_NAMES[r.asset_class],
                    **{_COLUMN_NAMES[c.key]: display_amount(c.value, money) for c in r.cells},
                }
                for r in rows
            ],
            column_totals={
                _COLUMN_NAMES[t.key]: display_amount(t.value, money)
                for t in answer.location.totals[by]
            },
        )
        if anchor.asset_class is not None:
            facts.update(name=ASSET_CLASS_NAMES[anchor.asset_class], shown="Where each class sits")
        return facts
    unclassified = answer.unclassified
    if anchor.symbol is None:
        facts.update(
            name="Unclassified",
            value=display_amount(unclassified.value, money),
            share=_percent(unclassified.share),
            holdings=len(unclassified.symbols),
        )
        return facts
    wanted = allocation.mix_key(anchor.symbol)
    fund = next((u for u in unclassified.symbols if allocation.mix_key(u.symbol) == wanted), None)
    if fund is None:
        raise LedgerError(f"{anchor.symbol.strip()} is not unclassified there")
    facts.update(
        name=f"{fund.symbol} (unclassified)",
        symbol=fund.symbol,
        security=fund.name if fund.name != fund.symbol else None,
        value=display_amount(fund.value, money),
    )
    return facts


def _asset_mix_chart(session: Session, anchor: ChartAnchor) -> Facts:
    from purser.investments import performance

    if (
        anchor.category is not None
        or anchor.budget_id is not None
        or anchor.symbol is not None
        or anchor.benchmark is not None
        or anchor.mode is not None
    ):
        raise LedgerError("the asset mix chart takes a scope and a range only")
    if isinstance(anchor.range, str):
        if anchor.range not in performance.PERIODS:
            raise LedgerError(f"range must be one of {', '.join(performance.PERIODS)} or dates")
        period, start, end = anchor.range, None, None
    else:
        period, start, end = None, anchor.range.start, anchor.range.end
    found = allocation.history(
        session,
        account_id=anchor.account_id,
        group=anchor.group,
        tax_treatment=anchor.tax_treatment,
        period=period,
        start=start,
        end=end,
    )
    account = session.get(Account, anchor.account_id) if anchor.account_id else None
    return {
        "name": _CHART_NAMES[anchor.chart],
        "scope": _where(account, anchor.group, anchor.tax_treatment),
        "range_label": f"{found.start} to {found.end}",
        "mixes": allocation.TODAYS_MIXES,
        "end_shares": {
            ASSET_CLASS_NAMES[c]: _percent(share) for c, share in found.end_shares.items()
        },
    }


# ---------------------------------------------------------------------------
# The Tax tab (#1346, decisions 331 and 369): every figure is the tax reads',
# read again when the request is sent. The tiles and the tables' totals are
# aggregates; a sale's and a holding row's figures are single amounts,
# withheld as the tax reads withhold them (``requests._safe_anchors``).
# ---------------------------------------------------------------------------

_UNSOLD_VIEWS = {"holding": "By holding", "lot": "By lot", "losses": "Losses only"}
# The turning-soon rows the facts list, as the card shows them first.
_SOON_SHOWN = 8


def _tax_sold(t: "dict[str, tax.TermTotal]", sales: int, money: str) -> Facts:
    """The Sold tile: the gain by term of the sales with both figures."""
    facts: Facts = {
        "value": display_amount(t["short"].realized_gain + t["long"].realized_gain, money),
        "short_term_gain": display_amount(t["short"].realized_gain, money),
        "long_term_gain": display_amount(t["long"].realized_gain, money),
        "sales": sales,
    }
    if t["unknown"].rows:
        facts["unknown_term_gain"] = display_amount(t["unknown"].realized_gain, money)
        facts["without_term"] = t["unknown"].rows
    if without := sum(x.without_gain for x in t.values()):
        facts["without_gain"] = without
    return facts


def _tax_lots(t: "tax.UnsoldTotals", money: str) -> Facts:
    """Not sold yet or the losses: the counted lots' gain by term."""
    return {
        "value": display_amount(t.short_term_gain + t.long_term_gain, money),
        "short_term_gain": display_amount(t.short_term_gain, money),
        "long_term_gain": display_amount(t.long_term_gain, money),
        "lots": t.rows,
    }


def _tax_income(found: Any, money: str) -> Facts:
    facts: Facts = {
        "value": display_amount(found.dividends + found.interest, money),
        "dividends": display_amount(found.dividends, money),
        "interest": display_amount(found.interest, money),
    }
    if found.uncategorized_rows:
        facts["uncategorized_rows"] = found.uncategorized_rows
    return facts


def _named(tile: Facts, figure: str) -> Facts:
    """A tile inside the whole tab's facts, its figure under its own name."""
    return {figure if key == "value" else key: value for key, value in tile.items()}


def _tax_left_out(found: "tax.Excluded") -> Facts:
    """What the lots' figures leave out, only what there is."""
    counts = {
        "holdings_with_shares_not_in_a_lot": len(found.not_in_lot),
        "holdings_whose_lots_exceed_the_count": len(found.over_count),
        "holdings_without_lots": found.without_lots,
        "lots_with_no_cost": found.no_cost_lots,
        "lots_with_no_price": found.no_price_lots,
    }
    return {key: n for key, n in counts.items() if n}


def _tax_feed(sales: "tax.Sales") -> list[Facts] | None:
    return [
        {
            "account": f.account.path,
            "lots_imported_as_of": f.lots_as_of.isoformat() if f.lots_as_of else None,
        }
        for f in sales.feed_accounts
    ] or None


def _tax_summary(session: Session, anchor: TaxSummaryAnchor) -> Facts:
    from purser.core import holdings as holdings_core
    from purser.investments import tax

    part = anchor.part
    if anchor.view is not None and part != "unsold_table":
        raise LedgerError("view belongs to part unsold_table")
    if part == "unsold_holding" and (anchor.account_id is None or anchor.group is not None):
        raise LedgerError("unsold_holding is one account's holding: name its account, no group")
    if (anchor.symbol is not None) != (part == "unsold_holding"):
        raise LedgerError("symbol belongs to part unsold_holding, which names one")
    today = clock.ledger_today()
    year = anchor.year if anchor.year is not None else today.year
    tax.check_year(year)
    scope = tax.scope(session, account_id=anchor.account_id, group=anchor.group)
    account = session.get(Account, anchor.account_id) if anchor.account_id else None
    # With no taxable account covered there is no currency to name; its
    # zero figures are still shown in dollars' precision.
    money = scope.covered[0].currency.strip().upper() if scope.covered else "USD"
    facts: Facts = {
        "scope": _where(account, anchor.group, tax.TAXABLE),
        "year": year,
        "as_of": today.isoformat(),
        "currency": money if scope.covered else None,
    }
    if part is None:
        found = tax.summary(session, scope, year, today)
        facts.update(
            name=f"Tax view for {year}",
            sold=_named(_tax_sold(found.sold.totals, found.sold.sales, money), "gain"),
            not_sold=_named(_tax_lots(found.not_sold, money), "gain"),
            income=_named(_tax_income(found.income, money), "total"),
            losses=_named(_tax_lots(found.losses, money), "gain"),
            turning_long=len(found.turning_long),
            left_out=[
                f"{a.name} ({_TAX_NAMES[a.tax_treatment or tax.TAXABLE].lower()})"
                for a in scope.left_out
            ]
            or None,
        )
        return facts
    if part in ("sold", "sold_table"):
        sales = tax.sales(session, scope, year)
        facts.update(name=f"Sold in {year}", lots_from_the_broker=_tax_feed(sales))
        if part == "sold":
            facts.update(_tax_sold(sales.totals, sales.sales, money))
            return facts
        facts.update(
            shown="Every sale",
            sales=sales.sales,
            rows=len(sales.rows),
            totals={
                term: {
                    "rows": t.rows,
                    "shares": _plain(t.quantity),
                    "proceeds": display_amount(t.proceeds, money),
                    "cost_basis": display_amount(t.cost_basis, money),
                    "gain": display_amount(t.realized_gain, money),
                    **(
                        {"wash_sale_adjustment": display_amount(t.wash_sale_adjustment, money)}
                        if t.wash_sale_adjustment
                        else {}
                    ),
                    **({"without_gain": t.without_gain} if t.without_gain else {}),
                }
                for term, t in sales.totals.items()
                if t.rows
            },
        )
        return facts
    if part == "income":
        facts.update(
            name=f"Dividends and interest in {year}",
            **_tax_income(tax.income(session, scope, year), money),
        )
        return facts
    unsold = tax.unsold(session, scope, today)
    if part == "unsold":
        facts.update(
            name="Not sold yet",
            **_tax_lots(tax.unsold_totals(r.lot for r in unsold.lots), money),
            left_out=_tax_left_out(tax.excluded(unsold)) or None,
        )
    elif part == "losses":
        facts.update(
            name="Losses you could use",
            **_tax_lots(tax.unsold_totals(r.lot for r in unsold.losses()), money),
        )
    elif part == "turning_long":
        soon = unsold.turning_long()
        facts.update(
            name="Turning long-term soon",
            lots=len(soon),
            soonest=[
                {
                    "symbol": r.symbol,
                    "account": r.account.path,
                    "shares": _plain(r.lot.quantity),
                    "long_from": r.lot.long_from.isoformat(),
                }
                for r in soon[:_SOON_SHOWN]
            ],
            more=len(soon) - _SOON_SHOWN if len(soon) > _SOON_SHOWN else None,
        )
    elif part == "unsold_table":
        view = anchor.view or "holding"
        counted = (
            [lot for h in unsold.holdings for lot in h.lots]
            if view == "holding"
            else [r.lot for r in (unsold.losses() if view == "losses" else unsold.lots)]
        )
        t = tax.unsold_totals(counted)
        facts.update(
            name="Not sold yet",
            shown=_UNSOLD_VIEWS[view],
            rows=len(unsold.holdings) if view == "holding" else t.rows,
            cost_basis=display_amount(t.cost_basis, money),
            lots_value=display_amount(t.value, money),
            short_term_gain=display_amount(t.short_term_gain, money),
            long_term_gain=display_amount(t.long_term_gain, money),
            left_out=_tax_left_out(tax.excluded(unsold)) or None,
        )
    else:  # unsold_holding: one account's row
        assert account is not None and anchor.symbol is not None
        try:
            symbol = holdings_core.normalize_symbol(anchor.symbol)
        except ValueError as exc:
            raise LedgerError(str(exc)) from None
        row = next(
            (h for h in unsold.holdings if h.account.id == account.id and h.symbol == symbol),
            None,
        )
        if row is None:
            raise LedgerError(f"{symbol} is not held in a taxable account there")

        def amount(value: Decimal | None) -> str | None:
            return display_amount(value, money) if value is not None else None

        facts.update(
            name=f"{symbol} in {account.path}",
            shown="Not sold yet",
            security=row.name if row.name and row.name != symbol else None,
            shares=_plain(row.quantity) if row.quantity is not None else None,
            value=amount(row.market_value),
            lots=len(row.lots),
            cost_basis=amount(row.lots_cost_basis),
            lots_value=amount(row.lots_value),
            short_term_gain=amount(row.short_term_gain),
            long_term_gain=amount(row.long_term_gain),
            not_in_lot=_plain(row.not_in_lot) if row.not_in_lot and row.lots else None,
            over_count=_plain(row.over_count) if row.over_count else None,
            lots_without_gain=row.lots_without_gain or None,
            # Which lots a sale draws: the account's method where its holdings
            # are entered in Purser (decision 370), else the broker's closed
            # lots name them (decision 366).
            lot_method=account.lot_method
            if account.holdings_source == "manual"
            else "the broker's closed lots decide",
        )
    return facts


def _sale(session: Session, anchor: SaleAnchor) -> Facts:
    from purser.investments import tax

    row = tax.sale(session, disposition_id=anchor.disposition_id, event_id=anchor.event_id)
    money = row.account.currency.strip().upper()

    def amount(value: Decimal | None) -> str | None:
        return display_amount(value, money) if value is not None else None

    capture = session.get(HoldingsCapture, row.capture_id) if row.capture_id else None
    return {
        "name": f"{_plain(row.quantity)} {row.symbol} sold {row.disposed_on}",
        "account": row.account.path,
        "symbol": row.symbol,
        "shares": _plain(row.quantity),
        "bought": row.acquired_on.isoformat() if row.acquired_on else None,
        "sold": row.disposed_on.isoformat(),
        "proceeds": amount(row.proceeds),
        "cost_basis": amount(row.cost_basis),
        "cost_source": row.cost_source,
        "gain": amount(row.realized_gain),
        "term": row.term,
        "wash_sale_adjustment": amount(row.wash_sale_adjustment)
        if row.wash_sale_adjustment
        else None,
        # Recorded in Purser (a sell event), or the broker's closed lot.
        "origin": row.origin,
        "captured_on": capture.as_of.isoformat() if capture is not None else None,
        "method": row.method,
        "event_id": str(row.event_id) if row.event_id else None,
        "account_closed": True if row.account.closed_at is not None else None,
        "currency": money,
    }


# "What if I sell" (#1347, decision 371): the scenario is estimated again
# when the request is sent; the lots used are listed up to this many.
_ESTIMATE_LOTS = 12
_METHOD_NAMES = {
    "fifo": "First bought",
    "lifo": "Last bought",
    "hifo": "Highest cost",
    "specific": "Lots named",
}
_ESTIMATE_NOTE = (
    "An estimate at the latest price: it records nothing. Purser estimates no tax; "
    "the broker's 1099-B is the filing record."
)


def _sell_estimate(session: Session, anchor: SellEstimateAnchor) -> Facts:
    from purser.holdings import service
    from purser.investments import tax

    position = service.get_position(session, anchor.position_id)
    account = _account_row(session, position.account_id)
    money = account.currency.strip().upper()
    base: Facts = {
        "name": f"What if I sell {_plain(Decimal(anchor.quantity))} {position.symbol}",
        "account": account.path,
        "account_name": account.name,
        "symbol": position.symbol,
        "shares": _plain(Decimal(anchor.quantity)),
        "currency": money,
    }
    pieces = (
        [
            (None if p.lot_id == "unallocated" else p.lot_id, Decimal(p.quantity))
            for p in anchor.lots
        ]
        if anchor.lots
        else None
    )
    try:
        found = tax.sell_estimate(
            session, position, quantity=Decimal(anchor.quantity), method=anchor.method, lots=pieces
        )
    except service.LotRuleError as exc:
        # The scenario no longer stands (a sale since, the lots changed):
        # the agent is told why, and the request still goes.
        return {**base, "estimate": str(exc)}

    def amount(value: Decimal | None) -> str | None:
        return display_amount(value, money) if value is not None else None

    def counted(value: Decimal) -> str | None:
        return _plain(value) if value else None

    terms = found.terms
    lots = [
        {
            "lot_id": str(p.lot_id),
            "acquired_on": p.acquired_on.isoformat(),
            "long_from": p.long_from.isoformat(),
            "plan": p.plan,
            "shares": _plain(p.quantity),
            "cost_basis": amount(p.cost_basis),
            "proceeds": amount(p.proceeds),
            "gain": amount(p.gain),
            "term": p.term,
        }
        for p in found.lots
    ]
    note = _ESTIMATE_NOTE
    if found.holdings_source == "feed":
        note += " The broker's own lot method decides which shares the real sale uses."
    return {
        **base,
        "holdings_source": found.holdings_source,
        "method": found.method,
        "method_name": _METHOD_NAMES[found.method],
        "estimated": _plain(found.estimated),
        "beyond_lots": counted(found.beyond_lots),
        "not_in_lot": counted(found.not_in_lot),
        "from_tomorrow": counted(found.from_tomorrow),
        "price": _plain(found.price) if found.price is not None else None,
        "price_as_of": found.price_as_of.isoformat() if found.price_as_of else None,
        "reason": found.reason,
        "proceeds": amount(found.proceeds),
        "cost_basis": amount(found.cost_basis),
        "gain": amount(found.gain),
        "short_term_gain": amount(terms["short"].gain) if terms is not None else None,
        "long_term_gain": amount(terms["long"].gain) if terms is not None else None,
        "no_basis_lots": found.no_basis_lots or None,
        "unallocated": (
            {
                "shares": _plain(found.unallocated.quantity),
                "proceeds": amount(found.unallocated.proceeds),
            }
            if found.unallocated is not None
            else None
        ),
        "lots": lots[:_ESTIMATE_LOTS],
        "lots_omitted": max(len(lots) - _ESTIMATE_LOTS, 0) or None,
        "as_of": found.as_of.isoformat(),
        "note": note,
    }


KINDS = {
    "transaction": Kind(
        TransactionAnchor,
        _transaction,
        "transaction",
        (
            "get_transaction",
            "get_transaction_history",
            "search_transactions",
            "update_transaction",
            "set_tags",
            "split_transaction",
            "void_transaction",
        ),
    ),
    "account": Kind(
        AccountAnchor,
        _account,
        "account",
        (
            "account_balance",
            "balance_history",
            "list_accounts",
            "update_account",
            "reconcile_account",
        ),
    ),
    "budget_line": Kind(
        BudgetAnchor,
        _budget,
        "budget_line",
        (
            "budget_status",
            "list_budgets",
            "save_budget",
            "spending_summary",
        ),
    ),
    "schedule_item": Kind(
        ScheduleAnchor,
        _schedule,
        "schedule_item",
        (
            "list_schedules",
            "get_schedule_occurrence",
            "update_schedule",
            "skip_instance",
            "reschedule_expected",
        ),
    ),
    "chart": Kind(
        ChartAnchor,
        _chart,
        "chart",
        (
            "balance_history",
            "forecast_balance",
            "net_worth",
            "spending_summary",
            "budget_status",
            "read_series",
        ),
    ),
    "page": Kind(PageAnchor, _page, "page", ("describe", "needs_attention")),
    "figure": Kind(
        FigureAnchor,
        _figure,
        "figure",
        ("investment_performance", "list_holdings", "list_lots", "realized_gains"),
    ),
    "performance_breakdown": Kind(
        BreakdownAnchor,
        _breakdown,
        "performance_breakdown",
        ("investment_performance", "list_holdings"),
    ),
    "holding": Kind(
        HoldingAnchor,
        _holding,
        "holding",
        (
            "list_holdings",
            "list_lots",
            "investment_performance",
            "realized_gains",
            "list_awards",
        ),
        variables=frozenset({"label", "context", "tools", "changes"}),
        changes=(
            "upsert_lots",
            "update_account",
            "update_award",
            "correct_lot_basis",
            "void_closed_lot",
            "record_sale",
            "reverse_position_event",
        ),
    ),
    "lot": Kind(
        LotAnchor,
        _lot,
        "lot",
        ("list_lots", "investment_performance", "realized_gains"),
        variables=frozenset({"label", "context", "tools", "changes"}),
        changes=(
            "upsert_lots",
            "correct_lot_basis",
            "void_lot",
            "void_closed_lot",
            "record_sale",
            "reverse_position_event",
        ),
    ),
    "allocation": Kind(
        AllocationAnchor,
        _allocation,
        "allocation",
        ("asset_mix", "list_holdings", "investment_performance", "read_series"),
        variables=frozenset({"label", "context", "tools", "changes"}),
        changes=("set_symbol_settings", "set_target_mix"),
    ),
    "tax_summary": Kind(
        TaxSummaryAnchor,
        _tax_summary,
        "tax_summary",
        ("tax_summary", "list_lots", "realized_gains", "list_holdings"),
        variables=frozenset({"label", "context", "tools", "changes"}),
        changes=("upsert_lots", "update_account"),
    ),
    "sale": Kind(
        SaleAnchor,
        _sale,
        "sale",
        ("tax_summary", "list_lots", "realized_gains"),
        variables=frozenset({"label", "context", "tools", "changes"}),
        changes=("reverse_position_event", "record_sale", "void_closed_lot", "upsert_lots"),
    ),
    # Question mode only: an estimate records nothing (decision 371).
    "sell_estimate": Kind(
        SellEstimateAnchor,
        _sell_estimate,
        "sell_estimate",
        ("sell_estimate", "list_lots", "tax_summary", "realized_gains"),
    ),
}

# The investment chart's read tools, in place of the other charts' (#1344).
_INVESTMENT_CHART_TOOLS = ("investment_performance", "list_holdings", "read_series")
# The mix over time's (#1345): the mix read and its series.
_ASSET_MIX_CHART_TOOLS = ("asset_mix", "read_series")

_PAGE_TOOLS = {
    "/": ("net_worth", "search_transactions"),
    "/accounts": ("list_accounts", "account_balance", "get_transaction"),
    "/transactions": ("search_transactions", "get_transaction"),
    "/budgets": ("list_budgets", "budget_status"),
    "/schedules": ("list_schedules", "get_schedule_occurrence"),
    "/spending": ("spending_summary",),
    "/investments": (
        "list_holdings",
        "investment_performance",
        "tax_summary",
        "asset_mix",
        "sell_estimate",
    ),
    "/settings/rules": ("list_rules",),
}


def tools_for(anchor: dict[str, Any]) -> tuple[str, ...]:
    base = KINDS[anchor["kind"]].tools
    if anchor["kind"] == "chart" and anchor["chart"] == "investment_performance":
        return _INVESTMENT_CHART_TOOLS
    if anchor["kind"] == "chart" and anchor["chart"] == "asset_mix":
        return _ASSET_MIX_CHART_TOOLS
    if anchor["kind"] == "page":
        route = anchor["route"]
        if route.startswith("/accounts/"):
            route = "/accounts"
        # Settings, Rules has a tab per kind (#1488): each reads the rules.
        if route.startswith("/settings/rules/"):
            route = "/settings/rules"
        return (*base, *_PAGE_TOOLS.get(route, ()))
    return base


def label(kind: str, facts: Facts) -> str:
    parts: tuple[Any, ...]
    if kind == "transaction":
        parts = (facts.get("name"), facts.get("amount"), facts.get("date"))
    elif kind == "budget_line":
        parts = (facts.get("name"), facts.get("period"))
    elif kind == "schedule_item":
        parts = (facts.get("name"), facts.get("date"))
    elif kind == "chart":
        parts = (
            facts.get("name"),
            facts.get("account")
            or facts.get("category")
            or facts.get("budget")
            or facts.get("scope"),
            facts.get("range_label"),
            facts.get("shown"),
        )
    elif kind == "figure":
        parts = (facts.get("name"), facts.get("value"), facts.get("scope"), facts.get("dates"))
    elif kind in ("holding", "lot"):
        parts = (facts.get("name"), facts.get("value"))
    elif kind == "tax_summary":
        # A holding row's name already says its account.
        scope = facts.get("scope")
        parts = (
            facts.get("name"),
            facts.get("value"),
            facts.get("shown"),
            scope if scope and scope not in str(facts.get("name")) else None,
        )
    elif kind == "sale":
        parts = (facts.get("name"), facts.get("gain"), facts.get("account"))
    elif kind == "sell_estimate":
        parts = (facts.get("name"), facts.get("method_name"), facts.get("account_name"))
    elif kind == "allocation":
        parts = (
            facts.get("name"),
            facts.get("value"),
            facts.get("shown"),
            facts.get("columns"),
            facts.get("scope"),
        )
    elif kind == "performance_breakdown":
        parts = (
            facts.get("name"),
            facts.get("value"),
            facts.get("breakdown") if facts.get("breakdown") != facts.get("name") else None,
            facts.get("scope"),
            facts.get("dates"),
        )
    else:
        parts = (facts.get("name"),)
    return " · ".join(str(part) for part in parts if part is not None)


def snapshot(session: Session, anchor: Anchor, index: int) -> dict[str, Any]:
    try:
        facts = KINDS[anchor.kind].resolve(session, anchor)
    except LedgerError as exc:
        raise RequestError(422, f"Anchor {index} ({anchor.kind}): {exc}") from None
    payload = anchor.model_dump(mode="json", exclude={"label"}, exclude_none=True)
    if anchor.kind == "transaction":
        payload["transaction_id"] = facts["transaction_id"]
    return {**payload, "label": label(anchor.kind, facts), "_facts": facts}


def schedule_label(name: str, withheld: set[str]) -> str:
    # The stored label can come from either a memo or a payee.
    if hidden := withheld & {privacy.DESCRIPTION, privacy.PAYEE}:
        privacy.note(left_out=hidden)
        return "Schedule"
    return name


def scrub_label_amounts(label: str, known: privacy.KnownAmounts | None = None) -> str:
    value = known.sub(label)[0] if known is not None else label
    scrubbed = privacy.scrub_amounts(value)
    if scrubbed != label:
        privacy.note(left_out={privacy.AMOUNT})
    return scrubbed


def ref_label(
    session: Session,
    ref: Ref,
    *,
    withheld: set[str] | None = None,
) -> tuple[Ref, str] | None:
    if ref.kind == "transaction":
        try:
            tx = ledger.get_transaction(session, transaction_identity.resolve(session, ref.id))
        except LedgerError:
            return None
        public = Ref(kind=ref.kind, id=transaction_identity.outward_id(tx))
        withheld = withheld or set()
        name = "Transaction"
        if tx.payee:
            if privacy.PAYEE not in withheld:
                name = tx.payee.label
            else:
                privacy.note(left_out={privacy.PAYEE})
        elif tx.description:
            if privacy.DESCRIPTION not in withheld:
                name = tx.description
            else:
                privacy.note(left_out={privacy.DESCRIPTION})
        if privacy.AMOUNT in withheld:
            name = scrub_label_amounts(
                name, privacy.KnownAmounts(posting.amount for posting in tx.postings)
            )
        return public, name
    if ref.kind in ("account", "category"):
        account = session.get(Account, ref.id)
        if account is None or account.is_virtual != (ref.kind == "category"):
            return None
        return ref, account.name
    if ref.kind == "holding":
        holding = session.get(Position, ref.id) or session.get(HoldingsSnapshot, ref.id)
        return (ref, holding.symbol) if holding is not None else None
    if ref.kind == "lot":
        lot = session.get(Lot, ref.id)
        position = session.get(Position, lot.position_id) if lot is not None else None
        if lot is None or position is None:
            return None
        return ref, f"{position.symbol} lot of {lot.acquired_on}"
    if ref.kind == "rule":
        rule = session.get(Rule, ref.id)
        return (ref, f"Rule {rule.id}") if rule is not None else None
    if ref.kind == "budget":
        budget = session.get(Budget, ref.id)
        if budget is None:
            return None
        if withheld and privacy.DESCRIPTION in withheld:
            privacy.note(left_out={privacy.DESCRIPTION})
            return ref, "Budget"
        return ref, budget.name
    schedule = session.get(Schedule, ref.id)
    if schedule is None:
        return None
    return ref, schedule_label(schedules.display_label(schedule), withheld or set())


def ref_account_name(session: Session, ref: Ref) -> str | None:
    """The register perspective for a same-named reference in an answer."""
    if ref.kind == "transaction":
        from purser.api.transactions import TransactionOut

        try:
            tx = ledger.get_transaction(session, transaction_identity.resolve(session, ref.id))
        except LedgerError:
            return None
        path = TransactionOut.from_model(tx).account_path
        return next((p.account.name for p in tx.postings if p.account.path == path), None)
    owner: Schedule | Position | HoldingsSnapshot | None
    if ref.kind == "schedule":
        owner = session.get(Schedule, ref.id)
    elif ref.kind == "holding":
        owner = session.get(Position, ref.id) or session.get(HoldingsSnapshot, ref.id)
    elif ref.kind == "lot":
        lot = session.get(Lot, ref.id)
        owner = session.get(Position, lot.position_id) if lot is not None else None
    else:
        return None
    account = session.get(Account, owner.account_id) if owner is not None else None
    return account.name if account is not None else None
