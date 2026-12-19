"""Hand-valued assets: changes in value (#566, DESIGN §8, decision 113).

A ``property`` account is a ledger. A change in its value is an entry against
the system account ``equity.revaluation``; its value on a date is set through
``POST /accounts/{id}/reconcile``, which posts the difference the same way.
"""

import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from purser import assets, clock, equity, ledger, networth, transaction_identity
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, disclose
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.live.topics import FINANCE, live
from purser.models import Account

router = APIRouter(tags=["assets"])


class EquityPartOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    first_common_on: date
    down_payment: PlainDecimal
    principal_paid_down: PlainDecimal
    change_in_value: PlainDecimal
    improvements: PlainDecimal


class EquityPointOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    date: date
    value: PlainDecimal
    owed: PlainDecimal


class EquityLoanOut(BaseModel):
    account_id: uuid.UUID
    currency: str
    owed: PlainDecimal


class EquitySummary(BaseModel):
    account_id: uuid.UUID
    currency: str
    as_of: date
    value: PlainDecimal
    owed: PlainDecimal | None
    equity: PlainDecimal | None
    owned_percent: PlainDecimal | None
    loan_to_value_percent: PlainDecimal | None
    breakdown: EquityPartOut | None
    principal_paid_this_year: PlainDecimal | None


class EquityOut(EquitySummary):
    has_linked_loans: bool
    loans: list[EquityLoanOut]
    series: list[EquityPointOut]
    follows_schedule: bool
    holds_owed: bool


def equity_summary(account: Account, report: equity.EquityLedger) -> EquitySummary:
    owed = percent = loan_to_value = None
    if report.equity is not None:
        owed = report.value - report.equity
        if report.value != 0:
            percent = (report.equity * 100 / report.value).quantize(
                Decimal(1), rounding=ROUND_HALF_UP
            )
            loan_to_value = 100 - percent
    return EquitySummary(
        account_id=account.id,
        currency=account.currency.strip(),
        as_of=report.as_of,
        value=report.value,
        owed=owed,
        equity=report.equity,
        owned_percent=percent,
        loan_to_value_percent=loan_to_value,
        breakdown=EquityPartOut.model_validate(report.breakdown) if report.breakdown else None,
        principal_paid_this_year=report.principal_paid_this_year,
    )


@router.get("/accounts/{account_id}/equity", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def account_equity(account_id: uuid.UUID, token: ReadToken, session: DbSession) -> EquityOut:
    """Read current property equity, its ledger breakdown and monthly history.

    The future uses Your schedule for loans with terms, booked property entries
    on their dates and the last recorded value after them.
    """
    consistent_read(session)
    try:
        account = ledger.get_account(session, account_id)
        report = equity.read_ledger(session, account, as_of=clock.ledger_today())
        future = equity.forecast(session, report)
        return EquityOut(
            **equity_summary(account, report).model_dump(),
            has_linked_loans=report.has_linked_loans,
            loans=[
                EquityLoanOut(
                    account_id=loan.id,
                    currency=loan.currency.strip(),
                    owed=report.live_owed[loan.id],
                )
                for loan in report.loans
            ],
            series=[EquityPointOut.model_validate(p) for p in [*report.history, *future.points]],
            follows_schedule=future.follows_schedule,
            holds_owed=future.holds_owed,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


class ValueChangeCreate(BaseModel):
    as_of: date = Field(
        description="The day the value changed: today (household time zone) or earlier. "
        "A backdated change moves every balance after it, like any transaction."
    )
    amount: PlainDecimal = Field(
        decimal_places=4,
        max_digits=20,
        description="The change, signed in ledger sign: positive when an asset gained value or "
        "a loan's amount owed fell, negative the other way. Nonzero.",
    )
    note: str | None = Field(
        default=None,
        max_length=500,
        description="Where the figure came from (an appraisal, an estimate). Stored "
        "encrypted as the entry's description.",
    )
    kind: Literal["revaluation", "capital"] = Field(
        default="revaluation",
        description="`revaluation` (default): a change in the asset's market value, against "
        "the system account `equity.revaluation`. `capital`: money put into the asset that no "
        "tracked account paid — its purchase before your history, an improvement paid in "
        "cash — against `equity.capital`, so it never counts as a gain. (Money paid from a "
        "tracked account is a transfer to the asset instead.)",
    )
    reference: str | None = Field(
        default=None,
        max_length=100,
        description="Optional identifier that makes a retry safe: a repeated reference on "
        "the account posts nothing and answers with the first change (200, `created: "
        "false`). Letters, digits, '.', '_', ':' and '-' only (stored in plaintext).",
    )


class ValueChangeOut(BaseModel):
    transaction_id: uuid.UUID  # the entry (or, for a reversal, its zero replacement)
    account_id: uuid.UUID
    as_of: date
    amount: PlainDecimal  # signed change on the asset
    kind: Literal["revaluation", "capital"]
    created: bool  # false: a repeated reference answered with the first change
    reversed: bool  # the change has been reversed
    balance: PlainDecimal  # the asset's value now (pending + posted, every date)


def _handle(exc: ledger.LedgerError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if isinstance(exc, ledger.NotFoundError) else 422
    return HTTPException(code, str(exc))


def _out(session: Session, change: assets.ValueChange) -> ValueChangeOut:
    balance = ledger.account_balances(session, [change.account.id]).get(
        change.account.id, Decimal(0)
    )
    return ValueChangeOut(
        transaction_id=change.transaction.id,
        account_id=change.account.id,
        as_of=change.transaction.date,
        amount=change.amount,
        kind="capital" if ledger.is_capital(change.transaction.postings) else "revaluation",
        created=change.created,
        reversed=change.reversed,
        balance=balance,
    )


@router.post(
    "/accounts/{account_id}/value-changes",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "A repeated reference: the first change, nothing posted."}},
)
def record_value_change(
    account_id: uuid.UUID,
    body: ValueChangeCreate,
    token: WriteToken,
    session: DbSession,
    response: Response,
    background_tasks: BackgroundTasks,
) -> ValueChangeOut:
    """Record a change in a hand-valued asset's value (type `property`) or a
    loan's balance: one posted entry dated `as_of` between the account and
    the system account `equity.revaluation`, so net worth moves and spending
    reports do not. `kind` `capital` is for an asset only. To
    set the value on a date instead ("worth X"), use `POST
    /accounts/{id}/reconcile`. A wrong change is undone with `POST
    /value-changes/{transaction_id}/reverse`."""
    try:
        change = assets.record_value_change(
            session,
            account_ref=str(account_id),
            as_of=body.as_of,
            amount=body.amount,
            note=body.note,
            reference=body.reference,
            token=token,
            kind=body.kind,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if change.created:
        background_tasks.add_task(networth.consume_watermark)
    else:
        response.status_code = status.HTTP_200_OK
    return _out(session, change)


class DisposeRequest(BaseModel):
    as_of: date = Field(
        description="The sale (or disposal) date: today or earlier, and on or after the "
        "asset's latest entry."
    )
    note: str | None = Field(
        default=None,
        max_length=500,
        description="What happened (sold, traded in, written off); kept on the closing entry.",
    )
    dry_run: bool = Field(default=False, description="Answer the same, writing nothing.")


class DisposalOut(BaseModel):
    account_id: uuid.UUID
    as_of: date
    value_before: PlainDecimal  # the asset's value on as_of before the closing change
    closing_change: PlainDecimal  # posted against equity.revaluation; 0 = nothing posted
    gain: PlainDecimal  # all its changes in value, the closing one included
    money_put_in: PlainDecimal  # purchase and transfers before the closing change (proceeds out)
    dry_run: bool


@router.post("/accounts/{account_id}/dispose")
def dispose_asset(
    account_id: uuid.UUID,
    body: DisposeRequest,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> DisposalOut:
    """Sell, trade in or write off a hand-valued asset. Record the sale's money
    first, as transfers out of the asset dated on or before `as_of` (the
    proceeds deposit, a loan payoff). What is then left on the asset is the
    rest of its change in value — a gain or a loss at sale, or its whole value
    for a write-off — and is posted against `equity.revaluation` on `as_of`;
    the account closes at zero. `dry_run` shows the figures first."""
    try:
        result = assets.dispose(
            session,
            account_ref=str(account_id),
            as_of=body.as_of,
            note=body.note,
            dry_run=body.dry_run,
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if body.dry_run:
        session.rollback()
    else:
        session.commit()
        background_tasks.add_task(networth.consume_watermark)
    return DisposalOut(
        account_id=result.account.id,
        as_of=result.as_of,
        value_before=result.value_before,
        closing_change=result.closing_change,
        gain=result.gain,
        money_put_in=result.money_put_in,
        dry_run=result.dry_run,
    )


@router.post("/value-changes/{transaction_id}/reverse")
def reverse_value_change(
    transaction_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> ValueChangeOut:
    """Undo a change in an asset's value — one recorded here or posted by a
    reconcile — through the ledger's reversal pair. The answer's
    `transaction_id` is the zero replacement that records the undo; `amount`
    is the change it took back."""
    try:
        change = assets.reverse_value_change(
            session,
            transaction_id=transaction_identity.resolve(session, transaction_id),
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return _out(session, change)
