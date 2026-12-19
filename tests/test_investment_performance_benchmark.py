"""Opt-in measurement of the investment performance read (issue #1344).

RUN_RELEASE_BENCHMARK=1 uv run pytest tests/test_investment_performance_benchmark.py -s

Timings are evidence, not a wall-clock pass/fail threshold. Synthetic data
at the scale users bring, built by bulk inserts (positions, events, closes
and feed rows written directly, then projected once):

- S1: 10 hand-tracked accounts x 10 positions x 10 years of weekday closes,
  two transfers in a month, quarterly dividends and quarterly vests;
- S2: 3 feed accounts x 40 holdings x 5 years of daily snapshots, monthly
  transfers;
- S3: one account with a 25-year history before its feed (monthly change
  days, 10 positions) and then 2 years of daily feed snapshots (40 holdings);
- S4 (#1345, the mix over time): 4 feed accounts x 100 holdings x 10 years of
  daily snapshots (about 1.46 million rows), a cash row every weekday, and
  mixes for most holdings (blends, crypto types, the rest unclassified).

For each: the All and 1y reads of the whole scope (no breakdown, and by
account), each statement's time and rows, EXPLAIN (ANALYZE, BUFFERS) of the
holdings-set and share-event statements, the walk time, the solver time per
row, the peak memory of one read, and p50/p95 over the samples.

``test_measure_mix_history`` (#1345) times ``allocation.history`` on S1 and
S4: the chart over 1y and All, and on S4 the daily resource over All, each
with EXPLAIN (ANALYZE, BUFFERS) of the sets statement, the rows it returns,
the SQL and Python time of one read and p50/p95 over the samples.
"""

import json
import os
import statistics
import time
import tracemalloc
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event, insert, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from purser import ledger
from purser.core import ledger as core_ledger
from purser.core import performance as perf
from purser.holdings import projection
from purser.investments import series as inv
from purser.models import Account, HoldingsSnapshot, Position, PositionEvent, SecurityPrice
from tests.conftest import today

D = Decimal
SAMPLES = int(os.environ.get("BENCHMARK_SAMPLES", "20"))
pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_RELEASE_BENCHMARK"), reason="opt-in measurement"
)


def _weekdays(start: date, end: date) -> list[date]:
    out, day = [], start
    while day <= end:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _closes(session: Session, symbols: list[str], days: list[date]) -> None:
    rows = [
        {
            "symbol": symbol,
            "price_date": day,
            "source": "manual",
            "close": D(100) + D(i % 50) + D(k),
        }
        for k, symbol in enumerate(symbols)
        for i, day in enumerate(days)
    ]
    for at in range(0, len(rows), 20000):
        session.execute(insert(SecurityPrice), rows[at : at + 20000])


def _provider(session: Session, symbols: list[str], days: list[date], factor: str = "1") -> None:
    """Tiingo closes with total-return factors (decision 345), as the daily
    price job leaves them, for the holdings' own returns and a benchmark."""
    rows = [
        {
            "symbol": symbol,
            "price_date": day,
            "source": "tiingo",
            "close": D(100),
            "total_return_factor": None if i == 0 else D(factor),
        }
        for symbol in symbols
        for i, day in enumerate(days)
    ]
    for at in range(0, len(rows), 20000):
        session.execute(insert(SecurityPrice), rows[at : at + 20000])


def _account(session: Session, name: str, *, manual: bool) -> Account:
    account = ledger.create_account(
        session,
        name=name,
        type_="brokerage",
        path=f"assets.bench_{name.lower()}_{uuid.uuid4().hex[:6]}",
        actor_token_id=None,
    )
    if manual:
        ledger.update_account(
            session, account_id=account.id, holdings_source="manual", actor_token_id=None
        )
    session.flush()
    return account


def _build_s1(session: Session) -> list[Account]:
    end = today()
    start = end - timedelta(days=3650)
    days = _weekdays(start, end)
    checking = ledger.create_account(
        session,
        name="Bench checking",
        type_="checking",
        path=f"assets.benchchk_{uuid.uuid4().hex[:6]}",
        actor_token_id=None,
    )
    salary = ledger.ensure_category_path(session, "income.salary", actor_token_id=None)
    dividends = ledger.ensure_category_path(session, "income.dividends", actor_token_id=None)
    ledger.create_flat_transaction(
        session,
        account_ref=str(checking.id),
        category_ref=str(salary.id),
        amount=D("9000000"),
        date=start - timedelta(days=1),
        requested_status=core_ledger.Status.POSTED,
        token=None,
    )
    _provider(session, ["QBENCH"], [start - timedelta(days=30), *days], factor="1.0003")
    accounts = []
    for a in range(10):
        account = _account(session, f"S1A{a}", manual=True)
        accounts.append(account)
        symbols = [f"S1A{a}P{p}" for p in range(10)]
        _closes(session, symbols, days)
        _provider(session, symbols, days)
        events = []
        for p, symbol in enumerate(symbols):
            position = Position(account_id=account.id, symbol=symbol, opened_on=start)
            session.add(position)
            session.flush()
            events.append(
                {
                    "position_id": position.id,
                    "occurred_on": start,
                    "kind": "set_quantity",
                    "quantity": D(100),
                    "origin": "manual",
                }
            )
            if p == 0:
                for q in range(1, 40):
                    events.append(
                        {
                            "position_id": position.id,
                            "occurred_on": start + timedelta(days=91 * q),
                            "kind": "vest",
                            "quantity": D(5),
                            "price": D(100),
                            "gross_quantity": D(5),
                            "withheld_quantity": D(0),
                            "origin": "manual",
                        }
                    )
        session.execute(insert(PositionEvent), events)
        for m in range(120):
            for half in (1, 15):
                on = (start + timedelta(days=30 * m)).replace(day=half)
                if on > end:
                    continue
                ledger.create_transfer(
                    session,
                    from_account_ref=str(checking.id),
                    to_account_ref=str(account.id),
                    amount=D("500"),
                    date=on,
                    requested_status=core_ledger.Status.POSTED,
                    token=None,
                )
            if m % 3 == 0:
                ledger.create_flat_transaction(
                    session,
                    account_ref=str(account.id),
                    category_ref=str(dividends.id),
                    amount=D("80"),
                    date=start + timedelta(days=30 * m + 5),
                    requested_status=core_ledger.Status.POSTED,
                    token=None,
                )
        session.flush()
        projection.project_account(session, account, today=end)
        session.commit()
    return accounts


def _feed_rows(session: Session, account: Account, symbols: list[str], days: list[date]) -> None:
    rows = [
        {
            "account_id": account.id,
            "as_of": day,
            "symbol": symbol,
            "quantity": D(10),
            "market_value": D(1000) + D(i % 70),
            "source": "feed",
        }
        for symbol in symbols
        for i, day in enumerate(days)
    ]
    for at in range(0, len(rows), 20000):
        session.execute(insert(HoldingsSnapshot), rows[at : at + 20000])


def _build_s2(session: Session) -> list[Account]:
    end = today()
    start = end - timedelta(days=1826)
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    checking = ledger.create_account(
        session,
        name="Bench feed checking",
        type_="checking",
        path=f"assets.benchfchk_{uuid.uuid4().hex[:6]}",
        actor_token_id=None,
    )
    _provider(session, ["QBENCH"], [start - timedelta(days=30), *days], factor="1.0003")
    accounts = []
    for a in range(3):
        account = _account(session, f"S2F{a}", manual=False)
        accounts.append(account)
        _feed_rows(session, account, [f"S2F{a}H{h}" for h in range(40)], days)
        _provider(session, [f"S2F{a}H{h}" for h in range(40)], days)
        for m in range(60):
            ledger.create_transfer(
                session,
                from_account_ref=str(checking.id),
                to_account_ref=str(account.id),
                amount=D("700"),
                date=start + timedelta(days=30 * m + 1),
                requested_status=core_ledger.Status.POSTED,
                token=None,
            )
        session.commit()
    return accounts


def _build_s3(session: Session) -> list[Account]:
    end = today()
    feed_start = end - timedelta(days=730)
    start = feed_start - timedelta(days=365 * 25)
    _provider(
        session,
        ["QBENCH"],
        [start - timedelta(days=30) + timedelta(days=n) for n in range((end - start).days + 31)],
        factor="1.0003",
    )
    account = _account(session, "S3Q", manual=False)
    positions = []
    for p in range(10):
        position = Position(account_id=account.id, symbol=f"S3Q{p}", opened_on=start)
        session.add(position)
        positions.append(position)
    session.flush()
    rows = []
    for m in range(25 * 12):
        on = start + timedelta(days=30 * m)
        for p in range(10):
            rows.append(
                {
                    "position_id": positions[p].id,
                    "account_id": account.id,
                    "as_of": on,
                    "symbol": f"S3Q{p}",
                    "quantity": D(m + 1),
                    "market_value": D(10 * (m + 1)),
                    "price": D(10),
                    "price_as_of": on,
                    "source": "manual",
                }
            )
    session.execute(insert(HoldingsSnapshot), rows)
    _feed_rows(
        session,
        account,
        [f"S3Q{h}" for h in range(40)],
        [feed_start + timedelta(days=n) for n in range((end - feed_start).days + 1)],
    )
    session.commit()
    return [account]


def _build_s4(session: Session) -> list[Account]:
    """4 feed accounts x 100 holdings x 10 years of daily snapshots, a cash
    row every weekday, and mixes: 60 holdings an account blended, 10 typed
    crypto, 30 unclassified."""
    from purser.investments import allocation
    from purser.models import SecuritySetting

    end = today()
    start = end - timedelta(days=3650)
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    interest = ledger.ensure_category_path(session, "income.interest", actor_token_id=None)
    blends = (
        {"us_stocks": D(100)},
        {"us_stocks": D(54), "international_stocks": D(36), "bonds": D(9), "cash": D(1)},
        {"bonds": D(100)},
        {"international_stocks": D("62.5"), "real_estate": D("37.5")},
    )
    accounts = []
    for a in range(4):
        account = _account(session, f"S4F{a}", manual=False)
        accounts.append(account)
        symbols = [f"S4F{a}H{h}" for h in range(60)]
        coins = [f"S4F{a}C{h}-USD" for h in range(10)]
        unknown = [f"S4F{a}U{h}" for h in range(30)]
        _feed_rows(session, account, [*symbols, *coins, *unknown], days)
        for h, symbol in enumerate(symbols):
            allocation.set_mix(session, symbol=symbol, mix=blends[h % len(blends)], token=None)
        for coin in coins:
            session.add(SecuritySetting(symbol=coin, kind="crypto"))
        for day in _weekdays(start, end):
            ledger.create_flat_transaction(
                session,
                account_ref=str(account.id),
                category_ref=str(interest.id),
                amount=D("1.25"),
                date=day,
                requested_status=core_ledger.Status.POSTED,
                token=None,
            )
        session.commit()
    return accounts


class _Statements:
    """Each statement's text, parameters, time and rows during a read."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.seen: list[dict[str, Any]] = []

    def __enter__(self) -> "_Statements":
        event.listen(self.engine, "before_cursor_execute", self._before)
        event.listen(self.engine, "after_cursor_execute", self._after)
        return self

    def __exit__(self, *_exc: object) -> None:
        event.remove(self.engine, "before_cursor_execute", self._before)
        event.remove(self.engine, "after_cursor_execute", self._after)

    def _before(self, _conn: Any, _cursor: Any, statement: str, parameters: Any, *_a: Any) -> None:
        self.seen.append({"sql": statement, "params": parameters, "began": time.perf_counter()})

    def _after(self, _conn: Any, cursor: Any, *_a: Any) -> None:
        last = self.seen[-1]
        last["ms"] = round((time.perf_counter() - last.pop("began")) * 1000, 1)
        last["rows"] = cursor.rowcount


def _explain(session: Session, statement: dict[str, Any]) -> list[str]:
    raw = session.connection().connection
    with raw.cursor() as cursor:
        cursor.execute("EXPLAIN (ANALYZE, BUFFERS) " + statement["sql"], statement["params"])
        return [row[0] for row in cursor.fetchall()]


def _percentiles(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return {"p50": round(statistics.median(ordered), 1), "p95": round(p95, 1), "n": len(ordered)}


def _measure(session: Session, name: str, accounts: list[Account]) -> dict[str, Any]:
    end = today()
    ids = [a.id for a in accounts]
    first = min(d for d in inv.start_days(session, ids).values())
    results: dict[str, Any] = {"set": name}
    from purser.investments import performance as service

    for period in ("all", "1y"):
        for breakdown, samples in (("account", SAMPLES), ("holding", max(3, SAMPLES // 4))):
            totals = []
            for _ in range(samples):
                began = time.perf_counter()
                service.compute(
                    session, period=period, benchmarks=["QBENCH"], breakdown=breakdown, chart=True
                )
                totals.append((time.perf_counter() - began) * 1000)
                session.rollback()
            results[f"service/{period}/{breakdown}+benchmark+chart"] = {
                "total_ms": _percentiles(totals)
            }
            if os.environ.get("BENCHMARK_PROFILE") and breakdown == "holding":
                import cProfile
                import io
                import pstats

                profiler = cProfile.Profile()
                profiler.enable()
                service.compute(session, period=period, benchmarks=["QBENCH"], breakdown=breakdown)
                profiler.disable()
                buffer = io.StringIO()
                pstats.Stats(profiler, stream=buffer).sort_stats("cumulative").print_stats(25)
                results[f"service/{period}/holding/profile"] = buffer.getvalue().splitlines()[:45]
                session.rollback()
    for label, start in (("all", first + timedelta(days=1)), ("1y", end - timedelta(days=364))):
        for breakdown in ("none", "account"):
            totals: list[float] = []
            solver: list[float] = []
            for _ in range(SAMPLES):
                began = time.perf_counter()
                scope = inv.scope_series(session, inv.investment_accounts(session, ids), start, end)
                read = time.perf_counter()
                perf.figures(scope.series)
                if breakdown == "account":
                    for one in scope.accounts:
                        row_began = time.perf_counter()
                        perf.figures(perf.Series(one.days))
                        solver.append((time.perf_counter() - row_began) * 1000)
                totals.append((time.perf_counter() - began) * 1000)
                _ = read
                session.rollback()
            entry: dict[str, Any] = {"total_ms": _percentiles(totals)}
            if solver:
                entry["figures_per_account_row_ms"] = _percentiles(solver)
            results[f"{label}/{breakdown}"] = entry
        # One instrumented read: statements, the walk, the solver, memory.
        with _Statements(session.get_bind()) as statements:
            tracemalloc.start()
            began = time.perf_counter()
            scope = inv.scope_series(session, inv.investment_accounts(session, ids), start, end)
            read_ms = (time.perf_counter() - began) * 1000
            fig_began = time.perf_counter()
            fig = perf.figures(scope.series)
            figures_ms = (time.perf_counter() - fig_began) * 1000
            _size, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        sql_ms = sum(s.get("ms", 0) for s in statements.seen)
        if os.environ.get("BENCHMARK_PROFILE"):
            import cProfile
            import io
            import pstats

            profiler = cProfile.Profile()
            profiler.enable()
            inv.scope_series(session, inv.investment_accounts(session, ids), start, end)
            profiler.disable()
            buffer = io.StringIO()
            pstats.Stats(profiler, stream=buffer).sort_stats("tottime").print_stats(12)
            results[f"{label}/profile"] = buffer.getvalue().splitlines()[:40]
        results[f"{label}/detail"] = {
            "days": len(scope.series.days),
            "read_ms": round(read_ms, 1),
            "sql_ms": round(sql_ms, 1),
            "walk_ms": round(read_ms - sql_ms, 1),
            "figures_ms": round(figures_ms, 1),
            "your_return_basis": fig.your_return.basis,
            "peak_memory_mb": round(peak / 1e6, 1),
            "statements": [
                {
                    "first_line": s["sql"].strip().splitlines()[0][:90],
                    "ms": s.get("ms"),
                    "rows": s.get("rows"),
                }
                for s in statements.seen
            ],
        }
        heavy = [
            s
            for s in statements.seen
            if "holdings_floors" in s["sql"]
            or "position_events" in s["sql"]
            or ("holdings_snapshots" in s["sql"] and "manual" in str(s["params"]))
        ]
        results[f"{label}/explain"] = {
            s["sql"].strip().splitlines()[0][:60]: [
                line
                for line in _explain(session, s)
                if "Execution Time" in line
                or "Planning Time" in line
                or line.lstrip().startswith(
                    (
                        "->",
                        "GroupAggregate",
                        "Sort",
                        "HashAggregate",
                        "Hash Join",
                        "Index",
                        "Seq Scan",
                        "Nested",
                    )
                )
            ][:25]
            for s in heavy
        }
        session.rollback()
    return results


@pytest.mark.parametrize("name", ["S1", "S2", "S3"])
def test_measure(
    name: str, clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    import purser.config

    monkeypatch.setenv("PURSER_PRICE_PROVIDER", "tiingo")
    purser.config.get_settings.cache_clear()
    builders: dict[str, Callable[[Session], list[Account]]] = {
        "S1": _build_s1,
        "S2": _build_s2,
        "S3": _build_s3,
    }
    began = time.perf_counter()
    accounts = builders[name](db_session)
    built = round(time.perf_counter() - began, 1)
    # Statistics as a running instance has them: a bulk load leaves the
    # planner guessing until autovacuum's next analyze.
    db_session.execute(text("ANALYZE"))
    db_session.commit()
    results = _measure(db_session, name, accounts)
    results["build_s"] = built
    results["at"] = datetime.now(UTC).isoformat()
    out = os.environ.get("BENCHMARK_OUT")
    text_ = json.dumps(results, indent=1, default=str)
    if out:
        with open(out, "a") as handle:
            handle.write(text_ + "\n")
    print(text_)


@pytest.mark.parametrize("name", ["S1", "S2", "S3"])
def test_measure_balance_read(
    name: str, clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account page's balance read on a brokerage account (#1344 D2):
    the default window (1y, no forecast) and All, whole and the dashed
    line's share (``charts._put_in``), in milliseconds, for each scenario's
    first account."""
    import purser.config
    from purser import charts

    monkeypatch.setenv("PURSER_PRICE_PROVIDER", "tiingo")
    purser.config.get_settings.cache_clear()
    builders: dict[str, Callable[[Session], list[Account]]] = {
        "S1": _build_s1,
        "S2": _build_s2,
        "S3": _build_s3,
    }
    accounts = builders[name](db_session)
    db_session.execute(text("ANALYZE"))
    db_session.commit()
    account = accounts[0]
    results: dict[str, Any] = {"scenario": name, "account": account.name}
    for window in ("1y", "all"):
        whole: list[float] = []
        dashed: list[float] = []
        for _ in range(SAMPLES):
            began = time.perf_counter()
            chart = charts.balance_chart(db_session, account, history=window, forecast_days=None)
            whole.append((time.perf_counter() - began) * 1000)
            first = chart["points"][0]["date"]
            began = time.perf_counter()
            charts._put_in(db_session, account, first, today())
            dashed.append((time.perf_counter() - began) * 1000)
            db_session.rollback()
        results[window] = {"read": _percentiles(whole), "put_in": _percentiles(dashed)}
    out = os.environ.get("BENCHMARK_OUT")
    text_ = json.dumps(results, indent=1, default=str)
    if out:
        with open(out, "a") as handle:
            handle.write(text_ + "\n")
    print(text_)


@pytest.mark.parametrize("name", ["S1", "S4"])
def test_measure_mix_history(
    name: str, clean_db: None, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mix over time (#1345, plan 2.2): the chart over 1y and All, and
    on S4 the daily resource over All, on the whole scope."""
    import purser.config
    from purser.investments import allocation

    monkeypatch.setenv("PURSER_PRICE_PROVIDER", "tiingo")
    purser.config.get_settings.cache_clear()
    began = time.perf_counter()
    if name == "S1":
        _build_s1(db_session)
        for a in range(10):
            for p in range(0, 10, 2):  # half the positions classified
                allocation.set_mix(
                    db_session, symbol=f"S1A{a}P{p}", mix={"us_stocks": D(100)}, token=None
                )
        db_session.commit()
    else:
        _build_s4(db_session)
    built = round(time.perf_counter() - began, 1)
    db_session.execute(text("ANALYZE"))
    db_session.commit()
    rows = db_session.execute(text("SELECT count(*) FROM holdings_snapshots")).scalar_one()
    results: dict[str, Any] = {"set": name, "build_s": built, "snapshot_rows": rows}
    reads = [("chart/1y", "1y", False), ("chart/all", "all", False)]
    if name == "S4":
        reads.append(("daily/all", "all", True))
    for label, period, daily in reads:
        totals = []
        for _ in range(SAMPLES):
            began = time.perf_counter()
            found = allocation.history(db_session, period=period, daily=daily)
            totals.append((time.perf_counter() - began) * 1000)
            db_session.rollback()
        with _Statements(db_session.get_bind()) as statements:
            began = time.perf_counter()
            found = allocation.history(db_session, period=period, daily=daily)
            read_ms = (time.perf_counter() - began) * 1000
        sql_ms = sum(s.get("ms", 0) for s in statements.seen)
        sets = [s for s in statements.seen if "held" in s["sql"]]
        results[label] = {
            "total_ms": _percentiles(totals),
            "points": len(found.points),
            "read_ms": round(read_ms, 1),
            "sql_ms": round(sql_ms, 1),
            "python_ms": round(read_ms - sql_ms, 1),
            "statements": [
                {
                    "first_line": s["sql"].strip().splitlines()[0][:90],
                    "ms": s.get("ms"),
                    "rows": s.get("rows"),
                }
                for s in statements.seen
            ],
            "sets_explain": [
                line
                for line in _explain(db_session, sets[0])
                if "Execution Time" in line
                or "Planning Time" in line
                or "Buffers" in line
                or line.lstrip().startswith(
                    (
                        "->",
                        "GroupAggregate",
                        "Sort",
                        "HashAggregate",
                        "Hash Join",
                        "Index",
                        "Seq Scan",
                        "Nested",
                    )
                )
            ][:40]
            if sets
            else [],
        }
        db_session.rollback()
    results["at"] = datetime.now(UTC).isoformat()
    out = os.environ.get("BENCHMARK_OUT")
    text_ = json.dumps(results, indent=1, default=str)
    if out:
        with open(out, "a") as handle:
            handle.write(text_ + "\n")
    print(text_)
