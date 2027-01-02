"""The account register's Today line and forecast, shared by REST and MCP."""

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import hand_entries, schedule_timing
from purser.core.forecasting import Forecast
from purser.db import id_in
from purser.feed.sync_window import ForecastUpdating, start_forecast_snapshot
from purser.ledger.accounts import resolve_account
from purser.ledger.errors import HistoryPageNotFull, LedgerError
from purser.ledger.tx_sort import SortDirection
from purser.models import Account, Transaction

RegisterView = Literal["annotated", "activity"]
RegisterSection = Literal["ahead", "history"]
RegisterState = Literal["recorded", "future_recorded", "waiting", "planned", "late", "void"]
ForecastState = Literal["off", "updating", "ready"]
DEFAULT_FORECAST_DAYS = 30


def default_forecast_days(account: Account) -> int:
    return 0 if account.is_virtual or account.closed_at else DEFAULT_FORECAST_DAYS


@dataclass(frozen=True)
class Activity:
    account: Account
    today: date
    days: int
    section: RegisterSection | None

    @property
    def end(self) -> date:
        return self.today + timedelta(days=self.days)


def activity_for(
    session: Session,
    view: RegisterView | None,
    account: str | None,
    today: date,
    days: int | None,
    section: RegisterSection | None = None,
) -> Activity | None:
    if view != "activity":
        return None
    if account is None:
        raise LedgerError("name an account for All activity")
    target = resolve_account(session, account)
    if target.is_virtual:
        raise LedgerError("All activity needs a real account")
    default = default_forecast_days(target)
    effective = default if days is None or default == 0 else days
    if effective:
        from purser.schedules import validate_horizon

        validate_horizon(effective)
    return Activity(target, today, effective, section)


def waiting_rows(
    session: Session,
    rows: list[Transaction],
    account: Account | None,
    today: date,
    section: RegisterSection | None = None,
) -> set[UUID]:
    """Find the expected rows still visible on their recorded dates."""
    from purser.ledger.tx_read import activity_history_clause

    if section == "ahead":
        return set()
    candidates = [row.id for row in rows if row.status == "expected" and row.date <= today]
    if section == "history" or not candidates:
        return set(candidates)
    return set(
        session.scalars(
            select(Transaction.id).where(
                id_in(Transaction.id, candidates), activity_history_clause(session, account, today)
            )
        )
    )


def late_rows(
    session: Session, rows: list[Transaction], today: date, waiting: set[UUID]
) -> set[UUID]:
    candidates = [
        row
        for row in rows
        if row.status == "expected" and row.date < today and row.id not in waiting
    ]
    owners = schedule_timing.varying_owners(session, candidates)
    calendars = schedule_timing.load(session, list(owners.values()))
    late: set[UUID] = set()
    for row in candidates:
        schedule = owners.get(row.schedule_id) if row.schedule_id else None
        window = (
            schedule_timing.window_for(
                session, row, schedule, timeline=calendars[schedule.id] if schedule else None
            )
            if schedule is not None or row.entry_terms is not None
            else None
        )
        if hand_entries.is_late(row, today, window=window):
            late.add(row.id)
    return late


def row_state(
    row: Transaction, today: date, *, late: bool, voided: bool = False, waiting: bool = False
) -> RegisterState:
    if row.status == "void" or voided:
        return "void"
    if row.status == "expected":
        if waiting:
            return "waiting"
        return "late" if late else "planned"
    return "future_recorded" if row.date > today else "recorded"


def wants_projection(view: RegisterView | None, section: RegisterSection | None, sort: str) -> bool:
    return view == "activity" and section != "history" and sort == "date"


def in_history(row: Transaction, today: date, waiting: set[UUID]) -> bool:
    return row.date <= today and (row.status != "expected" or row.id in waiting)


def today_index(
    rows: list[Transaction],
    today: date,
    waiting: set[UUID],
    *,
    limit: int,
    direction: SortDirection,
    first_page: bool,
) -> int | None:
    """Locate the seam, using the extra row to detect it at a page boundary."""
    if not rows:
        return 0 if first_page else None
    history_first = direction == "asc"
    for index, row in enumerate(rows):
        if in_history(row, today, waiting) != history_first:
            # The previous page owns a seam exactly between two pages.
            return index if index or first_page else None
    return len(rows) if len(rows) <= limit else None


@dataclass(frozen=True)
class DatePage:
    waiting: set[UUID]
    index: int | None
    needs_forecast: bool


def date_page(
    session: Session,
    activity: Activity,
    rows: list[Transaction],
    *,
    limit: int,
    direction: SortDirection,
    first_page: bool,
) -> DatePage:
    waiting = waiting_rows(session, rows, activity.account, activity.today)
    index = today_index(
        rows, activity.today, waiting, limit=limit, direction=direction, first_page=first_page
    )
    needs_forecast = index is not None or any(
        not in_history(row, activity.today, waiting) for row in rows[:limit]
    )
    return DatePage(waiting, index, needs_forecast)


@dataclass
class RegisterSnapshot:
    updating: bool = False

    def start(self, session: Session) -> None:
        try:
            start_forecast_snapshot(session)
        except ForecastUpdating:
            # The transaction's repeatable read is set up before the gate.
            # The rows are safe to read while the forecast is settling.
            self.updating = True


type SnapshotStart = Callable[[Session], None]


def search_snapshot[T](
    session: Session,
    read: Callable[[SnapshotStart | None, bool], T],
    *,
    projection: bool,
    try_history: bool,
    days: int | None,
) -> tuple[T, RegisterSnapshot]:
    snapshot = RegisterSnapshot()
    if try_history:
        try:
            return read(None, True), snapshot
        except HistoryPageNotFull:
            # The lookahead reached the seam. Read the mixed page once,
            # under the same snapshot as any forecast it needs.
            session.rollback()
    start = snapshot.start if projection and days != 0 else None
    return read(start, False), snapshot


@dataclass(frozen=True)
class Projection:
    date: date
    balance: Decimal


@dataclass(frozen=True)
class RegisterForecast:
    forecast_state: ForecastState
    today_balance: Decimal | None = None
    forecast_only_count: int | None = None
    rows: dict[UUID, Projection] = field(default_factory=dict)


def read_forecast(
    session: Session, activity: Activity, snapshot: RegisterSnapshot
) -> RegisterForecast:
    from purser import balances, networth, schedules
    from purser.ledger.tx_read import _selected

    if activity.days == 0:
        cash = networth.reported_balances(session, [activity.account.id])[
            activity.account.id
        ].postings
        return RegisterForecast("off", cash, 0)
    if snapshot.updating:
        return RegisterForecast("updating")

    result = schedules.forecast_account(
        session,
        account_ref=str(activity.account.id),
        horizon_days=activity.days,
        today=activity.today,
    )
    forecast: Forecast = result["forecast"]
    holdings_value: Decimal = result["holdings_value"]
    # Always use the full account block. Text, dates and paging only hide
    # displayed rows and cannot change what a row's balance means.
    selected = _selected(session, activity=replace(activity, section="ahead"), today=activity.today)
    assert selected is not None
    by_day: dict[date, list[UUID]] = defaultdict(list)
    for row_id, row_date in session.execute(
        selected.stmt.with_only_columns(Transaction.id, Transaction.date).order_by(
            *balances.transaction_order_asc(Transaction)
        )
    ):
        by_day[max(row_date, activity.today)].append(row_id)

    slots: set[tuple[UUID, date]] = set()
    projected: dict[UUID, Projection] = {}
    today_balance = forecast.start_balance - holdings_value
    for day in forecast.days:
        row_ids = by_day.get(day.date, ())
        row_amounts = dict.fromkeys(row_ids, Decimal(0))
        for event in day.events:
            if event.transaction_id in row_amounts:
                row_amounts[event.transaction_id] += event.amount
            if event.projected and event.schedule_id and event.occurrence_date:
                slots.add((event.schedule_id, event.occurrence_date))
        # Start from the forecast's value and walk back through its own
        # events. Moves with no row are already in the first row's opening.
        balance = day.balance - holdings_value
        for row_id in reversed(row_ids):
            projected[row_id] = Projection(day.date, balance)
            balance -= row_amounts[row_id]
        if day.date == activity.today:
            today_balance = balance
    return RegisterForecast("ready", today_balance, len(slots), projected)
