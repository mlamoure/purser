"""What every way of sizing a schedule forecasts, as figures (#1900, #1927).

``tests/fixtures/schedule_figures.json`` holds the dates, amounts and bases each
combination of the settings gave before 0168 rewrote it to one of the choices
the form offers: with and without past payments, a closing day and a card
history. It is a record: the code that gave some of these figures is gone.
``schedule_figures_converted.json`` holds the combinations whose figures the
conversion moved, each with the choice it became, before and after. Every other
combination still gives the figures of the first file.

``RECORD_FIGURES=1 uv run pytest tests/test_schedule_figures.py`` rewrites the
second file; read its diff before committing it.
"""

import itertools
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import amount_choice, schedule_form
from purser import schedules as service
from purser.models import Account, ApiToken, Match, Posting, Schedule, Transaction
from tests.conftest import PinnedClock

BEFORE = Path(__file__).parent / "fixtures" / "schedule_figures.json"
CONVERTED = Path(__file__).parent / "fixtures" / "schedule_figures_converted.json"
# One fixed day: the figures are compared with a file, so they cannot follow
# the test's own clock.
TODAY = date(2026, 3, 10)
CLOSE_DAY = 5
DUE_DAY = 28

FLAT_BASES = ("last", "rolling_avg_3", "rolling_avg_12")
# (amount_type, estimate_basis, amount) a card payment can carry beside its
# statement settings.
CARD_AMOUNTS = (
    ("estimated", "rolling_avg_3", None),
    ("estimated", "rolling_avg_3", "-40.00"),
    ("estimated", "last", "-40.00"),
    ("estimated", "counterparty_balance", None),
    ("estimated", "counterparty_balance", "-40.00"),
    ("fixed", None, "-40.00"),
)


@dataclass(frozen=True)
class Setting:
    """One combination of the settings, and the world it is read in."""

    to: str  # bill | loan | savings | card
    amount_type: str
    basis: str | None
    amount: str | None
    payment: str | None = None
    later: str | None = None
    window: int | None = None
    close_day: int | None = None
    payments: int = 0
    empty_card: bool = False
    young_card: bool = False

    @property
    def kind(self) -> amount_choice.Kind:
        kinds: dict[str, amount_choice.Kind] = {
            "bill": "bill",
            "savings": "transfer",
            "loan": "loan_payment",
            "card": "card_payment",
        }
        return kinds[self.to]

    @property
    def old(self) -> amount_choice.Settings:
        return amount_choice.Settings(
            self.amount_type,
            Decimal(self.amount).quantize(Decimal("0.0001")) if self.amount is not None else None,
            self.basis,
            None,
            self.payment,
            self.later,
            self.window,
        )

    @property
    def stored(self) -> amount_choice.Settings:
        """What the schedule stores since 0168."""
        return amount_choice.from_old_names(self.old, self.kind, self.close_day)

    @property
    def key(self) -> str:
        parts = [self.to, self.amount_type, self.basis or "-", self.amount or "no amount"]
        if self.payment is not None:
            parts += [self.payment, self.later or "-", f"window {self.window or 'default'}"]
        if self.to == "card":
            parts.append(f"closes {self.close_day or 'unknown'}")
            parts += ["empty card"] if self.empty_card else []
            parts += ["card of eight months"] if self.young_card else []
        return " | ".join([*parts, f"{self.payments} past payments"])


def settings() -> Iterator[Setting]:
    for to, payments in itertools.product(("bill", "loan", "savings"), (0, 5)):
        yield Setting(to, "fixed", None, "-120.00", payments=payments)
        bases = FLAT_BASES if to == "bill" else (*FLAT_BASES, "counterparty_balance")
        for basis, amount in itertools.product(bases, (None, "-120.00")):
            yield Setting(to, "estimated", basis, amount, payments=payments)
    for close_day, payments in itertools.product((CLOSE_DAY, None), (0, 5)):
        for amount_type, basis, amount in CARD_AMOUNTS:
            yield Setting(
                "card", amount_type, basis, amount, close_day=close_day, payments=payments
            )
            for payment, later in itertools.product(
                amount_choice.OLD_PAYMENT_AMOUNTS,
                ("statement_average", "same_cycle_last_year", "fixed", "none"),
            ):
                if "fixed" in (payment, later) and amount is None:
                    continue  # refused when saved
                if basis == "last":
                    continue  # the basis only stands in for a missing statement
                yield Setting(
                    "card",
                    amount_type,
                    basis,
                    amount,
                    payment,
                    later,
                    close_day=close_day,
                    payments=payments,
                )
    for payment in amount_choice.OLD_PAYMENT_AMOUNTS:
        for later in ("statement_average", "same_cycle_last_year"):
            for extra in ({"window": 3}, {"empty_card": True, "payments": 5}, {"empty_card": True}):
                yield Setting(
                    "card",
                    "estimated",
                    "rolling_avg_3",
                    "-40.00",
                    payment,
                    later,
                    close_day=CLOSE_DAY,
                    **extra,  # type: ignore[arg-type]
                )
    # A fixed payment larger than the statement, and than what the card owes.
    for close_day, empty in itertools.product((CLOSE_DAY, None), (False, True)):
        yield Setting(
            "card",
            "fixed",
            None,
            "-400.00",
            "fixed",
            "statement_average",
            close_day=close_day,
            empty_card=empty,
        )
    # A typed minimum due larger than the statements: each payment is at most
    # what is owed, and the later ones are now the average.
    for later in ("statement_average", "same_cycle_last_year", "fixed", "none"):
        for window in (None, 3):
            yield Setting(
                "card", "fixed", None, "-600.00", "minimum_due", later, window, close_day=CLOSE_DAY
            )
    # A card with no statement yet: the later payments were the amount typed.
    for payment, window in itertools.product(("statement_balance", "current_balance"), (None, 24)):
        yield Setting(
            "card",
            "fixed",
            None,
            "-40.00",
            payment,
            "statement_average",
            window,
            close_day=CLOSE_DAY,
            payments=5,
            empty_card=True,
        )
    # A number of statements kept behind a choice that does not show it.
    for payment in ("statement_balance", "current_balance"):
        yield Setting(
            "card", "estimated", "rolling_avg_3", "-40.00", payment, "fixed", 3, close_day=CLOSE_DAY
        )
        for window in (None, 3):
            yield Setting(
                "card",
                "estimated",
                "rolling_avg_3",
                None,
                payment,
                "same_cycle_last_year",
                window,
                close_day=CLOSE_DAY,
                young_card=True,
            )


def month(back: int, day: int) -> date:
    """``day`` of the month ``back`` months before this one."""
    index = TODAY.year * 12 + TODAY.month - 1 - back
    return date(index // 12, index % 12 + 1, day)


def post(
    session: Session, on: date, legs: list[tuple[Account, Decimal]], status: str
) -> Transaction:
    tx = Transaction(date=on, status=status, origin="import", description="Synthetic")
    session.add(tx)
    session.flush()
    session.add_all(
        Posting(transaction_id=tx.id, account_id=a.id, amount=amount, currency="USD")
        for a, amount in legs
    )
    session.flush()
    return tx


class World:
    """A checking account, a loan, savings and three cards: one with 26 months
    of spending and one with eight, each statement paid in full, and one never
    used."""

    def __init__(self, session: Session) -> None:
        self.session = session

        def account(name: str, kind: str, path: str) -> Account:
            row = Account(name=name, type=kind, path=path, currency="USD", is_virtual=False)
            session.add(row)
            return row

        self.checking = account("Checking", "checking", "assets.checking")
        self.loan = account("Example Loan", "loan", "liabilities.loan")
        self.savings = account("Example Savings", "savings", "assets.savings")
        self.card = account("Example Card", "credit_card", "liabilities.card")
        self.unused = account("Unused Card", "credit_card", "liabilities.unused")
        self.young = account("New Card", "credit_card", "liabilities.new")
        self.spending = Account(
            name="Spending",
            type="category_expense",
            path="expenses.spending",
            currency="USD",
            is_virtual=True,
        )
        session.add(self.spending)
        session.flush()
        D = Decimal
        post(session, month(3, 2), [(self.loan, D(-5000)), (self.checking, D(5000))], "posted")
        post(session, month(3, 2), [(self.savings, D(700)), (self.spending, D(-700))], "posted")
        for card, months in ((self.card, 26), (self.young, 8)):
            self._use(card, months)

    def _use(self, card: Account, months: int) -> None:
        owed = Decimal(0)
        for back in range(months, -1, -1):
            # A statement closes on the 5th; its payment is on the 28th.
            before, after = Decimal(300 + 10 * back), Decimal(50 + back)
            post(
                self.session,
                month(back, 3),
                [(card, -before), (self.spending, before)],
                "posted",
            )
            owed += before
            if back:
                post(
                    self.session,
                    month(back, 28),
                    [(card, owed), (self.checking, -owed)],
                    "posted",
                )
                owed = Decimal(0)
            post(
                self.session,
                month(back, 28 if back else 8),
                [(card, -after), (self.spending, after)],
                "posted",
            )
            owed += after

    def schedule(self, setting: Setting) -> Schedule:
        for card in (self.card, self.unused, self.young):
            card.statement_close_day = setting.close_day
        card = self.card
        if setting.empty_card or setting.young_card:
            card = self.unused if setting.empty_card else self.young
        other = {
            "bill": None,
            "loan": self.loan,
            "savings": self.savings,
            "card": card,
        }[setting.to]
        schedule = Schedule(
            name="Synthetic payment",
            account_id=self.checking.id,
            counterparty_account_id=other.id if other is not None else None,
            category_path=str(self.spending.path) if other is None else None,
            rrule=f"FREQ=MONTHLY;BYMONTHDAY={DUE_DAY}",
            dtstart=month(14, DUE_DAY),
            **vars(setting.stored),
            source="manual",
            status="active",
            autopost_policy="wait_for_match",
        )
        self.session.add(schedule)
        self.session.flush()
        for back in range(1, setting.payments + 1):
            size = Decimal(100 + back)
            legs = [(self.checking, -size), (self.spending, size)]
            paid = post(self.session, month(back, 27), legs, "posted")
            planned = post(self.session, month(back, 28), legs, "void")
            planned.schedule_id, planned.occurrence_date = schedule.id, month(back, 28)
            self.session.flush()
            self.session.add(
                Match(expected_id=planned.id, posted_id=paid.id, score=1.0, state="confirmed")
            )
        self.session.flush()
        return schedule

    def figures(self, schedule: Schedule) -> list[str]:
        """The schedule's next payment, and every payment the forecast holds
        in the coming 120 days."""
        service.materialize_schedule(self.session, schedule)
        estimate = service.schedule_estimate(self.session, schedule)
        held = service.forecast_items(
            self.session, self.checking, today=TODAY, end=TODAY + timedelta(days=120)
        )
        return [
            f"next {estimate.amount:.4f} {estimate.basis}",
            *(
                f"{item.date} {item.amount:.4f} {item.basis}"
                for item in sorted(held.items, key=lambda i: i.date)
                if item.schedule_id == schedule.id
            ),
        ]


@pytest.fixture
def world(
    admin_client: TestClient, db_session: Session, pinned_clock: PinnedClock
) -> Iterator[World]:
    pinned_clock.set(datetime(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=UTC))
    yield World(db_session)


def figures_before() -> dict[str, list[str]]:
    return dict(json.loads(BEFORE.read_text()))


@pytest.mark.timeout(600)  # some 400 schedules, each forecast on its own
def test_a_converted_schedule_keeps_its_figures_but_for_those_listed(world: World) -> None:
    before = figures_before()
    moved: dict[str, Any] = {}
    keys = []
    for setting in settings():
        keys.append(setting.key)
        with world.session.begin_nested() as undo:
            after = world.figures(world.schedule(setting))
            undo.rollback()
        world.session.expire_all()
        if [line.rsplit(" ", 1)[0] for line in after] != [
            line.rsplit(" ", 1)[0] for line in before[setting.key]
        ]:
            choice = amount_choice.shown(setting.stored, setting.kind)
            parts = (choice.amount_from, choice.estimate_from, choice.estimate_count)
            moved[setting.key] = {
                "becomes": " ".join(str(part) for part in parts if part is not None),
                "before": before[setting.key],
                "after": after,
            }
    if os.environ.get("RECORD_FIGURES"):
        CONVERTED.write_text(json.dumps(moved, indent=1) + "\n")
    assert sorted(keys) == sorted(before)
    assert moved == json.loads(CONVERTED.read_text())


def as_the_new_form(world: World, schedule: Schedule) -> dict[str, Any]:
    """An edit that saves the form as it opened."""
    other = schedule.counterparty_account_id
    form = schedule_form.amount_form(
        world.session,
        counterparty_ref=str(other) if other is not None else None,
        schedule_id=schedule.id,
    )
    values = form["values"]
    return {
        "choice": amount_choice.Request(
            amount_from=values["amount_from"],
            estimate_from=values["estimate_from"],
            estimate_count=values["estimate_count"],
            amount=values["amount"],
            amount_set=True,
        ),
        **(
            {
                "statement_close_day": values["statement_close_day"],
                "statement_close_day_set": True,
            }
            if form["kind"] == "card_payment"
            else {}
        ),
    }


def as_a_released_app(world: World, schedule: Schedule) -> dict[str, Any]:
    """An edit as Purser 2027.1.0's apps send one: the settings as they read them."""
    return {
        "amount_type": schedule.amount_type,
        "amount": schedule.amount,
        "estimate_basis": schedule.estimate_basis,
        "payment_amount": schedule.payment_amount,
        "later_estimate": schedule.later_estimate,
        "later_window": schedule.later_window,
        "cycle_set": True,
    }


@pytest.mark.timeout(600)  # some 400 schedules, each saved on its own
@pytest.mark.parametrize("edit", [as_the_new_form, as_a_released_app])
def test_saving_a_schedule_unchanged_keeps_its_settings(
    world: World, edit: Callable[[World, Schedule], dict[str, Any]]
) -> None:
    token = world.session.scalars(select(ApiToken).limit(1)).one()
    moved: dict[str, Any] = {}
    for setting in settings():
        with world.session.begin_nested() as undo:
            schedule = world.schedule(setting)
            service.update_schedule(
                world.session,
                schedule_id=schedule.id,
                token=token,
                **edit(world, schedule),  # type: ignore[typeddict-item]
            )
            world.session.refresh(schedule)
            if (after := amount_choice.Settings.of(schedule)) != setting.stored:
                moved[setting.key] = (setting.stored, after)
            undo.rollback()
        world.session.expire_all()
    assert moved == {}
