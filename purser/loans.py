"""Loan terms and dated projections. Only the settings tables are writable here."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from datetime import date as Day
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from purser import audit, balances, clock, events, ledger, lineage, locks
from purser.core import loans as core
from purser.core.budgets import month_end, year_start
from purser.core.ledger import LATEST_DATE
from purser.loan_schemas import (
    AdjustableInput,
    Balloon,
    ComparisonRow,
    Curve,
    Curves,
    PayoffOut,
    Point,
    RateInput,
    SecuredBy,
    TermsInput,
    TermsOut,
    WhatIfInput,
    WhatIfOut,
)
from purser.models import (
    Account,
    AccountRunningBalance,
    ApiToken,
    LoanRate,
    LoanTerms,
    Posting,
    Transaction,
)


@dataclass(frozen=True)
class LoanTermsData:
    terms: core.Terms
    rates: tuple[core.RatePeriod, ...]
    interest_category_id: UUID | None


def require_loan(account: Account) -> Account:
    if account.is_virtual or account.type != "loan":
        raise ledger.LedgerError("Loan terms apply to accounts of type loan")
    return account


def _locked_loan(session: Session, account_id: UUID) -> Account:
    account = locks.lock_account(session, account_id)
    if account is None:
        raise ledger.NotFoundError(f"account {account_id} not found")
    require_loan(account)
    if account.closed_at is not None:
        raise ledger.LedgerError(f"account {account.path} is closed (read-only)")
    return account


def _terms_query(account_id: UUID) -> Select[LoanTerms, LoanRate]:
    return (
        select(LoanTerms, LoanRate)
        .join(LoanRate, LoanRate.account_id == LoanTerms.account_id)
        .where(LoanTerms.account_id == account_id)
        .order_by(LoanRate.effective_on)
    )


def _rows(session: Session, account_id: UUID) -> tuple[LoanTerms, list[LoanRate]] | None:
    found = session.execute(_terms_query(account_id)).all()
    return (found[0][0], [row[1] for row in found]) if found else None


def _read_terms(row: LoanTerms, rates: Sequence[LoanRate]) -> LoanTermsData:
    request = _terms_input(row, rates[0])
    assert request.first_payment_on is not None and request.interest_method is not None
    return LoanTermsData(
        core.Terms(
            row.original_amount,
            row.started_on,
            row.first_payment_on,
            row.term_months,
            request.kind,
            request.payment_frequency,
            request.interest_method,
            row.required_payment,
            row.interest_only_until,
            row.balloon_on,
            request.adjustable.to_core() if request.adjustable else None,
        ),
        tuple(core.RatePeriod(r.effective_on, r.annual_rate, r.payment) for r in rates),
        row.interest_category_id,
    )


def load_terms(session: Session, account_id: UUID) -> LoanTermsData | None:
    """Terms and every rate period from the same statement snapshot."""
    found = _rows(session, account_id)
    return _read_terms(*found) if found is not None else None


def capture_inputs(
    session: Session, account_id: UUID, *, on: date
) -> tuple[LoanTermsData, Decimal] | None:
    """Terms, rates and owed on the occurrence date in one statement.

    Use the live heads since an entry in this transaction can precede the
    running balance refresh.
    """
    balance = (
        select(func.coalesce(func.sum(Posting.amount), 0))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id == account_id,
            Transaction.date <= on,
            Transaction.status.in_(("pending", "posted")),
            lineage.chain_head_clause(),
        )
        .scalar_subquery()
    )
    rows = session.execute(
        _terms_query(account_id).add_columns(balance).execution_options(populate_existing=True)
    ).all()
    if not rows:
        return None
    return _read_terms(rows[0][0], [row[1] for row in rows]), max(-Decimal(rows[0][2]), Decimal(0))


def _terms_input(row: LoanTerms, initial_rate: LoanRate) -> TermsInput:
    return TermsInput(
        original_amount=row.original_amount,
        started_on=row.started_on,
        first_payment_on=row.first_payment_on,
        term_months=row.term_months,
        annual_rate=initial_rate.annual_rate,
        kind=row.kind,
        payment_frequency=row.payment_frequency,
        interest_method=row.interest_method,
        required_payment=row.required_payment,
        interest_category_id=row.interest_category_id,
        adjustable=AdjustableInput.model_validate(row.adjustable) if row.adjustable else None,
        interest_only_until=row.interest_only_until,
        balloon_on=row.balloon_on,
    )


def get_terms(session: Session, account: Account) -> TermsOut | None:
    require_loan(account)
    found = _rows(session, account.id)
    if found is None:
        return None
    row, rates = found
    data = _read_terms(row, rates)
    return TermsOut(
        **_terms_input(row, rates[0]).model_dump(),
        account_id=account.id,
        initial_required_payment=core.initial_required_payment(data.terms, data.rates),
        rates=[
            RateInput(
                effective_on=r.effective_on,
                annual_rate=r.annual_rate,
                payment=r.payment,
                note=r.note,
            )
            for r in rates
        ],
    )


def _activity(account: Account, operation: str, **fields: Any) -> dict[str, Any]:
    return {
        "account": str(account.path),
        "account_id": str(account.id),
        "operation": operation,
        **fields,
    }


def set_terms(
    session: Session,
    account_id: UUID,
    request: TermsInput,
    *,
    token: ApiToken,
) -> None:
    account = _locked_loan(session, account_id)
    if request.interest_category_id is not None:
        category = session.get(Account, request.interest_category_id)
        if (
            category is None
            or category.type != "category_expense"
            or category.currency.strip() != account.currency.strip()
        ):
            raise ledger.LedgerError("Choose an expense category in the loan's currency")
        ledger.refuse_system_account(category)

    found = _rows(session, account.id)
    before = None
    if found is None:
        row = LoanTerms(account_id=account.id)
        initial = LoanRate(account_id=account.id, effective_on=request.started_on)
        session.add(row)
    else:
        row, rates = found
        initial = rates[0]
        previous = _terms_input(row, initial)
        if previous == request:
            return
        before = previous.model_dump(mode="json")
        if any(rate.effective_on <= request.started_on for rate in rates[1:]):
            raise ledger.LedgerError("The loan must start before its recorded rate changes")
        initial.effective_on = request.started_on

    for key, value in request.model_dump(exclude={"annual_rate", "adjustable"}).items():
        setattr(row, key, value)
    row.adjustable = request.adjustable.model_dump(mode="json") if request.adjustable else None
    # Terms own the initial lender payment. Later overrides are rate-specific.
    initial.annual_rate = request.annual_rate
    initial.payment = None
    if found is None:
        session.flush()
        session.add(initial)
    after = request.model_dump(mode="json")
    audit.record(
        session,
        actor_token_id=token.id,
        action="loan.terms_set",
        entity_type="account",
        entity_id=account.id,
        before=before,
        after=after,
    )
    events.emit(
        session,
        type_="loan.terms_set",
        entity_type="account",
        entity_id=account.id,
        payload=_activity(account, "set"),
    )


def delete_terms(session: Session, account_id: UUID, *, token: ApiToken) -> None:
    account = _locked_loan(session, account_id)
    row = session.get(LoanTerms, account.id)
    if row is None:
        return
    session.delete(row)
    audit.record(
        session,
        actor_token_id=token.id,
        action="loan.terms_set",
        entity_type="account",
        entity_id=account.id,
        after={"operation": "delete"},
    )
    events.emit(
        session,
        type_="loan.terms_set",
        entity_type="account",
        entity_id=account.id,
        payload=_activity(account, "delete"),
    )


def change_rate(
    session: Session,
    account_id: UUID,
    on: date,
    request: RateInput | None,
    *,
    token: ApiToken,
) -> None:
    account = _locked_loan(session, account_id)
    terms = session.get(LoanTerms, account_id)
    if terms is None:
        raise ledger.NotFoundError("Set loan terms before recording rate changes")
    if on <= terms.started_on:
        raise ledger.LedgerError("Change the original rate in Loan terms")
    row = session.scalar(
        select(LoanRate).where(LoanRate.account_id == account.id, LoanRate.effective_on == on)
    )
    previous = (
        RateInput(effective_on=on, annual_rate=row.annual_rate, payment=row.payment, note=row.note)
        if row is not None
        else None
    )
    if previous == request:
        return
    before = previous.model_dump(mode="json") if previous is not None else None
    if request is None:
        assert row is not None
        session.delete(row)
    else:
        if row is None:
            row = LoanRate(account_id=account.id, effective_on=on)
            session.add(row)
        row.annual_rate = request.annual_rate
        row.payment = request.payment
        row.note = request.note
    operation = "delete" if request is None else "set"
    audit.record(
        session,
        actor_token_id=token.id,
        action="loan.rate_changed",
        entity_type="account",
        entity_id=account.id,
        before=before,
        after=request.model_dump(mode="json")
        if request
        else {"operation": operation, "effective_on": on.isoformat()},
    )
    events.emit(
        session,
        type_="loan.rate_changed",
        entity_type="account",
        entity_id=account.id,
        payload=_activity(account, operation, effective_on=on.isoformat()),
    )


def _interest_postings(session: Session, category_id: UUID | None) -> dict[date, Decimal]:
    if category_id is None:
        return {}
    # Each posted correction replaces its previous head. This is the same
    # pending/posted basis as the register, with a category instead of a loan.
    return dict(
        session.execute(
            select(Transaction.date, func.sum(Posting.amount))
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == category_id,
                Transaction.status.in_(("pending", "posted")),
                lineage.chain_head_clause(),
            )
            .group_by(Transaction.date)
        ).all()
    )


@dataclass(frozen=True)
class _RegisterMovement:
    id: UUID
    date: date
    principal: Decimal
    balance_owed: Decimal
    is_payment: bool
    occurrence_on: Day | None
    schedule_id: UUID | None


def _register_movements(
    session: Session, account_id: UUID, *, started_on: date, as_of: date
) -> list[_RegisterMovement]:
    from purser.ledger.accounts import BALANCE_ADJUSTMENTS_PATH, OPENING_PATH, REVALUATION_PATH

    adjustment = (
        select(Posting.id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Posting.transaction_id == Transaction.id,
            Account.path.in_((BALANCE_ADJUSTMENTS_PATH, OPENING_PATH, REVALUATION_PATH)),
        )
        .exists()
    )
    running = AccountRunningBalance
    rows = session.execute(
        select(
            Transaction.id,
            running.date,
            running.delta,
            running.balance,
            ((running.delta > 0) & ~adjustment).label("is_payment"),
            func.coalesce(Transaction.occurrence_date, Transaction.split_line_date),
            Transaction.schedule_id,
        )
        .join(Transaction, Transaction.id == running.transaction_id)
        .where(
            running.account_id == account_id,
            # The start bounds historical inputs. Every booked movement after
            # the dated opening balance still belongs in the projection.
            or_(running.date >= started_on, running.date > as_of),
        )
        .order_by(running.date, running.created_at, running.transaction_id)
    )
    return [
        _RegisterMovement(tx_id, on, delta, -balance, is_payment, slot, schedule_id)
        for tx_id, on, delta, balance, is_payment, slot, schedule_id in rows
    ]


@dataclass(frozen=True)
class PaymentProjections:
    balance_owed: Decimal
    has_payment_schedule: bool
    required: core.Projection
    scheduled: core.Projection


@dataclass(frozen=True)
class _ProjectionInputs:
    as_of: date
    data: LoanTermsData
    balance_owed: Decimal
    required_payment: Decimal
    installments: list[core.Payment]
    has_schedule: bool
    cadence: str | None
    accrued: Decimal
    filled_slots: tuple[date, ...]
    booked: tuple[core.BookedMovement, ...]
    interest_postings: dict[date, Decimal]
    original: core.Projection

    def run(
        self,
        *,
        scheduled: bool,
        rates: Sequence[core.RatePeriod] | None = None,
        what_if: core.WhatIf | None = None,
    ) -> core.Projection:
        return core.project(
            self.data.terms,
            rates if rates is not None else self.data.rates,
            as_of=self.as_of,
            balance_owed=self.balance_owed,
            payments=self.installments if scheduled and self.has_schedule else None,
            accrued_interest=self.accrued,
            required_payment=self.required_payment,
            what_if=what_if,
            booked=self.booked,
            filled_slots=self.filled_slots,
            include_today=True,
        )

    def both(self) -> PaymentProjections:
        required = self.run(scheduled=False)
        return PaymentProjections(
            self.balance_owed,
            self.has_schedule,
            required,
            self.run(scheduled=True) if self.has_schedule else required,
        )


def _required_at(
    data: LoanTermsData,
    as_of: date,
    movements: list[_RegisterMovement],
    filled: dict[UUID, date],
    original: core.Projection,
) -> Decimal:
    terms, rates = data.terms, data.rates
    rate = core.rate_on(rates, as_of)
    interest_end = terms.interest_only_until
    if interest_end is not None and not rate.effective_on >= interest_end:
        if interest_end <= as_of:
            reset_on = interest_end
        elif rate == rates[0]:
            return core.initial_required_payment(terms, rates)
        else:
            reset_on = rate.effective_on
    elif rate == rates[0]:
        return core.initial_required_payment(terms, rates)
    else:
        reset_on = rate.effective_on
    if reset_on == rate.effective_on and rate.payment is not None:
        return core.cents(rate.payment)
    observed = next(
        (movement.balance_owed for movement in reversed(movements) if movement.date <= reset_on),
        None,
    )
    if observed is None:
        observed = next(
            (step.balance_owed for step in reversed(original.steps) if step.date < reset_on),
            terms.original_amount,
        )
    applied_slots = {filled[m.id] for m in movements if m.date <= reset_on and m.id in filled}
    return core.reset_payment(
        terms,
        rates,
        at=reset_on,
        balance_owed=observed,
        filled_slots=applied_slots,
    )


def _projection_inputs(
    session: Session,
    account: Account,
    as_of: date,
    data: LoanTermsData | None = None,
) -> _ProjectionInputs | None:
    from purser import loan_schedules

    data = data or load_terms(session, account.id)
    if data is None:
        return None
    terms, rates = data.terms, data.rates
    today_balance = -balances.balance_asof(session, account.id, as_of)
    interest_postings = _interest_postings(session, data.interest_category_id)
    original = core.original_schedule(terms, rates)
    movements = _register_movements(session, account.id, started_on=terms.started_on, as_of=as_of)
    inferred_dates = set(core.due_dates(terms, start=terms.first_payment_on, through=LATEST_DATE))
    matched_slots = loan_schedules.recorded_slot_dates(
        session, account.id, [m.id for m in movements if m.is_payment and m.occurrence_on is None]
    )
    marked_slots = loan_schedules.recorded_marked_slots(
        session, account.id, since=min(as_of, terms.started_on)
    )
    explicit = {
        m.id: slot
        for m in movements
        if m.is_payment
        if (slot := matched_slots.get(m.id) or m.occurrence_on) is not None
    } | {head: slot for head, (_, slot) in marked_slots.items()}
    explicit_dates = set(explicit.values())
    original_payment = core.initial_required_payment(terms, rates)
    # A date alone cannot identify an installment. An unlinked principal
    # transfer fills its slot only when it also matches the known payment.
    manual = {}
    for m in movements:
        if (
            not m.is_payment
            or m.id in explicit
            or m.date not in inferred_dates
            or m.date in explicit_dates
        ):
            continue
        override = core.rate_on(rates, m.date).payment
        known_payment = override if override is not None else original_payment
        if m.principal == known_payment:
            manual[m.id] = m.date
    filled = explicit | manual
    paid_on = {m.id: m.date for m in movements if m.id in filled} | {
        head: on for head, (on, _) in marked_slots.items()
    }
    accounted_slots = {head: on for head, on in paid_on.items() if on <= as_of}
    if as_of in inferred_dates and interest_postings.get(as_of, core.ZERO) > 0:
        # Interest paid on its due date settles that accrual even when it has
        # no principal posting, as on an interest-only installment.
        previous_on = as_of
    elif accounted_slots:
        previous_on = max(accounted_slots.values())
    else:
        # Without a booked installment, a due today is still part of the
        # projection and needs its full period's interest.
        previous_on = next(
            (s.date for s in reversed(original.steps) if s.date < as_of),
            core.initial_accrual_on(terms),
        )
    recent = [m for m in movements if previous_on < m.date <= as_of]
    previous_balance = today_balance + sum((m.principal for m in recent), core.ZERO)
    accrued = core.accrued_at(
        terms,
        rates,
        previous_on=previous_on,
        as_of=as_of,
        opening_owed=previous_balance,
        movements=[core.BookedMovement(m.date, m.principal) for m in recent],
    )
    booked = [
        core.BookedMovement(m.date, m.principal, filled.get(m.id))
        for m in movements
        if m.date > as_of
    ]
    loan_heads = {m.id for m in movements}
    booked.extend(
        core.BookedMovement(on, core.ZERO, slot)
        for head, (on, slot) in marked_slots.items()
        if on > as_of and head not in loan_heads
    )
    booked.extend(
        core.BookedMovement(on, core.ZERO, interest=interest, interest_on=on)
        for on, interest in interest_postings.items()
        if on > as_of
    )
    future_schedule = loan_schedules.schedule_payments(
        session, account, data.interest_category_id, as_of=as_of, through=LATEST_DATE
    )
    # A manual payment dated on the contractual due fills one payment
    # on that date in either comparison. Explicit schedule links are
    # handled by the occurrence's occupied slot in schedule_payments.
    manual_dates = {day for day in manual.values() if day >= as_of}
    installments = []
    for payment in future_schedule.payments:
        if payment.date in manual_dates:
            manual_dates.remove(payment.date)
        else:
            installments.append(payment)
    booked_schedule = any(on > as_of for on, _ in marked_slots.values()) or any(
        movement.date > as_of
        and movement.id in explicit
        and (movement.schedule_id is not None or movement.id in matched_slots)
        for movement in movements
    )
    return _ProjectionInputs(
        as_of,
        data,
        today_balance,
        _required_at(data, as_of, movements, filled, original),
        installments,
        bool(future_schedule.payments) or booked_schedule,
        future_schedule.cadence,
        accrued,
        tuple({filled[head] for head in accounted_slots}),
        tuple(booked),
        interest_postings,
        original,
    )


def payment_projections(
    session: Session, account: Account, *, as_of: date
) -> PaymentProjections | None:
    """Dated balance and two payable projections for a loan with terms."""
    require_loan(account)
    inputs = _projection_inputs(session, account, as_of)
    return inputs.both() if inputs is not None else None


def _curve(projection: core.Projection, *, paid: Decimal) -> Curve:
    return Curve(
        points=[
            Point(
                date=p.date,
                balance_owed=p.balance_owed,
                cumulative_interest=paid + p.cumulative_interest,
            )
            for p in core.monthly_points(projection)
        ],
        projected_payoff_on=projection.payoff_on,
        interest_still_to_pay=projection.interest_total,
        balance_grows=projection.balance_grows,
        balloon=Balloon(date=projection.balloon.date, amount=projection.balloon.amount)
        if projection.balloon is not None
        else None,
    )


def _month_difference(baseline: date | None, scenario: date | None) -> int | None:
    if baseline is None or scenario is None:
        return None
    return 12 * (baseline.year - scenario.year) + baseline.month - scenario.month


def _interest_difference(required: core.Projection, scenario: core.Projection) -> Decimal | None:
    if required.interest_total is None or scenario.interest_total is None:
        return None
    return required.interest_total - scenario.interest_total


def _comparison(
    kind: Any,
    scenario: core.Projection,
    required: core.Projection | None = None,
) -> ComparisonRow:
    return ComparisonRow(
        kind=kind,
        paid_per_period=scenario.next_payment.amount if scenario.next_payment else None,
        balance_grows=scenario.balance_grows,
        projected_payoff_on=scenario.payoff_on,
        interest_still_to_pay=scenario.interest_total,
        months_sooner=_month_difference(required.payoff_on, scenario.payoff_on)
        if required
        else None,
        interest_less=_interest_difference(required, scenario) if required else None,
    )


def _paid_history(inputs: _ProjectionInputs) -> list[tuple[date, Decimal]]:
    as_of, terms = inputs.as_of, inputs.data.terms
    first_posting = min(inputs.interest_postings, default=None)
    cutoff = as_of
    if first_posting is not None:
        dues = core.due_dates(terms, start=terms.first_payment_on, through=first_posting)
        # Even a future booked payment replaces its installment's estimate.
        cutoff = min(cutoff, dues[-1] if dues else terms.started_on)
    amounts = {on: amount for on, amount in inputs.interest_postings.items() if on <= as_of}
    for step in inputs.original.steps:
        if step.date >= cutoff:
            break
        amounts[step.date] = amounts.get(step.date, core.ZERO) + step.interest
    points = []
    total = core.ZERO
    for on, amount in sorted(amounts.items()):
        total += amount
        points.append((on, total))
    return points


def _history(
    session: Session,
    account_id: UUID,
    inputs: _ProjectionInputs,
    interest: Sequence[tuple[date, Decimal]],
) -> list[Point]:
    as_of = inputs.as_of
    first_activity = session.scalar(
        select(func.min(AccountRunningBalance.date)).where(
            AccountRunningBalance.account_id == account_id, AccountRunningBalance.date <= as_of
        )
    )
    first = min(inputs.data.terms.started_on, first_activity or as_of, as_of)
    days = [first]
    cursor = month_end(first)
    while cursor < as_of:
        if cursor != days[-1]:
            days.append(cursor)
        cursor = month_end(cursor + timedelta(days=1))
    if days[-1] != as_of:
        days.append(as_of)
    found = balances.balance_series(session, account_id, dates=days)
    totals = iter(interest)
    upcoming = next(totals, None)
    paid = core.ZERO
    result = []
    for day in days:
        while upcoming is not None and upcoming[0] <= day:
            paid = upcoming[1]
            upcoming = next(totals, None)
        result.append(Point(date=day, balance_owed=-found[day], cumulative_interest=paid))
    return result


def payoff(
    session: Session,
    account: Account,
    options: WhatIfInput,
    *,
    include_curves: bool = True,
) -> PayoffOut | None:
    require_loan(account)
    as_of = clock.ledger_today()
    inputs = _projection_inputs(session, account, as_of)
    if inputs is None:
        return None
    terms, rates = inputs.data.terms, inputs.data.rates
    original = inputs.original
    today_rates = core.rate_on(rates, as_of)
    change_on = core.next_rate_change(terms, rates, as_of) if terms.adjustable else None
    if options.once_on is not None and options.once_on < as_of:
        raise ledger.LedgerError("The one-time payment must be today or later")
    if options.rate is not None and change_on is None:
        raise ledger.LedgerError("A what-if rate needs an adjustable loan with a next change")
    projections = inputs.both()
    required, scheduled = projections.required, projections.scheduled
    comparison = [_comparison("required", required)]
    if projections.has_payment_schedule:
        comparison.append(_comparison("scheduled", scheduled, required))
    scenario = None
    scenario_out = None
    if options.active():
        scenario_rates = rates
        if options.rate is not None and change_on is not None:
            scenario_rates = tuple(
                sorted(
                    [
                        *(period for period in rates if period.effective_on != change_on),
                        core.RatePeriod(change_on, options.rate),
                    ],
                    key=lambda period: period.effective_on,
                )
            )
        scenario = inputs.run(scheduled=True, rates=scenario_rates, what_if=options.to_core())
        comparison.append(_comparison("what_if", scenario, required))
        scenario_out = WhatIfOut(
            **options.model_dump(),
            months_sooner=_month_difference(scheduled.payoff_on, scenario.payoff_on),
            interest_less=_interest_difference(scheduled, scenario),
        )
    caps = None
    if terms.adjustable is not None:
        alternative = core.caps_rates(terms, rates, as_of)
        caps = (
            inputs.run(scheduled=True, rates=alternative) if alternative != rates else scheduled
        ).payoff_on
    interest = _paid_history(inputs)
    paid = interest[-1][1] if interest else core.ZERO
    start_of_year = year_start(as_of)
    paid_ytd = sum(
        (amount for on, amount in inputs.interest_postings.items() if start_of_year <= on <= as_of),
        core.ZERO,
    )
    saved = None
    if (
        scheduled.payoff_on is not None
        and original.payoff_on is not None
        and scheduled.payoff_on < original.payoff_on
    ):
        saved = core.lifetime_saving(original.interest_total, paid, scheduled.interest_total)
    property_account = (
        session.get(Account, account.secured_by_id) if account.secured_by_id else None
    )
    due, installment = required.next_payment, scheduled.next_payment
    return PayoffOut(
        account_id=account.id,
        currency=account.currency.strip(),
        as_of=as_of,
        balance_owed=max(inputs.balance_owed, core.ZERO),
        current_annual_rate=today_rates.annual_rate,
        rate_type="adjustable" if terms.adjustable else "fixed",
        kind=terms.kind,
        started_on=terms.started_on,
        term_months=terms.term_months,
        payment_frequency=terms.payment_frequency,
        secured_by=SecuredBy(id=property_account.id, name=property_account.name)
        if property_account
        else None,
        scheduled_payment=installment.amount if installment else None,
        scheduled_on=installment.date if installment else None,
        scheduled_cadence=inputs.cadence,
        required_payment=due.amount if due else None,
        next_due_on=due.date if due else None,
        next_due_amount=due.amount
        if due and (installment is None or due.amount != installment.amount)
        else None,
        next_rate_change_on=change_on,
        interest_only_until=terms.interest_only_until,
        balloon_on=terms.balloon_on,
        assumes_no_draws=terms.kind == "heloc",
        year=as_of.year,
        interest_paid_to_date=paid,
        interest_paid_ytd=paid_ytd,
        interest_still_to_pay=scheduled.interest_total,
        lifetime_interest_saved=saved,
        projected_payoff_on=scheduled.payoff_on,
        original_payoff_on=original.payoff_on,
        caps_payoff_on=caps,
        has_payment_schedule=projections.has_payment_schedule,
        history=_history(session, account.id, inputs, interest) if include_curves else [],
        curves=Curves(
            required=_curve(required, paid=paid),
            scheduled=_curve(scheduled, paid=paid),
            # It runs from the loan's start, so nothing was paid before it.
            original=_curve(original, paid=core.ZERO),
            what_if=_curve(scenario, paid=paid) if scenario else None,
        ),
        comparison=comparison,
        what_if=scenario_out,
    )


def account_summaries(
    session: Session, accounts: Sequence[Account], as_of: date
) -> dict[UUID, dict[str, Any]]:
    """Only loans with terms need a payoff calculation in the account listing."""
    from purser.decimals import plain

    by_id = {a.id: a for a in accounts if a.type == "loan"}
    if not by_id:
        return {}
    grouped: dict[UUID, list[LoanRate]] = {}
    rows_by_id: dict[UUID, LoanTerms] = {}
    for row, rate in session.execute(
        select(LoanTerms, LoanRate)
        .join(LoanRate, LoanRate.account_id == LoanTerms.account_id)
        .where(LoanTerms.account_id.in_(by_id))
        .order_by(LoanRate.effective_on)
    ):
        rows_by_id[row.account_id] = row
        grouped.setdefault(row.account_id, []).append(rate)
    output = {}
    for account_id, row in rows_by_id.items():
        data = _read_terms(row, grouped[account_id])
        inputs = _projection_inputs(session, by_id[account_id], as_of, data)
        assert inputs is not None
        projections = inputs.both()
        due = projections.required.next_payment
        projected = projections.scheduled.payoff_on
        output[account_id] = {
            "loan_annual_rate": plain(core.rate_on(data.rates, as_of).annual_rate),
            "loan_required_payment": plain(due.amount) if due is not None else None,
            "loan_projected_payoff_on": projected.isoformat() if projected is not None else None,
        }
    return output
