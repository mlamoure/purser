"""Credit-card statement cycles (#674, DESIGN §6, decision 136). No I/O.

A card's statement closes on a day of the month. A full-pay autopay pays
what the statement showed, less the refunds, credits and payments made since
it closed, pending ones too. This module turns a card's history and its closing
day into the amount each upcoming payment of a card-payment schedule
projects, and says where each amount came from.

Signs: card history is in ledger sign (a charge is negative, a payment or
refund positive, a balance owed negative). Every figure this module returns
is *owed*: zero or positive, the payment's size.
"""

import calendar
import itertools
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal

from purser.core import amounts, forecasting

QUANT = Decimal("0.0001")
ZERO = Decimal(0)

PAYMENT_STATEMENT_BALANCE = "statement_balance"
PAYMENT_CYCLE_TO_DATE = "cycle_to_date"
PAYMENT_MINIMUM_DUE = "minimum_due"
PAYMENT_CURRENT_BALANCE = "current_balance"
PAYMENT_AMOUNTS: tuple[str, ...] = (
    PAYMENT_STATEMENT_BALANCE,
    PAYMENT_CYCLE_TO_DATE,
    PAYMENT_MINIMUM_DUE,
    PAYMENT_CURRENT_BALANCE,
)

LATER_STATEMENT_AVERAGE = "statement_average"
LATER_SAME_CYCLE_LAST_YEAR = "same_cycle_last_year"
LATER_FIXED = "fixed"
LATER_NONE = "none"
LATER_LAST_STATEMENT = "last_statement"
LATER_ESTIMATES: tuple[str, ...] = (
    LATER_STATEMENT_AVERAGE,
    LATER_SAME_CYCLE_LAST_YEAR,
    LATER_FIXED,
    LATER_NONE,
    LATER_LAST_STATEMENT,
)

DEFAULT_LATER_WINDOW = 6
MAX_LATER_WINDOW = 24

# The minimum payment nobody typed (#1900): 40.00 in the card's currency, or
# this share of the statement when that is more. A common rule of card issuers,
# without the interest and fees they add.
MINIMUM_DUE = Decimal("40.00")
MINIMUM_DUE_SHARE = Decimal("0.01")

# Where a cycle-sized amount came from: the forecast's ``basis`` vocabulary
# (``core.forecasting.AMOUNT_BASES``).
BASIS_STATEMENT_CLOSE = forecasting.BASIS_STATEMENT_CLOSE  # close passed: what remains
BASIS_CYCLE_TO_DATE = forecasting.BASIS_CYCLE_TO_DATE  # the same, with no projection
BASIS_CYCLE_PROJECTION = forecasting.BASIS_CYCLE_PROJECTION  # next payment, close ahead
BASIS_STATEMENT_AVERAGE = forecasting.BASIS_STATEMENT_AVERAGE
BASIS_SAME_CYCLE_LAST_YEAR = forecasting.BASIS_SAME_CYCLE_LAST_YEAR
BASIS_CURRENT_BALANCE = forecasting.EstimateBasis.COUNTERPARTY_BALANCE.value
BASIS_FIXED = forecasting.BASIS_FIXED
BASIS_LAST_STATEMENT = forecasting.BASIS_LAST_STATEMENT
BASIS_MINIMUM_DUE = forecasting.BASIS_MINIMUM_DUE
CYCLE_BASES: tuple[str, ...] = (
    BASIS_STATEMENT_CLOSE,
    BASIS_CYCLE_TO_DATE,
    BASIS_CYCLE_PROJECTION,
    BASIS_STATEMENT_AVERAGE,
    BASIS_SAME_CYCLE_LAST_YEAR,
    BASIS_LAST_STATEMENT,
    BASIS_MINIMUM_DUE,
)


def close_date(year: int, month: int, close_day: int) -> date_type:
    """The month's closing date: ``close_day``, or the month's last day when
    the month is shorter."""
    if not 1 <= close_day <= 31:
        raise ValueError(f"close_day must be 1..31, got {close_day}")
    return date_type(year, month, min(close_day, calendar.monthrange(year, month)[1]))


def _month_before(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def last_close_on_or_before(day: date_type, close_day: int) -> date_type:
    """The latest closing date on or before ``day``."""
    this_month = close_date(day.year, day.month, close_day)
    if this_month <= day:
        return this_month
    return close_date(*_month_before(day.year, day.month), close_day)


def closes_through(day: date_type, close_day: int, count: int) -> list[date_type]:
    """The ``count`` latest closing dates on or before ``day``, newest first."""
    out: list[date_type] = []
    cursor = last_close_on_or_before(day, close_day)
    while len(out) < count:
        out.append(cursor)
        cursor = close_date(*_month_before(cursor.year, cursor.month), close_day)
    return out


def statement_close_for(
    slot: date_type, previous_slot: date_type | None, close_day: int
) -> date_type | None:
    """The close whose statement the payment on ``slot`` pays: the latest
    close after the previous payment and on or before this one. None when no
    close falls between them (two payments in one cycle: the second has no
    statement of its own). With no previous payment, the latest close on or
    before the slot."""
    close = last_close_on_or_before(slot, close_day)
    if previous_slot is not None and close <= previous_slot:
        return None
    return close


@dataclass(frozen=True)
class CardHistory:
    """A card's posted history from ``start`` on, plus its balance before
    ``start``. ``rows`` are (posting date, amount in ledger sign, is_payment):
    a payment is a transfer in from another real account — it settles the
    card, it is not spending. ``pending_credits`` are (date, amount) of the
    payments and refunds still pending, of any age: no statement shows them,
    but the money is on its way to the card."""

    start: date_type
    opening: Decimal
    rows: tuple[tuple[date_type, Decimal, bool], ...]
    # The first day the card has any history at all (None: no history). A
    # close before it says nothing about the card.
    first_activity: date_type | None
    pending_credits: tuple[tuple[date_type, Decimal], ...] = ()

    def balance_at(self, day: date_type) -> Decimal:
        """Ledger balance at the end of ``day`` (negative = owed)."""
        return self.opening + sum((amt for d, amt, _ in self.rows if d <= day), ZERO)

    def owed_at(self, day: date_type) -> Decimal:
        return max(ZERO, -self.balance_at(day))

    def credits_after(
        self, close: date_type, through: date_type, *, held: Decimal | None = None
    ) -> Decimal:
        """Payments, refunds and credits the balance at ``close`` leaves out,
        up to ``through``: every positive posted row in (close, through], and
        every pending credit dated by ``through``, one dated before the close
        too (it was still pending, so the statement did not show it). One
        credit of exactly ``held`` is left out."""
        credits = [amt for d, amt, _ in self.rows if close < d <= through and amt > 0]
        credits += [amt for d, amt in self.pending_credits if d <= through]
        if held is not None and held in credits:
            credits.remove(held)
        return sum(credits, ZERO)

    def spending(self, after: date_type, through: date_type) -> Decimal:
        """Net spending in (after, through]: charges less refunds, payments
        left out. Never negative."""
        net = sum((amt for d, amt, pay in self.rows if after < d <= through and not pay), ZERO)
        return max(ZERO, -net)

    def covers(self, close: date_type) -> bool:
        """Whether the card has history on or before ``close``."""
        return self.first_activity is not None and self.first_activity <= close


def remaining_statement(
    history: CardHistory, close: date_type, through: date_type, *, held: Decimal | None = None
) -> Decimal:
    """What is still owed of the statement that closed on ``close``: the
    balance owed at the close less every credit since, dated by ``through``,
    never below zero. ``held`` is the size of the bank transaction proposed
    for this very payment: it is the payment, not a credit that reduces it."""
    owed = history.owed_at(close)
    return max(ZERO, owed - history.credits_after(close, through, held=held)).quantize(QUANT)


def statement_balances(
    history: CardHistory, close_day: int, today: date_type, count: int
) -> list[tuple[date_type, Decimal]]:
    """The last ``count`` statements the card has history for, newest
    first: (closing date, amount owed at the close)."""
    out: list[tuple[date_type, Decimal]] = []
    for close in closes_through(today, close_day, count):
        if not history.covers(close):
            break
        out.append((close, history.owed_at(close).quantize(QUANT)))
    return out


def statement_average(statements: Sequence[tuple[date_type, Decimal]]) -> Decimal | None:
    """The mean of the statement balances, a statement with nothing owed
    counting as zero. None without statements."""
    if not statements:
        return None
    total = sum((owed for _, owed in statements), ZERO)
    return (total / len(statements)).quantize(QUANT)


def daily_spending(history: CardHistory, close_day: int, today: date_type, cycles: int) -> Decimal:
    """Average net spending per day over the last ``cycles`` complete
    statement cycles the card has history for. Zero without one."""
    closes = closes_through(today, close_day, cycles + 1)
    spent, days = ZERO, 0
    for newer, older in itertools.pairwise(closes):
        if not history.covers(older):
            break
        spent += history.spending(older, newer)
        days += (newer - older).days
    if days == 0:
        return ZERO
    return (spent / days).quantize(QUANT)


@dataclass(frozen=True)
class CyclePlan:
    """The settings a card-payment schedule sizes its payments by."""

    close_day: int
    payment_amount: str
    later_estimate: str
    later_window: int
    # The schedule's own amount, owed (positive): the fixed later
    # estimate, or the minimum due someone typed. None when unset.
    fixed_amount: Decimal | None
    # What the payment falls back to when the card has no usable history:
    # the schedule's ordinary estimate, owed. Zero when there is none.
    fallback: Decimal
    # Where the fallback comes from.
    fallback_source: amounts.Source = amounts.NO_HISTORY


def minimum_due(statement: Decimal) -> Decimal:
    """The estimated minimum of a statement: 40.00 or 1 percent of it,
    whichever is more, and never more than the statement."""
    least = max(MINIMUM_DUE, statement * MINIMUM_DUE_SHARE)
    return min(least, statement).quantize(QUANT)


@dataclass(frozen=True)
class SlotFigure:
    """One payment's projected size (owed, >= 0) and where it came from:
    ``basis`` in the forecast's vocabulary, ``source`` in words."""

    amount: Decimal
    basis: str
    source: amounts.Source
    close: date_type | None = None
    # Zero because the closed statement has been paid, not because nothing
    # was owed at its close.
    paid: bool = False


def plan_payments(
    slots: Sequence[tuple[date_type, date_type | None]],
    *,
    plan: CyclePlan,
    history: CardHistory,
    current_owed: Decimal,
    today: date_type,
    answered: Collection[date_type] = (),
    held: Mapping[date_type, Decimal] | None = None,
    next_slot: date_type | None = None,
) -> dict[date_type, SlotFigure]:
    """Size each unpaid payment slot of a card-payment schedule.

    ``slots`` are (slot date, the rule's previous slot date) in date order:
    every slot still unpaid (overdue ones too) and every future slot to plan.
    ``current_owed`` is what the card owes now, pendings included.
    ``answered`` are the slots whose payment is no longer only planned: entered,
    skipped, or held by a bank row. They keep a figure but take nothing from
    the slots after them, whose money ``current_owed`` already shows.
    ``held`` is, for a slot with a bank transaction proposed for it, that
    transaction's size: the slot keeps the figure it had without it, so the
    match compares the payment with what was planned.
    ``next_slot`` is the rule's slot after the last of ``slots``, None when
    it has none. A credit dated before the slot that follows pays this one's
    statement, a payment made late too.

    Precedence (recorded statements and overrides sit above this, on the
    instance): a slot whose close has passed pays what remains of that
    statement; the first slot whose close is still ahead pays a projection
    (what is owed now, less the closed statements still to be paid, plus
    the average daily spending until the close, which ``cycle_to_date``
    leaves out); every later slot takes the later estimate, and ``none``
    plans nothing for it. ``current_balance`` pays the current balance on the
    first unpaid slot instead. A minimum due then applies: it is the
    schedule's amount, or with none ``minimum_due`` of the statement (a
    recorded statement supplies the real one). What an estimated minimum
    leaves unpaid stays on the card, so the next statement includes it."""
    estimated_minimum = plan.payment_amount == PAYMENT_MINIMUM_DUE and plan.fixed_amount is None
    statements = statement_balances(history, plan.close_day, today, plan.later_window)
    average = statement_average(statements)
    rate = daily_spending(history, plan.close_day, today, plan.later_window)
    later_default = average if average is not None else plan.fallback
    if not statements:
        later_source = plan.fallback_source
    elif len(statements) == 1:
        later_source = amounts.last_statement(statements[0][0], today)
    else:
        later_source = amounts.average(len(statements), "statement")

    def later(close: date_type | None) -> SlotFigure:
        if plan.later_estimate == LATER_NONE:
            return SlotFigure(ZERO, BASIS_FIXED, amounts.NO_ESTIMATE, close)
        if plan.later_estimate == LATER_FIXED:
            return SlotFigure(plan.fixed_amount or ZERO, BASIS_FIXED, amounts.TYPED, close)
        if plan.later_estimate == LATER_SAME_CYCLE_LAST_YEAR and close is not None:
            year_ago = close_date(close.year - 1, close.month, plan.close_day)
            if history.covers(year_ago) and year_ago <= today:
                return SlotFigure(
                    history.owed_at(year_ago).quantize(QUANT),
                    BASIS_SAME_CYCLE_LAST_YEAR,
                    amounts.statement_last_year(year_ago),
                    close,
                )
        if plan.later_estimate == LATER_LAST_STATEMENT and statements:
            closed, owed = statements[0]
            return SlotFigure(
                owed, BASIS_LAST_STATEMENT, amounts.last_statement(closed, today), close
            )
        return SlotFigure(
            later_default.quantize(QUANT), BASIS_STATEMENT_AVERAGE, later_source, close
        )

    def apply_payment(figure: SlotFigure, *, statement: Decimal | None = None) -> SlotFigure:
        if estimated_minimum and figure.amount > 0:
            owed = figure.amount if statement is None else statement
            least = minimum_due(owed)
            if figure.amount < least:
                # Payments since the close left less than the minimum to pay.
                return replace(
                    figure,
                    basis=BASIS_MINIMUM_DUE,
                    source=replace(figure.source, estimated=True),
                )
            return SlotFigure(
                least,
                BASIS_MINIMUM_DUE,
                amounts.minimum(owed, least, least=MINIMUM_DUE),
                figure.close,
            )
        if plan.payment_amount == PAYMENT_MINIMUM_DUE and plan.fixed_amount is not None:
            # Less than the minimum typed is owed: the payment is what is owed.
            source = amounts.MINIMUM_TYPED if plan.fixed_amount <= figure.amount else figure.source
            return SlotFigure(
                min(plan.fixed_amount, figure.amount), BASIS_FIXED, source, figure.close
            )
        return figure

    out: dict[date_type, SlotFigure] = {}
    pending_closed = ZERO  # closed statements still to be paid, in slot order
    projected = False
    current_taken = False
    following = [slot for slot, _ in slots[1:]] + [next_slot]
    for (slot, previous), after in zip(slots, following, strict=False):
        close = statement_close_for(slot, previous, plan.close_day)
        if plan.payment_amount == PAYMENT_CURRENT_BALANCE:
            if not current_taken:
                current_taken = slot not in answered
                out[slot] = SlotFigure(
                    current_owed.quantize(QUANT),
                    BASIS_CURRENT_BALANCE,
                    amounts.balance(current_owed),
                    close,
                )
            else:
                out[slot] = later(close)
            continue
        if close is None:
            out[slot] = SlotFigure(ZERO, BASIS_STATEMENT_CLOSE, amounts.NO_STATEMENT)
            continue
        if close <= today and history.covers(close):
            # ``current_owed`` shows credits dated ahead too: they pay this
            # statement unless they are dated for the next payment.
            through = date_type.max if after is None else max(today, after - timedelta(days=1))
            remaining = remaining_statement(history, close, through, held=(held or {}).get(slot))
            out[slot] = apply_payment(
                SlotFigure(
                    remaining,
                    BASIS_STATEMENT_CLOSE,
                    amounts.statement(close, history.owed_at(close), remaining, today),
                    close,
                    paid=remaining == 0 and history.owed_at(close) > 0,
                ),
                statement=history.owed_at(close),
            )
            if slot not in answered:
                pending_closed += out[slot].amount if estimated_minimum else remaining
            continue
        if not projected and close > today:
            projected = slot not in answered
            ahead = max(ZERO, current_owed - pending_closed)
            if plan.payment_amount == PAYMENT_CYCLE_TO_DATE:
                out[slot] = SlotFigure(
                    ahead.quantize(QUANT),
                    BASIS_CYCLE_TO_DATE,
                    amounts.so_far(ahead, None, close, today),
                    close,
                )
                continue
            figure = (ahead + rate * (close - today).days).quantize(QUANT)
            out[slot] = apply_payment(
                SlotFigure(
                    figure, BASIS_CYCLE_PROJECTION, amounts.so_far(ahead, rate, close, today), close
                )
            )
            continue
        planned = later(close)
        out[slot] = planned if plan.later_estimate == LATER_NONE else apply_payment(planned)
    return out


def fit_close_day(
    history: CardHistory,
    payments: Sequence[tuple[date_type, Decimal]],
    *,
    min_payments: int = 3,
    tolerance: Decimal = Decimal("1.00"),
) -> tuple[int, int, int] | None:
    """Guess a card's closing day from its full payments: the day whose
    closing balance equals the most payments (within ``tolerance``).
    ``payments`` are (posting date, amount paid, positive), oldest first.

    Returns (close_day, payments explained, payments tried), or None with
    fewer than ``min_payments`` payments the history covers or when no day
    explains a majority of them (``best_close_day`` still names the
    closest). Each payment is tried against the closes between its
    predecessor and itself, so the fit needs no grace-period constant."""
    best = best_close_day(history, payments, min_payments=min_payments, tolerance=tolerance)
    if best is None or best[1] * 2 <= best[2]:
        return None
    return best


def best_close_day(
    history: CardHistory,
    payments: Sequence[tuple[date_type, Decimal]],
    *,
    min_payments: int = 3,
    tolerance: Decimal = Decimal("1.00"),
) -> tuple[int, int, int] | None:
    """``fit_close_day`` without the majority bar: the day that explains the
    most payments however few, or None with fewer than ``min_payments``
    payments the history covers."""
    best: tuple[int, int, int] | None = None
    best_error = ZERO
    for day in range(1, 32):
        tried = explained = 0
        error = ZERO
        previous: date_type | None = None
        for paid_on, amount in payments:
            close = statement_close_for(paid_on - timedelta(days=1), previous, day)
            previous = paid_on
            if close is None or not history.covers(close):
                continue
            tried += 1
            miss = abs(history.owed_at(close) - amount)
            error += miss
            if miss <= tolerance:
                explained += 1
        if tried < min_payments:
            continue
        # More payments explained wins; among equals, the smaller total miss.
        if best is None or (explained, -error) > (best[1], -best_error):
            best, best_error = (day, explained, tried), error
    return best
