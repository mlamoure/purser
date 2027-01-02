"""Effective dates for schedules whose timing varies, keyed by their RRULE slots."""

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Container, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import ColumnElement, Date, Row, Uuid, and_, column, func, or_, select, true, values
from sqlalchemy.orm import Session, aliased

from purser import clock
from purser.core import forecasting
from purser.models import InstanceCertainty, Match, Schedule, Transaction, TransactionVoid

MAX_DAYS = 14
DATE_OVERRIDE_NOTE = "Supplied override; confirmation evidence not supplied"


def date_pin(
    *,
    due: date,
    pinned: datetime | None,
    value: date | None,
    set_at: datetime | None,
    note: str | None,
) -> bool:
    """An existing transaction pin for the date, rather than another field."""
    return pinned is not None and due == value and (pinned == set_at or note == DATE_OVERRIDE_NOTE)


@dataclass(frozen=True)
class Window:
    due_date: date
    early_days: int
    late_days: int

    @property
    def through(self) -> date:
        return self.due_date + timedelta(days=self.late_days)

    def includes(self, day: date, *, minimum_days: int = 0) -> bool:
        delta = (day - self.due_date).days
        return -max(minimum_days, self.early_days) <= delta <= max(minimum_days, self.late_days)


def window(rrule: str, due: date, neighbors: Sequence[date]) -> Window:
    """Split each gap at its midpoint, with an exact tie going to the later day."""
    fields = forecasting._rrule_params(rrule)
    early = late = MAX_DAYS
    unit = {"DAILY": 1, "WEEKLY": 7}.get(fields["FREQ"])
    if unit is not None and not forecasting.is_once(rrule):
        gap = unit * int(fields.get("INTERVAL", "1"))
        early, late = min(early, gap // 2), min(late, (gap - 1) // 2)
    for neighbor in neighbors:
        gap = (neighbor - due).days
        if gap < 0:
            early = min(early, -gap // 2)
        elif gap > 0:
            late = min(late, (gap - 1) // 2)
    return Window(due, early, late)


@dataclass
class Timeline:
    rrule: str
    dtstart: date
    anchors: Mapping[date, date]
    held: Mapping[date, date]
    payments: Mapping[date, date] | None = None

    def __post_init__(self) -> None:
        self._rule = forecasting._rule(self.rrule, self.dtstart, cache=True)
        self._slots = sorted(self.anchors)
        self._windows: dict[date, Window] = {}
        shifts = [timedelta(0), *(day - slot for slot, day in self.anchors.items())]
        self._min_shift = min(shifts)
        self._max_shift = max(shifts)

    def due(self, slot: date) -> date:
        if slot in self.held:
            return self.held[slot]
        index = bisect_left(self._slots, slot)
        if index == 0:
            return slot
        anchor = self._slots[index - 1]
        return self.anchors[anchor] + (slot - anchor)

    def dates(self, start: date, end: date) -> dict[date, date]:
        """Return the rule slots that land in the effective range."""
        slots = self._rule.between(
            datetime.combine(self.first_possible_slot(start), time.min),
            datetime.combine(end - self._min_shift, time.max),
            inc=True,
        )
        projected = {slot.date(): self.due(slot.date()) for slot in slots}
        projected.update(self.held)
        return {slot: due for slot, due in projected.items() if start <= due <= end}

    def for_date(self, due: date) -> Window:
        if due in self._windows:
            return self._windows[due]
        limit = timedelta(days=2 * MAX_DAYS)
        neighbors = self.dates(due - limit, due + limit)
        # The next cycle starts from the paid date. The settled row keeps the
        # date it had when it was planned for history and variance.
        neighbors.update(self.payments or {})
        span = window(self.rrule, due, list(neighbors.values()))
        self._windows[due] = span
        return span

    def first_possible_slot(self, day: date) -> date:
        """Earliest nominal slot that could project on or after this day."""
        return day - self._max_shift

    def next_free(self, day: date, *, taken: Container[date | None] = ()) -> date | None:
        start = self.first_possible_slot(day)
        first = None
        for occurrence in self._rule.xafter(datetime.combine(start, time.min), inc=True):
            slot = occurrence.date()
            if first is not None and slot + self._min_shift >= first:
                break
            if slot not in taken and slot not in self.held and (due := self.due(slot)) >= day:
                first = due if first is None else min(first, due)
        return first


def certainty_date_chosen(
    due: date, set_at: datetime | None, history: Sequence[dict[str, Any]] | None
) -> bool:
    """Recognize explicit certainty dates, including dates set before opting in."""
    if set_at is None or not history:
        return False
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        when = item.get("at")
        if when is None or datetime.fromisoformat(when) > set_at:
            continue
        reason = item.get("reason")
        if reason == "edit" and index > 0:
            # A certainty value edit recorded the update and its ledger edit
            # together. A standalone note can follow an unrelated ledger edit.
            update = history[index - 1].get("reason")
            previous = item.get("date", {}).get("value")
            return update == "date_override" or (
                update == "certainty_update"
                and previous is not None
                and previous != due.isoformat()
            )
        return reason == "date_override"
    return False


def load(
    session: Session, schedules: Sequence[Schedule], *, history_since: date | None = None
) -> dict[UUID, Timeline]:
    """Read the open slots, nearby boundaries and their nearest earlier actual."""
    if not schedules:
        return {}
    anchors: dict[UUID, dict[date, date]] = defaultdict(dict)
    held: dict[UUID, dict[date, date]] = defaultdict(dict)
    payments: dict[UUID, dict[date, date]] = defaultdict(dict)
    rules = {s.id: forecasting._rule(s.rrule, s.dtstart, cache=True) for s in schedules}
    ids = list(rules)
    from_day = history_since or clock.ledger_today()
    relevant: ColumnElement[bool] = Transaction.status.in_(("expected", "pending"))
    if history_since is not None:
        # Preview also needs settled rows whose dates drifted into view from
        # nominal slots before the preview range.
        relevant = or_(relevant, Transaction.date >= history_since)
    oldest_relevant = dict(
        session.execute(
            select(Transaction.schedule_id, func.min(Transaction.occurrence_date))
            .where(
                Transaction.schedule_id.in_(ids),
                Transaction.occurrence_date.is_not(None),
                relevant,
                Transaction.superseded_by.is_(None),
            )
            .group_by(Transaction.schedule_id)
        ).all()
    )
    floors = {
        sid: min(from_day, oldest_relevant.get(sid) or from_day) - timedelta(days=2 * MAX_DAYS)
        for sid in ids
    }
    receipt = aliased(Transaction)
    revision = aliased(Transaction)
    active_void = (
        select(TransactionVoid.id)
        .where(
            TransactionVoid.head_id == Transaction.id,
            TransactionVoid.restored_at.is_(None),
        )
        .exists()
    )
    superseded_revision = select(revision.id).where(revision.reverses_id == Transaction.id).exists()
    stmt = (
        select(
            Transaction.schedule_id,
            Transaction.occurrence_date,
            Transaction.date,
            Transaction.status,
            Transaction.schedule_pinned_at,
            InstanceCertainty.date_state,
            InstanceCertainty.date_value,
            InstanceCertainty.date_set_at,
            InstanceCertainty.date_note,
            InstanceCertainty.history,
            Match.posted_id,
            receipt.date.label("receipt_day"),
            receipt.status.label("receipt_status"),
            active_void.label("voided"),
        )
        .outerjoin(InstanceCertainty, InstanceCertainty.transaction_id == Transaction.id)
        .outerjoin(Match, (Match.expected_id == Transaction.id) & (Match.state == "confirmed"))
        .outerjoin(receipt, receipt.id == Match.posted_id)
        .where(Transaction.occurrence_date.is_not(None), ~superseded_revision)
        .order_by(
            Transaction.occurrence_date.desc(),
            Transaction.status.in_(("expected", "pending")).desc(),
            Transaction.created_at.desc(),
            Transaction.id,
        )
    )
    rows = session.execute(
        stmt.where(
            or_(
                *(
                    and_(Transaction.schedule_id == sid, Transaction.occurrence_date >= floor)
                    for sid, floor in floors.items()
                )
            )
        )
    ).all()
    receipts = _receipt_days(session, rows)
    seen: set[tuple[UUID, date]] = set()
    for row in rows:
        sid, slot = row.schedule_id, row.occurrence_date
        assert sid is not None and slot is not None
        if (sid, slot) in seen:
            continue
        seen.add((sid, slot))
        chosen = row.date_value == row.date and (
            date_pin(
                due=row.date,
                pinned=row.schedule_pinned_at,
                value=row.date_value,
                set_at=row.date_set_at,
                note=row.date_note,
            )
            or certainty_date_chosen(row.date, row.date_set_at, row.history)
        )
        current_slot = datetime.combine(slot, time.min) in rules[sid]
        if (chosen and row.status in ("expected", "pending")) or (
            current_slot
            and (
                row.status != "expected"
                or (row.date_state == "confirmed" and row.date_value == row.date)
            )
        ):
            held[sid][slot] = row.date
        if not current_slot:
            continue
        if actual := _payment_day(row, receipts):
            anchors[sid][slot] = payments[sid][slot] = actual
        elif chosen and (row.status in ("expected", "pending") or row.posted_id is not None):
            anchors[sid][slot] = row.date

    # Fetch the predecessor for all schedules in one read. An obsolete
    # slot can be the newest historical payment after a rule edit, so
    # fall back to an indexed search restricted to the current rule's dates.
    first_days = {}
    limits = []
    for sid, rule in rules.items():
        first = next(iter(rule), None)
        if first is not None and floors[sid] > first.date():
            first_days[sid] = first.date()
            limits.append((sid, first.date(), floors[sid]))
    if limits:
        bounds = (
            values(
                column("owner", Uuid),
                column("first_day", Date),
                column("cutoff", Date),
            )
            .data(limits)
            .alias("timing_bounds")
        )
        possible_payment = or_(
            and_(Transaction.status == "posted", ~active_void),
            and_(Match.posted_id.is_not(None), receipt.status.in_(("posted", "void"))),
        )
        latest = (
            stmt.where(
                Transaction.schedule_id == bounds.c.owner,
                Transaction.occurrence_date >= bounds.c.first_day,
                Transaction.occurrence_date < bounds.c.cutoff,
                possible_payment,
            )
            .correlate(bounds)
            .limit(1)
            .lateral("latest_timing_anchor")
        )
        prior = session.execute(select(latest).select_from(bounds.join(latest, true()))).all()
        prior_payments = _receipt_days(session, prior)
        for row in prior:
            sid, slot = row.schedule_id, row.occurrence_date
            assert sid is not None and slot is not None
            if datetime.combine(slot, time.min) not in rules[sid]:
                eligible = [
                    day.date()
                    for day in rules[sid].between(
                        datetime.combine(first_days[sid], time.min),
                        datetime.combine(slot, time.min),
                        inc=True,
                    )
                ]
                if not eligible:
                    continue
                older = session.execute(
                    stmt.where(
                        Transaction.schedule_id == sid,
                        Transaction.occurrence_date.in_(eligible),
                        possible_payment,
                    ).limit(1)
                ).first()
                if older is None:
                    continue
                row = older
                slot = row.occurrence_date
                assert slot is not None
                prior_payments.update(_receipt_days(session, [row]))
            if actual := _payment_day(row, prior_payments):
                anchors[sid][slot] = payments[sid][slot] = actual
    return {
        schedule.id: Timeline(
            schedule.rrule,
            schedule.dtstart,
            anchors[schedule.id],
            held[schedule.id],
            payments[schedule.id],
        )
        for schedule in schedules
    }


def _receipt_days(session: Session, rows: Sequence[Row[Any]]) -> dict[UUID, date]:
    from purser import voids
    from purser.schedules import chain_heads

    receipts = {row.posted_id: row for row in rows if row.posted_id is not None}
    if not receipts:
        return {}
    heads = chain_heads(session, list(receipts))
    posted = {
        row.id: row.date
        for row in session.execute(
            select(Transaction.id, Transaction.date).where(
                Transaction.id.in_(set(heads.values())), Transaction.status == "posted"
            )
        )
    }
    voided = voids.voided_ids(session, set(posted))
    return {
        key: cast(date, row.receipt_day) if row.receipt_status == "void" else posted[heads[key]]
        for key, row in receipts.items()
        if heads[key] in posted and heads[key] not in voided
    }


def _payment_day(row: Row[Any], receipts: Mapping[UUID, date]) -> date | None:
    if row.voided:
        return None
    if row.status == "posted":
        return cast(date, row.date)
    return receipts.get(row.posted_id)


_PASS = "varying_schedule_timelines"


@contextmanager
def matching_pass(session: Session) -> Iterator[None]:
    if _PASS in session.info:
        yield
        return
    session.info[_PASS] = {}
    try:
        yield
    finally:
        session.info.pop(_PASS)


def calendar_for(session: Session, schedule: Schedule) -> Timeline:
    cache: dict[UUID, Timeline] | None = session.info.get(_PASS)
    if cache is None:
        return load(session, [schedule])[schedule.id]
    if schedule.id not in cache:
        cache.update(load(session, [schedule]))
    return cache[schedule.id]


def invalidate(session: Session, schedule_id: UUID) -> None:
    if cache := session.info.get(_PASS):
        cache.pop(schedule_id, None)


def window_for(
    session: Session,
    tx: Transaction,
    schedule: Schedule | None = None,
    *,
    timeline: Timeline | None = None,
) -> Window | None:
    if tx.entry_terms is not None:
        if "timing_early_days" in tx.entry_terms:
            return Window(
                tx.date, tx.entry_terms["timing_early_days"], tx.entry_terms["timing_late_days"]
            )
        return None
    if schedule is None and tx.schedule_id is not None:
        schedule = session.get(Schedule, tx.schedule_id)
    if schedule is None or not schedule.timing_varies:
        return None
    calendar = timeline or calendar_for(session, schedule)
    return calendar.for_date(tx.date)


def varying_owners(session: Session, rows: Iterable[Transaction]) -> dict[UUID, Schedule]:
    ids = {tx.schedule_id for tx in rows if tx.schedule_id is not None}
    if not ids:
        return {}
    return {
        schedule.id: schedule
        for schedule in session.scalars(
            select(Schedule).where(Schedule.id.in_(ids), Schedule.timing_varies.is_(True))
        )
    }


def next_windows(session: Session, schedules: Sequence[Schedule]) -> dict[UUID, Window]:
    varying = [s for s in schedules if s.timing_varies and s.next_due is not None]
    calendars = load(session, varying)
    return {s.id: calendars[s.id].for_date(s.next_due) for s in varying if s.next_due is not None}
