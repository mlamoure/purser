"""Shared request and response types for loan terms and payoff."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from purser.core import loans
from purser.core.ledger import EARLIEST_DATE, LATEST_DATE
from purser.decimals import PlainDecimal


def _decimal_string(value: object) -> object:
    if not isinstance(value, (str, Decimal)):
        raise ValueError("Use a decimal string")
    return value


Money = Annotated[
    PlainDecimal, BeforeValidator(_decimal_string), Field(max_digits=20, decimal_places=4, ge=0)
]
Rate = Annotated[
    PlainDecimal, BeforeValidator(_decimal_string), Field(max_digits=7, decimal_places=4, ge=0)
]
TermDate = Annotated[date, Field(ge=EARLIEST_DATE, le=LATEST_DATE)]


class Caps(BaseModel):
    first: Rate | None = None
    each: Rate | None = None
    lifetime: Rate | None = None


class AdjustableInput(BaseModel):
    index: str | None = Field(default=None, max_length=200)
    margin: Rate | None = None
    first_change_on: TermDate
    every_months: int = Field(gt=0, le=2400)
    caps: Caps = Field(default_factory=Caps)
    floor: Rate | None = None

    def to_core(self) -> loans.Adjustable:
        return loans.Adjustable(
            self.first_change_on,
            self.every_months,
            self.caps.first,
            self.caps.each,
            self.caps.lifetime,
            self.floor,
        )


class TermsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    original_amount: Money
    started_on: TermDate
    first_payment_on: TermDate | None = None
    term_months: int = Field(gt=0, le=2400)
    annual_rate: Rate
    kind: loans.Kind = "other"
    payment_frequency: loans.Frequency = "monthly"
    interest_method: loans.Method | None = None
    required_payment: Money | None = None
    interest_category_id: UUID | None = None
    adjustable: AdjustableInput | None = None
    interest_only_until: TermDate | None = None
    balloon_on: TermDate | None = None

    @field_validator("original_amount")
    @classmethod
    def positive(cls, amount: Decimal) -> Decimal:
        if amount <= 0:
            raise ValueError("Original amount must be positive")
        return amount

    @model_validator(mode="after")
    def resolve_terms(self) -> Self:
        if self.first_payment_on is None:
            self.first_payment_on = loans.default_first_payment(
                self.started_on, self.payment_frequency
            )
        if not self.started_on <= self.first_payment_on <= LATEST_DATE:
            raise ValueError(
                "First payment must be on or after the start and within the ledger dates"
            )
        if self.interest_method is None:
            self.interest_method = (
                "daily_simple" if self.kind in ("auto", "student", "personal") else "monthly"
            )
        for on in (self.interest_only_until, self.balloon_on):
            if on is not None and on < self.started_on:
                raise ValueError("Special period dates must be on or after the loan start")
        if self.adjustable is not None and self.adjustable.first_change_on <= self.started_on:
            raise ValueError("The first adjustment must be after the loan start")
        return self


class RateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effective_on: TermDate
    annual_rate: Rate
    payment: Money | None = None
    note: str | None = Field(default=None, max_length=500)


class TermsOut(TermsInput):
    account_id: UUID
    first_payment_on: date
    interest_method: loans.Method
    initial_required_payment: PlainDecimal
    rates: list[RateInput]


class WhatIfInput(BaseModel):
    extra: Money = loans.ZERO
    once_amount: Money | None = None
    once_on: TermDate | None = None
    recast: bool = False
    rate: Rate | None = None

    @model_validator(mode="after")
    def check_once(self) -> Self:
        if (self.once_amount is None) != (self.once_on is None):
            raise ValueError("Give both the one-time payment and its date")
        if self.recast and not self.once_amount:
            raise ValueError("Recast needs a one-time payment")
        return self

    def to_core(self) -> loans.WhatIf:
        return loans.WhatIf(self.extra, self.once_amount or loans.ZERO, self.once_on, self.recast)

    def active(self) -> bool:
        return bool(self.extra or self.once_amount or self.rate is not None)


class Point(BaseModel):
    date: date
    balance_owed: PlainDecimal
    cumulative_interest: PlainDecimal = Field(
        description="Cumulative interest since the loan began; the Original schedule's "
        "runs from 0 at the start to its lifetime interest."
    )


class Balloon(BaseModel):
    date: date
    amount: PlainDecimal


class Curve(BaseModel):
    points: list[Point]
    projected_payoff_on: date | None
    interest_still_to_pay: PlainDecimal | None
    balance_grows: bool
    balloon: Balloon | None


class Curves(BaseModel):
    required: Curve
    scheduled: Curve
    original: Curve
    what_if: Curve | None


class ComparisonRow(BaseModel):
    kind: Literal["required", "scheduled", "what_if"]
    paid_per_period: PlainDecimal | None
    balance_grows: bool
    projected_payoff_on: date | None
    interest_still_to_pay: PlainDecimal | None
    months_sooner: int | None = None
    interest_less: PlainDecimal | None = None


class WhatIfOut(WhatIfInput):
    months_sooner: int | None
    interest_less: PlainDecimal | None


class SecuredBy(BaseModel):
    id: UUID
    name: str


class PayoffOut(BaseModel):
    account_id: UUID
    currency: str
    as_of: date
    balance_owed: PlainDecimal
    current_annual_rate: PlainDecimal
    rate_type: Literal["fixed", "adjustable"]
    kind: loans.Kind
    started_on: date
    term_months: int
    payment_frequency: loans.Frequency
    secured_by: SecuredBy | None
    scheduled_payment: PlainDecimal | None
    scheduled_on: date | None
    scheduled_cadence: str | None
    required_payment: PlainDecimal | None
    next_due_on: date | None
    next_due_amount: PlainDecimal | None
    next_rate_change_on: date | None
    interest_only_until: date | None
    balloon_on: date | None
    assumes_no_draws: bool
    year: int
    interest_paid_to_date: PlainDecimal
    interest_paid_ytd: PlainDecimal
    interest_still_to_pay: PlainDecimal | None
    lifetime_interest_saved: PlainDecimal | None
    projected_payoff_on: date | None
    original_payoff_on: date | None
    caps_payoff_on: date | None
    has_payment_schedule: bool
    history: list[Point]
    curves: Curves
    comparison: list[ComparisonRow]
    what_if: WhatIfOut | None
