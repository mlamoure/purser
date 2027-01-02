"""What a scheduled transaction's form shows for its amount (#1900, DESIGN
§6.1): the choices with their labels and fields, and the next payments the
values on screen would plan. Every app draws this answer, so none holds a list
or works out a figure of its own (decision 475). Both only read."""

import uuid
from dataclasses import asdict, dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from purser import amount_choice, clock, cycles, match_criteria, schedule_amounts, schedules
from purser import ledger as ledger_service
from purser.amount_choice import Choice, Kind
from purser.core import cycles as core_cycles
from purser.models import Account

NEXT_PAYMENTS = 3
MAX_NEXT_PAYMENTS = 12
# The amount as the schedule has it, or a new one's default.
UNCHANGED = amount_choice.Request()

_AMOUNT_LABELS = {
    amount_choice.FIXED: "Fixed amount",
    amount_choice.ESTIMATE: "Estimate",
    amount_choice.STATEMENT_BALANCE: "Statement balance",
    amount_choice.CURRENT_BALANCE: "Current balance",
    amount_choice.MINIMUM_DUE: "Minimum due",
}
_MINIMUM_HELP = (
    f"Leave it empty and Purser estimates {core_cycles.MINIMUM_DUE:f}, or 1% of the statement "
    "when that is more."
)


@dataclass(frozen=True)
class _About:
    """What the choices' fields depend on."""

    kind: Kind
    current: Choice | None
    # A statement or a past payment to estimate from, by what the estimate
    # reads: the card's statements once its closing day is known, otherwise the
    # payments matched to this schedule.
    statements: bool
    payments: bool

    @property
    def card(self) -> bool:
        return self.kind == "card_payment"

    @property
    def sign(self) -> str:
        """How an amount is typed: a payment to a card by its size."""
        return "positive" if self.card else "signed"

    @property
    def sign_help(self) -> str | None:
        return None if self.card else "Negative = money out"


def _estimate_choice(
    about: _About, value: str, *, first_amount: bool, by_statement: bool
) -> dict[str, Any]:
    past = "statement" if by_statement else "payment"
    labels = {
        amount_choice.LAST: f"The last {past}",
        amount_choice.AVERAGE: "Average of the last",
        amount_choice.LAST_YEAR: "Same time last year",
        amount_choice.TYPED: "An amount I type",
        amount_choice.NONE: "No estimate",
    }
    out: dict[str, Any] = {"value": value, "label": labels[value], "fields": []}
    if value == amount_choice.AVERAGE:
        out["fields"].append("estimate_count")
        out |= {"unit": f"{past}s", "count_default": amount_choice.default_count(about.kind)}
    if value == amount_choice.TYPED:
        out["fields"].append("amount")
        out |= {
            "amount_label": "Amount",
            "amount_help": about.sign_help,
            "amount_sign": about.sign,
        }
    elif first_amount and value in (
        amount_choice.LAST,
        amount_choice.AVERAGE,
        amount_choice.LAST_YEAR,
    ):
        out["fields"].append("first_amount")
    return out


def _amount_choice(about: _About, value: str) -> dict[str, Any]:
    minimum = value == amount_choice.MINIMUM_DUE
    fields = []
    if value in (amount_choice.STATEMENT_BALANCE, amount_choice.MINIMUM_DUE):
        fields.append("statement_close_day")
    if value in (amount_choice.FIXED, amount_choice.MINIMUM_DUE):
        fields.append("amount")
    estimates = amount_choice.offered_estimates(about.kind, value)

    def choices(*, by_statement: bool) -> list[dict[str, Any]]:
        history = about.statements if by_statement else about.payments
        return [
            # A minimum due is estimated with nothing to go on, and the one
            # amount a schedule stores is the minimum itself.
            _estimate_choice(
                about, e, first_amount=not minimum and not history, by_statement=by_statement
            )
            for e in estimates
        ]

    if estimates:
        fields.append("estimate_from")
    out: dict[str, Any] = {
        "value": value,
        "label": _AMOUNT_LABELS[value],
        "amount_match": schedules.DEFAULT_AMOUNT_MATCH[
            "fixed" if value == amount_choice.FIXED else "estimated"
        ],
        "fields": fields,
        "estimate_choices": choices(by_statement=about.card),
        "estimate_choices_without_close_day": choices(by_statement=False) if about.card else None,
    }
    if "amount" in fields:
        out |= {
            "amount_label": "Minimum due" if minimum else "Amount",
            "amount_required": not minimum,
            "amount_help": _MINIMUM_HELP if minimum else about.sign_help,
            "amount_sign": about.sign,
            "estimate_from_when_amount_empty": minimum,
        }
    return out


def _has_statements(session: Session, card: Account, close_day: int | None) -> bool:
    """Whether the card's history holds a statement. While no day is known, one
    that closed a month ago stands for it."""
    today = clock.ledger_today()
    history = cycles.card_history(session, card, start=today - timedelta(days=cycles.HISTORY_DAYS))
    return bool(core_cycles.statement_balances(history, close_day or today.day, today, 1))


def amount_form(
    session: Session,
    *,
    counterparty_ref: str | None,
    schedule_id: uuid.UUID | None,
) -> dict[str, Any]:
    """The Amount and Estimate from fields of a schedule that pays, or is paid
    by, ``counterparty_ref`` (none = a bill or income), with every choice and
    the fields each one shows, and the values to start from."""
    schedule = schedules.get_schedule(session, schedule_id) if schedule_id is not None else None
    other = (
        ledger_service.resolve_account(session, counterparty_ref)
        if counterparty_ref is not None
        else None
    )
    kind = amount_choice.kind_of(other)
    card = other if kind == "card_payment" else None
    close_day = card.statement_close_day if card is not None else None
    was = (
        session.get(Account, schedule.counterparty_account_id)
        if schedule is not None and schedule.counterparty_account_id is not None
        else None
    )
    current = None
    if schedule is not None and (kind == "card_payment") == schedules._is_card(was):
        current = amount_choice.shown(amount_choice.Settings.of(schedule), kind)
        if current.amount_from not in amount_choice.offered_amounts(kind, current):
            current = None  # the other account is a new one, which cannot owe money
    amount = schedule.amount if schedule is not None and current is not None else None
    if amount is not None and card is not None and amount < 0:
        amount = -Decimal(amount)  # typed as the size of the payment
    found = (
        cycles.suggest_close_day(session, card) if card is not None and close_day is None else None
    )
    about = _About(
        kind,
        current,
        statements=card is not None
        and _has_statements(
            session, card, close_day or (found.close_day if found is not None else None)
        ),
        payments=schedule is not None and bool(schedules.matched_actuals(session, schedule)),
    )
    values = asdict(current or amount_choice.default(kind))
    values |= {"amount": amount, "statement_close_day": close_day}
    out: dict[str, Any] = {
        "kind": kind,
        "values": values,
        "amount_from": {
            "label": "Amount",
            "choices": [
                _amount_choice(about, value)
                for value in amount_choice.offered_amounts(kind, current)
            ],
        },
        "estimate_from": {"label": "Estimate from"},
        "first_amount": {
            "label": "Amount until there are past payments",
            "help": about.sign_help,
            "sign": about.sign,
        },
    }
    if card is not None:
        out["statement_close_day"] = {
            "label": "Statement closes on day",
            "suggested": found.close_day if found is not None else None,
            "suggestion": found.text if found is not None else None,
            "without": "Without it, every payment takes Estimate from.",
        }
    return out


def next_payments(
    session: Session, form: match_criteria.Form, count: int = NEXT_PAYMENTS
) -> list[schedule_amounts.NextPayment]:
    """The payments the form's values would plan, before they are saved; none
    while the chosen amount is still to be typed."""
    at = match_criteria.resolve(session, form)
    try:
        schedule = match_criteria.unsaved(form, at)
    except amount_choice.AmountMissing:
        return []
    if schedule.amount is not None:
        # As the column would hold it, so every payment reads alike.
        schedule.amount = schedule.amount.quantize(core_cycles.QUANT)
    return schedule_amounts.next_payments(
        session,
        schedule,
        count,
        saving=True,
        close_day=match_criteria.close_day_of(form, at),
    )
