"""Where a planned payment's amount comes from, in words (#1900, DESIGN §6.1).

The code that sizes a payment says two more things about it: whether the
figure is an estimate, and where it comes from. Both are said here, beside the
sizing, and read by every page, app and agent; nothing works them out again
from a schedule's settings. No I/O.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class Source:
    """Where one figure comes from. ``text`` carries the money behind it;
    ``plain`` says the same without, for an amount that is no longer exactly
    that figure."""

    text: str
    plain: str
    estimated: bool


def money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):,f}"


def day(on: date, today: date) -> str:
    """``Jan 20``, with the year when it is not this one."""
    text = f"{on:%b} {on.day}"
    return text if on.year == today.year else f"{text}, {on.year}"


def _same(text: str, *, estimated: bool) -> Source:
    return Source(text, text, estimated)


FIXED = _same("Fixed amount", estimated=False)
MINIMUM_TYPED = _same("The minimum due you typed", estimated=False)
TYPED = _same("An amount you typed", estimated=True)
UNTIL_HISTORY = _same("Amount until there are past payments", estimated=True)
NO_ESTIMATE = _same("No estimate", estimated=True)
NO_HISTORY = _same("No past payments to estimate from", estimated=True)
# Amounts that are the payment's own, not the schedule's.
SET = _same("Set for this payment", estimated=False)
RECORDED = _same("From the recorded statement", estimated=False)
BANK = _same("From the bank transaction", estimated=False)
NO_STATEMENT = _same("No statement closes before this payment", estimated=False)


def statement(closed: date, owed: Decimal, remaining: Decimal, today: date) -> Source:
    """A closed statement: a known amount, less what has come off it since."""
    when = day(closed, today)
    plain = f"Statement closed {when}"
    if remaining >= owed:
        return Source(plain, plain, False)
    credits = money(owed - remaining)
    return Source(
        f"Statement of {money(owed)} closed {when}, less {credits} paid or credited since",
        plain,
        False,
    )


def so_far(charged: Decimal, daily: Decimal | None, closes: date, today: date) -> Source:
    """The statement still open: what is charged so far, and the usual daily
    spending until it closes (``daily``; None leaves it out)."""
    if not daily:
        return Source(f"{money(charged)} charged so far", "Charged so far", True)
    until = day(closes, today)
    return Source(
        f"{money(charged)} charged so far, plus {money(daily)} a day until {until}",
        f"Charged so far, plus the usual daily spending until {until}",
        True,
    )


def minimum(statement: Decimal, figure: Decimal, *, least: Decimal) -> Source:
    """The minimum due nobody typed, for a statement of ``statement``."""
    if statement < least:
        text = f"The whole statement, under {money(least)}"
        return _same(text, estimated=True)
    if figure == least:
        return _same(f"{money(least)} minimum", estimated=True)
    return Source(f"1% of a statement of {money(statement)}", "1% of the statement", True)


def average(count: int, noun: str) -> Source:
    """The mean of the last ``count`` statements or payments; ``count`` is
    the number really read, which can be fewer than asked for."""
    return _same(f"Average of the last {count} {noun}s", estimated=True)


def last_payment(on: date, today: date) -> Source:
    return _same(f"The last payment, {day(on, today)}", estimated=True)


def payment_last_year(on: date) -> Source:
    return _same(f"The payment of {on:%b} {on.day}, {on.year}", estimated=True)


def last_statement(closed: date, today: date) -> Source:
    return _same(f"The last statement, closed {day(closed, today)}", estimated=True)


def statement_last_year(closed: date) -> Source:
    return _same(
        f"The statement that closed {closed:%b} {closed.day}, {closed.year}", estimated=True
    )


def balance(owed: Decimal) -> Source:
    return Source(f"{money(owed)} owed today", "The balance owed today", True)
