"""What a schedule's payments are, in one answer (#1900, DESIGN §6.1): the
amount, whether it is an estimate, and where it comes from in words. The
Bills & income list, the form's next three payments and every page that marks an
estimate read it here; the sizing itself is in ``purser.schedules`` and
``purser.cycles``.
"""

import itertools
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date as date_type
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import clock, cycles, due_entries, occurrences, schedule_timing, schedules
from purser.core import amounts
from purser.core import forecasting as core_forecasting
from purser.models import InstanceCertainty, InstanceStatement, Schedule, Transaction

# Amounts of zero that mean the schedule plans nothing, not that nothing is owed.
_NO_FIGURE = (amounts.NO_ESTIMATE, amounts.NO_HISTORY, amounts.NO_STATEMENT)


@dataclass(frozen=True)
class PlannedAmount:
    """One slot's figure by the schedule's rule. ``source_plain`` is
    ``source`` without its money, for a stored amount that has fallen behind
    the figure (``cycles.should_refresh``)."""

    amount: Decimal  # the schedule account's leg
    basis: str
    estimated: bool
    source: str
    source_plain: str

    def answer(self, stored: Decimal) -> tuple[bool, str]:
        """Whether a payment holding ``stored`` shows an estimate, and where
        that amount comes from. A row that waits for its next refresh gets the
        words without their money, and a statement that has closed is known
        only once the row carries its figure."""
        if stored == self.amount:
            return self.estimated, self.source
        behind = self.basis == core_forecasting.BASIS_STATEMENT_CLOSE
        return self.estimated or behind, self.source_plain


@dataclass(frozen=True)
class NextPayment:
    """A payment to come: ``amount`` is None when the schedule plans none,
    and ``source`` then says why."""

    slot: date_type
    date: date_type
    amount: Decimal | None
    estimated: bool
    source: str
    transaction_id: uuid.UUID | None = None


def _of_rule(
    slot: date_type, on: date_type, figure: PlannedAmount, tx_id: uuid.UUID | None = None
) -> NextPayment:
    """The payment the rule alone gives a slot."""
    nothing = figure.amount == 0 and figure.source in {s.text for s in _NO_FIGURE}
    return NextPayment(
        slot=slot,
        date=on,
        amount=None if nothing else figure.amount,
        estimated=figure.estimated and not nothing,
        source=figure.source,
        transaction_id=tx_id,
    )


def planned(
    session: Session,
    schedule: Schedule,
    slots: Iterable[date_type],
    *,
    plan: cycles.SchedulePlan | None = None,
    close_day: cycles.CloseDay = "card",
) -> dict[date_type, PlannedAmount]:
    """Each slot's figure by the rule. ``plan`` is the schedule's card plan
    when the caller already has it (it reads two years of the card's
    history), so a page of rows reads it once per schedule."""
    wanted = tuple(slots)
    if not wanted:
        return {}
    if plan is None or any(slot not in plan.figures for slot in wanted):
        plan = cycles.plan_schedule(session, schedule, extra_slots=wanted, close_day=close_day)
    if plan is not None:
        found = {
            slot: (plan.sign * figure.amount, figure.basis, figure.source)
            for slot in wanted
            if (figure := plan.figures.get(slot)) is not None
        }
    else:
        flat = schedules.legacy_estimate(session, schedule)
        found = dict.fromkeys(wanted, (flat.amount, flat.basis, flat.source))
    return {
        slot: PlannedAmount(
            amount=amount,
            basis=basis,
            estimated=source.estimated,
            source=source.text,
            source_plain=source.plain,
        )
        for slot, (amount, basis, source) in found.items()
    }


def figures(
    session: Session,
    rows: Sequence[Transaction],
    owners: Mapping[uuid.UUID, Schedule],
) -> dict[uuid.UUID, PlannedAmount]:
    """The rule's figure for each planned row of a list, by transaction id,
    reading each schedule's figures once. ``owners`` holds the rows' schedules;
    a row that is no plan is left out."""
    slots: dict[uuid.UUID, dict[uuid.UUID, date_type]] = {}
    for tx in rows:
        if due_entries.is_plan(tx) and tx.occurrence_date is not None:
            assert tx.schedule_id is not None
            slots.setdefault(tx.schedule_id, {})[tx.id] = tx.occurrence_date
    out: dict[uuid.UUID, PlannedAmount] = {}
    for schedule_id, wanted in slots.items():
        found = planned(session, owners[schedule_id], sorted(set(wanted.values())))
        out.update({tx_id: found[slot] for tx_id, slot in wanted.items() if slot in found})
    return out


def _free_slots(
    session: Session, schedule: Schedule, calendar: schedule_timing.Timeline | None
) -> Iterator[date_type]:
    """The rule's slots from today that hold no payment of any status."""
    today = clock.ledger_today()
    start = calendar.first_possible_slot(today) if calendar is not None else today
    if core_forecasting.is_once(schedule.rrule):
        start = min(start, schedule.dtstart)
    taken = set(
        session.scalars(
            select(Transaction.occurrence_date).where(
                Transaction.schedule_id == schedule.id, Transaction.occurrence_date >= start
            )
        )
    )
    for slot in core_forecasting.occurrences_after(
        schedule.rrule, dtstart=schedule.dtstart, day=start - date_type.resolution
    ):
        if slot not in taken and (
            calendar is None or (slot not in calendar.held and calendar.due(slot) >= today)
        ):
            yield slot


def _of_row(
    session: Session,
    schedule: Schedule,
    tx: Transaction,
    figure: PlannedAmount | None,
    statement: InstanceStatement | None,
    calendar: schedule_timing.Timeline | None,
    *,
    saving: bool,
) -> NextPayment | None:
    stored = next(
        (Decimal(p.amount) for p in tx.postings if p.account_id == schedule.account_id), None
    )
    slot = tx.occurrence_date
    if stored is None or slot is None or figure is None:
        return None
    row = session.get(InstanceCertainty, occurrences.evidence_id(session, tx))
    own = occurrences.own_amount(schedule, stored, row, tx=tx, statement=statement)
    moves = saving and own is None and tx.schedule_pinned_at is None
    on = calendar.due(slot) if moves and calendar is not None else tx.date
    if own is not None:
        return NextPayment(slot, on, stored, False, own.text, tx.id)
    if not moves and (stored or figure.amount):
        return NextPayment(slot, on, stored, *figure.answer(stored), tx.id)
    late = on < clock.ledger_today() and not core_forecasting.is_once(schedule.rrule)
    # Written on is asked of the rule as saved: ``schedule`` may be a form's.
    saved = session.get_one(Schedule, tx.schedule_id)
    if late and figure.amount == 0 and not schedules.written_on(session, saved, tx):
        return None  # the rule plans nothing for a day that has passed
    return _of_rule(slot, on, figure, tx.id)


def next_payments(
    session: Session,
    schedule: Schedule,
    count: int = 1,
    *,
    saving: bool = False,
    close_day: cycles.CloseDay = "card",
) -> list[NextPayment]:
    """The next ``count`` payments not made yet, late ones first, then the
    rule's free slots. A payment that already has a row shows that row's
    amount, with the words' money left out where the figure has moved on since.

    ``saving`` answers for a schedule about to be saved: ``schedule`` carries
    the new values and may not be in the session, and a row that saving would
    move shows where it would move to. ``close_day`` is then the closing day
    the card would be saved with."""
    calendar = (
        schedule_timing.load(session, [schedule])[schedule.id] if schedule.timing_varies else None
    )
    rows = schedules._live_instances(session, schedule)
    if saving:
        # A payment the new rule has no slot for goes, unless a person set it.
        slots = schedules._rule_slots(schedule)
        rows = [
            tx
            for tx in rows
            if tx.occurrence_date in slots
            or tx.schedule_pinned_at is not None
            or occurrences.protected(session, tx)
        ]
    plan = cycles.plan_schedule(
        session,
        schedule,
        extra_slots=tuple(tx.occurrence_date for tx in rows if tx.occurrence_date is not None),
        close_day=close_day,
    )
    figures = planned(
        session,
        schedule,
        [tx.occurrence_date for tx in rows if tx.occurrence_date is not None],
        plan=plan,
        close_day=close_day,
    )
    statements = schedules.statements_for(session, rows)
    out: list[NextPayment] = []
    for tx in rows:
        payment = _of_row(
            session,
            schedule,
            tx,
            figures.get(tx.occurrence_date) if tx.occurrence_date is not None else None,
            statements.get(tx.id),
            calendar,
            saving=saving,
        )
        if payment is not None:
            out.append(payment)
        if len(out) == count and not saving:
            break  # the rows come by date, which only a save can change
    out.sort(key=lambda p: p.date)
    if len(out) >= count:
        return out[:count]
    free = list(itertools.islice(_free_slots(session, schedule, calendar), count - len(out)))
    for slot, figure in planned(session, schedule, free, plan=plan, close_day=close_day).items():
        out.append(_of_rule(slot, calendar.due(slot) if calendar is not None else slot, figure))
    return sorted(out, key=lambda p: p.date)
