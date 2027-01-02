"""A schedule's amount as the two choices a person makes: Amount and Estimate
from (#1900, DESIGN §6.1).

The settings the sizing code reads (``amount_type``, ``estimate_basis``,
``payment_amount``, ``later_estimate`` and their windows) keep their names.
This module is the one translation between them and the choices, both ways, and
the one list of what each kind of schedule offers. No I/O.

Each choice is stored one way (``stored``), so what is saved always reads back
as chosen (``shown``). A request that uses the settings' own names can ask for
more than the choices say; ``from_old_names`` saves it as the choice it means
(#1927, decision 513).
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal

from purser.core import cycles
from purser.core.forecasting import DEFAULT_ESTIMATE_WINDOW, EstimateBasis
from purser.ledger import LedgerError
from purser.models import Account, Schedule


class AmountMissing(LedgerError):
    """The choice needs an amount that was not given."""


# A transfer is a ``loan_payment`` or a ``card_payment`` when the other account
# can owe money.
Kind = Literal["bill", "transfer", "loan_payment", "card_payment"]

FIXED = "fixed"
ESTIMATE = "estimate"
STATEMENT_BALANCE = "statement_balance"
CURRENT_BALANCE = "current_balance"
MINIMUM_DUE = "minimum_due"
AMOUNTS = (FIXED, ESTIMATE, STATEMENT_BALANCE, CURRENT_BALANCE, MINIMUM_DUE)

LAST = "last"
AVERAGE = "average"
LAST_YEAR = "last_year"
TYPED = "typed"
NONE = "none"
ESTIMATES = (LAST, AVERAGE, LAST_YEAR, TYPED, NONE)

# The older name of a fixed payment to a card: a request may send it (#1910),
# and it is saved as a fixed amount.
OLD_PAYMENT_FIXED = "fixed"
OLD_PAYMENT_AMOUNTS = (*cycles.PAYMENT_AMOUNTS, OLD_PAYMENT_FIXED)

MAX_COUNT = cycles.MAX_LATER_WINDOW

_OFFERED: Mapping[Kind, tuple[str, ...]] = {
    "bill": (FIXED, ESTIMATE),
    "transfer": (FIXED, ESTIMATE),
    "loan_payment": (FIXED, ESTIMATE, CURRENT_BALANCE),
    "card_payment": (STATEMENT_BALANCE, CURRENT_BALANCE, MINIMUM_DUE, FIXED),
}
_BASIS_CHOICE: Mapping[str, tuple[str, int | None]] = {
    EstimateBasis.LAST: (LAST, None),
    EstimateBasis.ROLLING_AVG_3: (AVERAGE, 3),
    EstimateBasis.ROLLING_AVG_12: (AVERAGE, 12),
    EstimateBasis.SAME_TIME_LAST_YEAR: (LAST_YEAR, None),
    EstimateBasis.TYPED: (TYPED, None),
    EstimateBasis.NONE: (NONE, None),
}
_LATER_CHOICE: Mapping[str, str] = {
    cycles.LATER_STATEMENT_AVERAGE: AVERAGE,
    cycles.LATER_SAME_CYCLE_LAST_YEAR: LAST_YEAR,
    cycles.LATER_LAST_STATEMENT: LAST,
    cycles.LATER_FIXED: TYPED,
    cycles.LATER_NONE: NONE,
}
_CHOICE_LATER = {choice: later for later, choice in _LATER_CHOICE.items()}


@dataclass(frozen=True)
class Choice:
    """The two fields. ``estimate_from`` is None where it does not apply."""

    amount_from: str
    estimate_from: str | None = None
    estimate_count: int | None = None


@dataclass(frozen=True)
class Settings:
    """What a schedule stores about its amount."""

    amount_type: str
    amount: Decimal | None
    estimate_basis: str | None = None
    estimate_window: int | None = None
    payment_amount: str | None = None
    later_estimate: str | None = None
    later_window: int | None = None

    @classmethod
    def of(cls, schedule: Schedule) -> "Settings":
        return cls(**{name: getattr(schedule, name) for name in cls.__dataclass_fields__})

    def put(self, schedule: Schedule) -> None:
        for name in self.__dataclass_fields__:
            setattr(schedule, name, getattr(self, name))


@dataclass(frozen=True)
class Request:
    """What a save asks for. A field left out is None; ``amount_set`` tells an
    emptied amount from one not sent."""

    amount_from: str | None = None
    estimate_from: str | None = None
    estimate_count: int | None = None
    amount: Decimal | None = None
    amount_set: bool = False


def kind_of(counterparty: Account | None) -> Kind:
    if counterparty is None:
        return "bill"
    if counterparty.type == "credit_card":
        return "card_payment"
    return "loan_payment" if counterparty.type == "loan" else "transfer"


def _pays_balance(settings: Settings) -> bool:
    return (
        settings.amount_type == "estimated"
        and settings.estimate_basis == EstimateBasis.COUNTERPARTY_BALANCE
    )


def _basis_choice(settings: Settings) -> tuple[str, int | None]:
    if settings.amount_type == "fixed":
        return TYPED, None
    basis = settings.estimate_basis or EstimateBasis.ROLLING_AVG_3
    if basis == EstimateBasis.ROLLING_AVG:
        return AVERAGE, settings.estimate_window
    return _BASIS_CHOICE[basis]


def _named(payment: str) -> str:
    """The Amount choice of a card's ``payment_amount``."""
    return STATEMENT_BALANCE if payment == cycles.PAYMENT_CYCLE_TO_DATE else payment


def shown(settings: Settings, kind: Kind) -> Choice:
    """The choice these settings store."""
    payment = settings.payment_amount if kind == "card_payment" else None
    if payment is None:
        if settings.amount_type == "fixed":
            return Choice(FIXED)
        if _pays_balance(settings):
            return Choice(CURRENT_BALANCE)
        return Choice(ESTIMATE, *_basis_choice(settings))
    if payment == cycles.PAYMENT_MINIMUM_DUE and settings.amount is not None:
        return Choice(MINIMUM_DUE)
    return Choice(_named(payment), *_basis_choice(settings))


def from_old_names(
    settings: Settings, kind: Kind, close_day: int | None, *, only_later: bool = False
) -> Settings:
    """``settings`` as a request made them by their own names, stored as the
    choice they mean. What sizes the payments decides, so without the card's
    closing day it is the estimate basis and not the later estimate, unless
    the request asks for the later one only (``only_later``)."""
    payment = settings.payment_amount if kind == "card_payment" else None
    if payment in (OLD_PAYMENT_FIXED, cycles.PAYMENT_MINIMUM_DUE) and settings.amount is not None:
        choice = Choice(FIXED if payment == OLD_PAYMENT_FIXED else MINIMUM_DUE)
        return stored(choice, settings.amount, kind)
    estimate: str | None
    count: int | None = None
    if payment is not None and (close_day is not None or only_later):
        amount_from = _named(payment)
        estimate = _LATER_CHOICE[settings.later_estimate or cycles.LATER_STATEMENT_AVERAGE]
        if estimate == AVERAGE:
            count = settings.later_window or cycles.DEFAULT_LATER_WINDOW
    elif _pays_balance(settings):
        amount_from = CURRENT_BALANCE if CURRENT_BALANCE in _OFFERED[kind] else ESTIMATE
        estimate = None
    elif payment is None and settings.amount_type == "fixed":
        amount_from, estimate = FIXED, None
    else:
        amount_from = ESTIMATE if payment is None else _named(payment)
        estimate, count = _basis_choice(settings)
    offered = offered_estimates(kind, amount_from)
    if offered and estimate not in offered:
        estimate, count = AVERAGE, default_count(kind)
    return stored(Choice(amount_from, estimate, count), settings.amount, kind)


def _basis(choice: Choice) -> tuple[str, int | None]:
    if choice.estimate_from == AVERAGE:
        named = {3: EstimateBasis.ROLLING_AVG_3, 12: EstimateBasis.ROLLING_AVG_12}
        count = choice.estimate_count or DEFAULT_ESTIMATE_WINDOW
        if count in named:
            return named[count].value, None
        return EstimateBasis.ROLLING_AVG.value, count
    for basis, (estimate, _) in _BASIS_CHOICE.items():
        if estimate == choice.estimate_from:
            return str(basis), None
    raise AssertionError(choice)


def stored(choice: Choice, amount: Decimal | None, kind: Kind) -> Settings:
    """The settings a choice is stored as."""
    if choice.amount_from == FIXED:
        return Settings("fixed", amount)
    if choice.amount_from == MINIMUM_DUE and amount is not None:
        # The amount type sizes it while the card has no closing day.
        return Settings(
            "fixed",
            amount,
            payment_amount=cycles.PAYMENT_MINIMUM_DUE,
            later_estimate=cycles.LATER_STATEMENT_AVERAGE,
        )
    if choice.amount_from == CURRENT_BALANCE and kind != "card_payment":
        return Settings("estimated", amount, EstimateBasis.COUNTERPARTY_BALANCE.value)
    basis, window = _basis(choice)
    settings = Settings("estimated", amount, basis, window)
    if choice.amount_from == ESTIMATE:
        return settings
    assert choice.estimate_from is not None
    payment = choice.amount_from
    if payment == STATEMENT_BALANCE and choice.estimate_from == NONE:
        payment = cycles.PAYMENT_CYCLE_TO_DATE  # decision 460: only what is owed so far
    count = choice.estimate_count if choice.estimate_from == AVERAGE else None
    return replace(
        settings,
        payment_amount=payment,
        later_estimate=_CHOICE_LATER[choice.estimate_from],
        later_window=None if count == cycles.DEFAULT_LATER_WINDOW else count,
    )


def offered_amounts(kind: Kind, current: Choice | None = None) -> tuple[str, ...]:
    """The Amount choices. A payment to a card that is already estimated from
    its own past payments lists that one too, until it is changed."""
    offered = _OFFERED[kind]
    if kind == "card_payment" and current is not None and current.amount_from == ESTIMATE:
        return (*offered, ESTIMATE)
    return offered


def offered_estimates(kind: Kind, amount_from: str) -> tuple[str, ...]:
    """The Estimate from choices beside an Amount; none where it does not
    apply. For a minimum due, those that show while its field is empty."""
    if amount_from == FIXED or (amount_from == CURRENT_BALANCE and kind != "card_payment"):
        return ()
    if amount_from == MINIMUM_DUE:
        # One amount is stored, and here it is the minimum itself.
        return (LAST, AVERAGE, LAST_YEAR)
    if amount_from == ESTIMATE:
        return (LAST, AVERAGE, LAST_YEAR, TYPED)
    return (LAST, AVERAGE, LAST_YEAR, TYPED, NONE)


def default(kind: Kind) -> Choice:
    """What a new schedule starts at."""
    if kind == "card_payment":
        return Choice(STATEMENT_BALANCE, AVERAGE, cycles.DEFAULT_LATER_WINDOW)
    return Choice(FIXED)


def default_count(kind: Kind) -> int:
    return cycles.DEFAULT_LATER_WINDOW if kind == "card_payment" else DEFAULT_ESTIMATE_WINDOW


def is_offered(choice: Choice, kind: Kind) -> bool:
    """Whether a new schedule of this kind can be saved with the choice."""
    estimates = offered_estimates(kind, choice.amount_from)
    return (
        choice.amount_from in offered_amounts(kind)
        and (choice.estimate_from in estimates if estimates else choice.estimate_from is None)
    ) or choice == Choice(MINIMUM_DUE)


def _one_of(name: str, value: str, offered: tuple[str, ...]) -> None:
    if value not in offered:
        raise LedgerError(f"{name} must be one of {', '.join(offered)} here, not {value}")


def _requested(
    request: Request, current: Choice | None, amount: Decimal | None, kind: Kind
) -> Choice:
    if request.amount_from is not None:
        amount_from = request.amount_from
    elif current is not None:
        amount_from = current.amount_from
    elif kind == "card_payment" and amount is None:
        amount_from = STATEMENT_BALANCE
    else:
        amount_from = FIXED if request.estimate_from is None else ESTIMATE
    _one_of("amount_from", amount_from, offered_amounts(kind, current))
    estimates = offered_estimates(kind, amount_from)
    if amount_from == MINIMUM_DUE and amount is not None:
        estimates = ()
    if not estimates:
        if request.estimate_from is not None or request.estimate_count is not None:
            what = "a minimum due with an amount" if amount_from == MINIMUM_DUE else amount_from
            raise LedgerError(f"estimate_from does not apply to {what}")
        return Choice(amount_from)
    estimate = request.estimate_from
    if estimate is None and current is not None and current.estimate_from in estimates:
        estimate = current.estimate_from
    estimate = estimate or AVERAGE
    _one_of("estimate_from", estimate, estimates)
    if estimate != AVERAGE:
        if request.estimate_count is not None:
            raise LedgerError("estimate_count goes with estimate_from=average")
        return Choice(amount_from, estimate)
    count = request.estimate_count
    if count is None and current is not None and current.estimate_from == AVERAGE:
        count = current.estimate_count
    count = count or default_count(kind)
    if not 1 <= count <= MAX_COUNT:
        raise LedgerError(f"estimate_count must be 1 to {MAX_COUNT}")
    return Choice(amount_from, estimate, count)


def edited(settings: Settings | None, request: Request, *, kind: Kind) -> Settings:
    """The settings after a save asks for ``request``; ``settings`` is None for
    a new schedule."""
    current = shown(settings, kind) if settings is not None else None
    if request.amount_set:
        amount = request.amount
        same = settings is not None and amount == settings.amount
        if amount is not None and kind == "card_payment" and not same:
            amount = -abs(amount)  # a payment, whichever way its size was typed
    elif (
        request.amount_from == MINIMUM_DUE
        and current is not None
        and current.amount_from != MINIMUM_DUE
    ):
        amount = None  # another choice's amount is not the minimum due
    else:
        amount = settings.amount if settings is not None else None
    choice = _requested(request, current, amount, kind)
    if amount is None and choice.amount_from == FIXED:
        raise AmountMissing("a fixed amount needs an amount")
    if amount is None and choice.estimate_from == TYPED:
        raise AmountMissing("estimate_from=typed needs an amount")
    return stored(choice, amount, kind)


def fields(schedule: Schedule, counterparty: Account | None) -> dict[str, Any]:
    """The choices of a saved schedule, as every read reports them."""
    close_day = counterparty.statement_close_day if counterparty is not None else None
    choice = shown(Settings.of(schedule), kind_of(counterparty))
    return {
        "amount_from": choice.amount_from,
        "estimate_from": choice.estimate_from,
        "estimate_count": choice.estimate_count,
        "statement_close_day": close_day,
    }
