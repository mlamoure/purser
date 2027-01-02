"""Card payments sized from the statement cycle (#674, DESIGN §6, decision 136).

The I/O side of :mod:`purser.core.cycles`: it reads a credit card's
history and closing day, and sizes each payment slot of a card-payment
schedule. A schedule is *cycle-sized* when it is a transfer to a credit card
that has a closing day and the schedule sets ``payment_amount``.

Two more schedules have a figure per payment (#1900): one that pays a card's
current balance while the card has no closing day, and one estimated from the
same time last year. Every other schedule has one figure for all its payments
(``schedules.legacy_estimate``).

The statement balance is the balance on the closing day counted over POSTED
rows (a statement leaves pendings out), using the register's chain heads
(decision 37): a reversed row and its reversal both drop out. What remains to
be paid of it is less every credit since, PENDING ones too: the card's current
balance, which the next payment is sized from, already shows them (#1789).
"""

import uuid
from dataclasses import dataclass, replace
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from purser import clock
from purser.core import amounts
from purser.core import cycles as core_cycles
from purser.core import forecasting as core_forecasting
from purser.ledger import LedgerError
from purser.models import Account, Schedule

# A closing day a person is still typing, or the card's own.
CloseDay = int | Literal["card"] | None

# How far back a plan reads: a year for same-cycle-last-year, the widest
# later window, and a cycle of slack.
HISTORY_DAYS = 31 * (core_cycles.MAX_LATER_WINDOW + 2)
# A planned slot's neighbours in the rule are found within this many days of it.
_NEIGHBOUR_DAYS = 400
# A cycle-sized instance whose close has not passed is moved only when the
# plan differs by at least this share (or the slot's close has just passed):
# the projection drifts a little with every charge, and an audit row per card
# per night would say nothing.
REFRESH_SHARE = Decimal("0.05")
REFRESH_FLOOR = Decimal("1.00")


_HISTORY_SQL = text(
    """
WITH heads AS (
    SELECT t.id, t.date, t.status
    FROM transactions t
    WHERE t.status IN ('posted', 'pending')
      AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id)
)
SELECT h.date,
       SUM(p.amount) AS amount,
       bool_or(EXISTS (
           SELECT 1 FROM postings o JOIN accounts oa ON oa.id = o.account_id
           WHERE o.transaction_id = h.id AND o.account_id <> p.account_id
             AND NOT oa.is_virtual
       )) AS is_payment,
       h.date < CAST(:start AS DATE) AS before_start,
       h.status = 'pending' AS is_pending
FROM postings p
JOIN heads h ON h.id = p.transaction_id
WHERE p.account_id = CAST(:card AS UUID)
GROUP BY h.id, h.date, h.status
HAVING h.status = 'posted' OR SUM(p.amount) > 0
ORDER BY h.date
"""
)


def card_history(session: Session, card: Account, *, start: date_type) -> core_cycles.CardHistory:
    """The card's posted history from ``start`` on, with its balance before
    ``start`` and the day its history begins, and its pending credits."""
    opening = Decimal(0)
    rows: list[tuple[date_type, Decimal, bool]] = []
    pending: list[tuple[date_type, Decimal]] = []
    first: date_type | None = None
    for day, amount, is_payment, before_start, is_pending in session.execute(
        _HISTORY_SQL, {"card": str(card.id), "start": start}
    ):
        if is_pending:
            pending.append((day, Decimal(amount)))
            continue
        first = day if first is None else min(first, day)
        if before_start:
            opening += Decimal(amount)
        else:
            rows.append((day, Decimal(amount), bool(is_payment)))
    return core_cycles.CardHistory(
        start=start,
        opening=opening,
        rows=tuple(rows),
        first_activity=first,
        pending_credits=tuple(pending),
    )


def paid_card(session: Session, schedule: Schedule) -> Account | None:
    """The credit card a schedule with a payment setting pays."""
    if schedule.payment_amount is None or schedule.counterparty_account_id is None:
        return None
    card = session.get(Account, schedule.counterparty_account_id)
    return card if card is not None and card.type == "credit_card" else None


def sized_per_payment(schedule: Schedule) -> bool:
    """Whether the estimate basis itself gives every payment its own figure."""
    return (
        schedule.amount_type == "estimated"
        and schedule.estimate_basis == core_forecasting.EstimateBasis.SAME_TIME_LAST_YEAR.value
    )


def _owed(leg: Decimal | None) -> Decimal | None:
    """A schedule amount (the schedule account's leg, negative when it pays
    out) as the amount owed."""
    return None if leg is None else abs(Decimal(leg))


def _plan_settings(session: Session, schedule: Schedule, close_day: int) -> core_cycles.CyclePlan:
    from purser import schedules as schedules_service

    fallback = schedules_service.legacy_estimate(session, schedule)
    return core_cycles.CyclePlan(
        close_day=close_day,
        payment_amount=schedule.payment_amount or core_cycles.PAYMENT_STATEMENT_BALANCE,
        later_estimate=schedule.later_estimate or core_cycles.LATER_STATEMENT_AVERAGE,
        later_window=schedule.later_window or core_cycles.DEFAULT_LATER_WINDOW,
        fixed_amount=_owed(schedule.amount),
        fallback=abs(fallback.amount),
        # A later payment sized by a fixed amount for want of a statement.
        fallback_source=fallback.source if fallback.source.estimated else amounts.UNTIL_HISTORY,
    )


@dataclass(frozen=True)
class SchedulePlan:
    """Every planned payment of one schedule whose payments each have their
    own figure, as the schedule account's leg (negative when that account
    pays), with its basis. ``statement_cycle`` is False when no card statement
    sizes them."""

    schedule_id: uuid.UUID
    sign: int
    figures: dict[date_type, core_cycles.SlotFigure]
    statement_cycle: bool = True

    def exact(self, slot: date_type) -> bool:
        """Whether a planned row follows this figure to the cent. A figure
        that moves with each day's spending does not (``should_refresh``)."""
        figure = self.figures[slot]
        return (
            not self.statement_cycle
            or figure.basis in (core_cycles.BASIS_STATEMENT_CLOSE, core_cycles.BASIS_CYCLE_TO_DATE)
            or (
                figure.basis == core_cycles.BASIS_MINIMUM_DUE
                and figure.close is not None
                and figure.close <= clock.ledger_today()
            )
        )

    def amount(self, slot: date_type) -> Decimal | None:
        figure = self.figures.get(slot)
        return None if figure is None else self.sign * figure.amount

    def basis(self, slot: date_type) -> str | None:
        figure = self.figures.get(slot)
        return None if figure is None else figure.basis

    def paid(self, slot: date_type) -> bool:
        """Whether the slot is zero because its closed statement was paid."""
        figure = self.figures.get(slot)
        return figure is not None and figure.paid


def _rule_slots(schedule: Schedule, start: date_type, end: date_type) -> list[date_type]:
    return core_forecasting.expand_rrule(
        schedule.rrule, dtstart=schedule.dtstart, start=start, end=end
    )


def _answered_slots(session: Session, schedule: Schedule) -> frozenset[date_type]:
    """The slots whose payment is no longer only planned: entered, matched or
    skipped, or planned with a bank row proposed for it. A slot one live plan
    still waits on is not among them, whatever older rows it has."""
    from purser.matching import LIVE_MATCH_STATES

    rows = session.execute(
        text(
            "SELECT t.occurrence_date, bool_or(t.status = 'expected' AND t.superseded_by IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM matches m WHERE m.expected_id = t.id"
            " AND m.state = ANY(:states))) AS waiting"
            " FROM transactions t WHERE t.schedule_id = CAST(:s AS UUID)"
            " AND t.occurrence_date IS NOT NULL GROUP BY t.occurrence_date"
        ),
        {"s": str(schedule.id), "states": list(LIVE_MATCH_STATES)},
    )
    return frozenset(slot for slot, waiting in rows if not waiting)


def _held_slots(session: Session, schedule: Schedule) -> dict[date_type, Decimal]:
    """The planned slots with a bank transaction proposed for them, and that
    transaction's size (the same on the card and the paying account)."""
    from purser.matching import LIVE_MATCH_STATES

    rows = session.execute(
        text(
            "SELECT t.occurrence_date, MAX(ABS(p.amount)) FROM transactions t"
            " JOIN matches m ON m.expected_id = t.id AND m.state = ANY(:states)"
            " JOIN postings p ON p.transaction_id = m.posted_id"
            " AND p.account_id IN (CAST(:account AS UUID), CAST(:card AS UUID))"
            " WHERE t.schedule_id = CAST(:s AS UUID) AND t.status = 'expected'"
            " AND t.superseded_by IS NULL AND t.occurrence_date IS NOT NULL"
            " GROUP BY t.occurrence_date"
        ),
        {
            "s": str(schedule.id),
            "states": list(LIVE_MATCH_STATES),
            "account": str(schedule.account_id),
            "card": str(schedule.counterparty_account_id),
        },
    )
    return {slot: Decimal(amount) for slot, amount in rows}


def _not_on_the_card_yet(
    session: Session, schedule: Schedule, card: Account, today: date_type
) -> tuple[tuple[date_type, Decimal], ...]:
    """The payments of this schedule that left the paying account and are not
    in the card's balance yet, as (date, size) (#1800).

    A match names one bank transaction, often the paying account's; the card's
    own can come days later. It has come when the named transaction posts to
    the card (one linked transfer), or when it pairs as a transfer with a
    transaction on the card (DESIGN 5.11). A match still proposed waits as
    long as it is open. A confirmed one waits for the transfer window: after
    that the card's balance is taken as it stands."""
    from purser import appsettings, lineage, transfers

    named = {
        row
        for (row,) in session.execute(
            text(
                "SELECT m.posted_id FROM matches m"
                " JOIN transactions t ON t.id = m.expected_id"
                " JOIN transactions b ON b.id = m.posted_id"
                " WHERE t.schedule_id = CAST(:s AS UUID)"
                " AND ((m.state = 'proposed' AND t.status = 'expected' AND t.superseded_by IS NULL)"
                " OR (m.state = 'confirmed' AND b.date >= CAST(:since AS DATE)))"
            ),
            {
                "s": str(schedule.id),
                "since": today - timedelta(days=appsettings.transfer_window_days()),
            },
        )
    }
    if not named:
        return ()
    heads = sorted(set(lineage.current_rows(session, named).values()))
    waiting = session.execute(
        text(
            "SELECT t.id, t.date, -SUM(p.amount) FROM transactions t"
            " JOIN postings p ON p.transaction_id = t.id"
            " AND p.account_id = CAST(:account AS UUID)"
            " WHERE t.id = ANY(:heads) AND t.status IN ('pending', 'posted')"
            " AND t.superseded_by IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM postings c WHERE c.transaction_id = t.id"
            " AND c.account_id = CAST(:card AS UUID))"
            " GROUP BY t.id, t.date HAVING SUM(p.amount) < 0 ORDER BY t.date, t.id"
        ),
        {"heads": heads, "account": str(schedule.account_id), "card": str(card.id)},
    ).all()
    if not waiting:
        return ()
    sides: dict[uuid.UUID, list[uuid.UUID]] = {}
    for _, outgoing, incoming in transfers.candidate_pairs(
        session, amounts={Decimal(amount) for _, _, amount in waiting}
    ):
        if any(leg.account_id == card.id for leg in incoming.postings):
            sides.setdefault(outgoing.id, []).append(incoming.id)
    taken: set[uuid.UUID] = set()
    out: list[tuple[date_type, Decimal]] = []
    for row, day, amount in waiting:
        side = next((s for s in sides.get(row, []) if s not in taken), None)
        if side is None:
            out.append((day, Decimal(amount)))
        else:
            taken.add(side)
    return tuple(out)


def plan_schedule(
    session: Session,
    schedule: Schedule,
    *,
    through: date_type | None = None,
    extra_slots: tuple[date_type, ...] = (),
    close_day: CloseDay = "card",
) -> SchedulePlan | None:
    """Plan a schedule whose payments each have their own figure: every rule
    slot from its earliest live (unpaid) instance — or today — through
    ``through`` (default: the full forecast horizon), plus ``extra_slots``.
    None when one figure serves every payment. ``close_day`` stands in for the
    card's own closing day while a person is still typing it."""
    from purser import schedules as schedules_service

    card = paid_card(session, schedule)
    if close_day == "card":
        close_day = card.statement_close_day if card is not None else None
    pays_balance = (
        card is not None and schedule.payment_amount == core_cycles.PAYMENT_CURRENT_BALANCE
    )
    by_statement = card is not None and close_day is not None
    if not by_statement and not pays_balance and not sized_per_payment(schedule):
        return None
    today = clock.ledger_today()
    end = through or today + timedelta(days=schedules_service.FORECAST_MAX_DAYS)
    live = [
        d
        for (d,) in session.execute(
            text(
                "SELECT occurrence_date FROM transactions WHERE schedule_id = CAST(:s AS UUID)"
                " AND status = 'expected' AND superseded_by IS NULL"
                " AND occurrence_date IS NOT NULL"
            ),
            {"s": str(schedule.id)},
        )
    ]
    answered = _answered_slots(session, schedule)
    first = min([today, *live, *extra_slots])
    end = max([end, *extra_slots])
    window = _rule_slots(
        schedule,
        first - timedelta(days=_NEIGHBOUR_DAYS),
        end + timedelta(days=_NEIGHBOUR_DAYS),
    )
    planned: list[tuple[date_type, date_type | None]] = []
    previous: date_type | None = None
    next_slot: date_type | None = None
    for slot in window:
        if slot > end:
            next_slot = slot
            break
        if slot >= first:
            planned.append((slot, previous))
        previous = slot
    if card is None or not (by_statement or pays_balance):
        return SchedulePlan(
            schedule_id=schedule.id,
            sign=1,
            figures=schedules_service.flat_figures(session, schedule, [s for s, _ in planned]),
            statement_cycle=False,
        )
    history = card_history(session, card, start=today - timedelta(days=HISTORY_DAYS))
    from purser import networth as networth_service

    balance = networth_service.reported_balances(session, [card.id])[card.id].balance
    # Read the card as it stands once the payments on their way have reached it.
    on_the_way = _not_on_the_card_yet(session, schedule, card, today)
    history = replace(history, pending_credits=(*history.pending_credits, *on_the_way))
    balance += sum((amount for _, amount in on_the_way), Decimal(0))
    current_owed = max(Decimal(0), -balance)
    sign = 1 if schedule.account_id == card.id else -1
    if close_day is None:
        # No statements to read: the first payment not made yet is what the
        # card owes, and the rest come from the estimate basis.
        first_unpaid = next((slot for slot, _ in planned if slot not in answered), None)
        figures = {
            slot: replace(figure, amount=abs(figure.amount))
            for slot, figure in schedules_service.flat_figures(
                session, schedule, [s for s, _ in planned]
            ).items()
        }
        for slot in figures:
            if first_unpaid is None or slot <= first_unpaid:
                figures[slot] = core_cycles.SlotFigure(
                    current_owed.quantize(core_cycles.QUANT),
                    core_cycles.BASIS_CURRENT_BALANCE,
                    amounts.balance(current_owed),
                )
        return SchedulePlan(
            schedule_id=schedule.id, sign=sign, figures=figures, statement_cycle=False
        )
    settings = _plan_settings(session, schedule, close_day)
    figures = core_cycles.plan_payments(
        planned,
        plan=settings,
        history=history,
        current_owed=current_owed,
        today=today,
        answered=answered,
        held=_held_slots(session, schedule),
        next_slot=next_slot,
    )
    return SchedulePlan(
        schedule_id=schedule.id,
        sign=sign,
        figures=figures,
    )


def should_refresh(old: Decimal, new: Decimal, *, closed: bool) -> bool:
    """Whether a live instance moves to its slot's new plan: always once the
    slot's statement has closed (that figure is the statement's), otherwise
    only past ``REFRESH_SHARE`` of the old amount (and ``REFRESH_FLOOR``)."""
    if old == new:
        return False
    if closed:
        return True
    return abs(new - old) >= max(REFRESH_FLOOR, abs(old) * REFRESH_SHARE)


# ---------------------------------------------------------------------------
# Closing-day suggestion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CloseDaySuggestion:
    close_day: int | None
    explained: int
    tried: int
    source: str  # history | statement | none
    detail: str

    @property
    def text(self) -> str | None:
        """The suggestion as a form offers it."""
        if self.close_day is None:
            return None
        if self.source == "statement":
            return f"Day {self.close_day}, from the latest recorded statement"
        return f"Day {self.close_day}: {self.explained} of {self.tried} payments"


def _recorded_statement_day(session: Session, card: Account) -> int | None:
    """The day of the most recent recorded statement date on a payment to
    ``card`` (decision 80): the statement itself says when it closed."""
    row = session.execute(
        text(
            """
SELECT s.statement_date FROM instance_statements s
JOIN postings p ON p.transaction_id = s.transaction_id
WHERE p.account_id = CAST(:card AS UUID) AND s.statement_date IS NOT NULL
ORDER BY s.recorded_at DESC LIMIT 1
"""
        ),
        {"card": str(card.id)},
    ).scalar_one_or_none()
    return row.day if row is not None else None


def suggest_close_day(session: Session, card: Account) -> CloseDaySuggestion:
    """Suggest a card's closing day. A recorded statement date wins: the
    statement prints it. Otherwise the day whose closing balance equals most
    of the card's full payments over the last year (``fit_close_day``);
    offered only when it explains a majority of at least three payments.
    Never written: the user (or an agent on their behalf) sets it."""
    if card.type != "credit_card":
        raise LedgerError(f"{card.path} is not a credit card; only cards have a closing day")
    stated = _recorded_statement_day(session, card)
    if stated is not None:
        return CloseDaySuggestion(
            close_day=stated,
            explained=0,
            tried=0,
            source="statement",
            detail=f"the latest recorded statement closed on day {stated}",
        )
    today = clock.ledger_today()
    history = card_history(session, card, start=today - timedelta(days=HISTORY_DAYS))
    payments = [(d, amt) for d, amt, pay in history.rows if pay and amt > 0]
    fit = core_cycles.fit_close_day(history, payments)
    if fit is None:
        closest = core_cycles.best_close_day(history, payments)
        if closest is None:
            detail = (
                "too few payments to suggest a closing day: it needs at least three "
                "payments (transfers in from another account) on record"
            )
        else:
            day, explained, tried = closest
            detail = (
                f"no closing day explains most of this card's {tried} payments; the closest, "
                f"day {day}, explains {explained}. Refunds or credits posted after the close, "
                "or payments that are not the full statement, do this: take the closing day "
                "from a statement"
            )
        return CloseDaySuggestion(
            close_day=None,
            explained=closest[1] if closest else 0,
            tried=closest[2] if closest else len(payments),
            source="none",
            detail=detail,
        )
    day, explained, tried = fit
    return CloseDaySuggestion(
        close_day=day,
        explained=explained,
        tried=tried,
        source="history",
        detail=f"the balance on day {day} equals {explained} of {tried} payments",
    )


def describe_card(session: Session, card: Account) -> dict[str, Any]:
    """A card's statement cycle for REST and MCP: its closing day, the
    suggestion, and its recent statements (owed at each close)."""
    suggestion = suggest_close_day(session, card)
    statements: list[dict[str, str]] = []
    if card.statement_close_day is not None:
        today = clock.ledger_today()
        history = card_history(session, card, start=today - timedelta(days=HISTORY_DAYS))
        statements = [
            {"close": close.isoformat(), "owed": str(owed)}
            for close, owed in core_cycles.statement_balances(
                history, card.statement_close_day, today, core_cycles.DEFAULT_LATER_WINDOW
            )
        ]
    return {
        "account": card.path,
        "statement_close_day": card.statement_close_day,
        "suggested_close_day": suggestion.close_day,
        "suggestion_source": suggestion.source,
        "suggestion_detail": suggestion.detail,
        "statements": statements,
    }
