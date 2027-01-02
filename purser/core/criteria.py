"""A schedule's matching criteria, checked one by one (DESIGN §6.1, #1622).

A schedule says how its bank transaction is found with three criteria: the
bank's text, the amount and the date. ``check`` answers for each of them
whether one bank transaction agrees with one occurrence. Pure: no I/O. The
text, amount and date tests are in ``core.matching``. ``tier`` says what the
answers are worth to the matcher.
"""

from dataclasses import dataclass
from datetime import date as date_type
from decimal import ROUND_DOWN, Decimal

from purser.core.matching import (
    Agreement,
    AmountMatch,
    BankText,
    PayeeRule,
    Tier,
    TransferSide,
    dates_agree,
    names_transfer,
    payee_rule_passes,
    within_tolerance,
)

_PLACES = Decimal("0.0001")  # what an amount is stored to


@dataclass(frozen=True)
class Criteria:
    """What a schedule asks of a bank transaction. ``rule`` None is
    ``automatic``: the text must have the words of ``payee`` or, on a
    transfer with no payee, name the transfer: ``other_account`` is the name
    of its other account. ``amount`` holds the amount option with its
    allowance, and the days."""

    rule: PayeeRule | None
    payee: str | None
    amount: AmountMatch
    other_account: str | None = None


@dataclass(frozen=True)
class BankRow:
    """A bank transaction as the criteria read it: what the bank wrote, and
    its amount on the schedule's account. ``linked`` is set for one already
    linked as a transfer, when the schedule is a transfer too: whether it is
    between the same two accounts."""

    payee: str | None
    description: str | None
    amount: Decimal
    date: date_type
    linked: bool | None = None


def bank_text_agrees(
    rule: PayeeRule | None,
    payee: str | None,
    side: TransferSide | None,
    *,
    row_payee: str | None,
    description: str | None,
    linked: bool | None = None,
) -> bool:
    """Whether the bank's text agrees: with the schedule's own rule, else
    with its payee as a run of whole words, else (a transfer with no payee)
    by naming the transfer (``matching.names_transfer``). A linked transfer
    between the schedule's two accounts needs no words, and one with another
    account is never this schedule's, whatever its text."""
    if linked is False:
        return False
    if rule is None and linked:
        return True
    if rule is None and payee is None:
        text = f"{row_payee or ''} {description or ''}"
        return side is not None and names_transfer(text, side)
    wanted = rule or PayeeRule("contains", (BankText(payee or ""),))
    return payee_rule_passes(wanted, payee=row_payee, description=description)


def amount_agrees(option: AmountMatch, expected: Decimal, amount: Decimal) -> bool:
    """Money in never pays money out, whatever the option: a refund is not
    the bill, as in ``matching.compatible``."""
    return expected * amount > 0 and within_tolerance(option, expected, amount - expected)


def amount_range(option: AmountMatch, expected: Decimal) -> tuple[Decimal, Decimal] | None:
    """The lowest and highest amounts ``amount_agrees`` accepts, None when
    any amount will do. It never crosses zero."""
    if option.mode == "any":
        return None
    allowed = Decimal(0)
    if option.mode == "within":
        share = abs(expected) * (option.percent or Decimal(0)) / 100
        allowed = max(option.amount or Decimal(0), share.quantize(_PLACES, ROUND_DOWN))
    low, high = expected - allowed, expected + allowed
    return (low, min(high, Decimal(0))) if expected < 0 else (max(low, Decimal(0)), high)


def check(
    criteria: Criteria,
    *,
    expected_amount: Decimal | None,
    due: date_type | None,
    row: BankRow,
    date_agrees: bool | None = None,
) -> Agreement:
    """Whether the bank transaction agrees with the occurrence of
    ``expected_amount`` due on ``due``, criterion by criterion. With no
    expected amount there is nothing to compare, so the amount agrees; with
    no due date near the transaction, the date does not."""
    side = (
        TransferSide(criteria.other_account, receiving=(expected_amount or row.amount) > 0)
        if criteria.other_account is not None
        else None
    )
    return Agreement(
        bank_text=bank_text_agrees(
            criteria.rule,
            criteria.payee,
            side,
            row_payee=row.payee,
            description=row.description,
            linked=row.linked,
        ),
        amount=expected_amount is None
        or amount_agrees(criteria.amount, expected_amount, row.amount),
        date=(
            date_agrees
            if date_agrees is not None
            else due is not None and dates_agree(criteria.amount, (row.date - due).days)
        ),
    )


def tier(option: AmountMatch, agreement: Agreement, *, variance: Decimal) -> Tier:
    """What a bank row inside the matcher's date window is worth to the
    occurrence (decision 456). Meeting all three criteria, it may match on
    its own. It is suggested when its text agrees, or when its amount and
    its date do: under ``any`` every amount agrees, so there only the very
    amount expected counts. A date alone is never enough."""
    if agreement.matches:
        return Tier.AUTO
    amount = agreement.amount and (option.mode != "any" or variance == 0)
    if agreement.bank_text or (amount and agreement.date):
        return Tier.PROPOSED
    return Tier.NONE
