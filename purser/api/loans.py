"""Loan terms, dated rate changes and read-only payoff projections."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError

from purser import ledger, loans
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.db import DbSession, consistent_read
from purser.live.topics import FINANCE, LEDGER, SCHEDULES, live
from purser.loan_schemas import PayoffOut, RateInput, TermDate, TermsInput, TermsOut, WhatIfInput

router = APIRouter(prefix="/accounts", tags=["accounts"])
_terms_disclosure = Emits(
    amount=("original_amount", "required_payment", "initial_required_payment", "rates[].payment"),
    description=("adjustable.index", "rates[].note"),
)
_payoff_disclosure = Emits(
    amount=(
        "scheduled_payment",
        "required_payment",
        "next_due_amount",
        "comparison[].paid_per_period",
        "curves.required.balloon.amount",
        "curves.scheduled.balloon.amount",
        "curves.original.balloon.amount",
        "curves.what_if.balloon.amount",
        "what_if.extra",
        "what_if.once_amount",
    ),
)


def _handle(error: ledger.LedgerError) -> HTTPException:
    return HTTPException(404 if isinstance(error, ledger.NotFoundError) else 422, str(error))


@router.get("/{account_id}/loan-terms", dependencies=[disclose(_terms_disclosure)])
@live(LEDGER, SCHEDULES)
def get_loan_terms(account_id: UUID, token: ReadToken, session: DbSession) -> TermsOut | None:
    """Read the loan's terms and each recorded rate period."""
    consistent_read(session)
    try:
        return loans.get_terms(session, ledger.get_account(session, account_id))
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


@router.put(
    "/{account_id}/loan-terms",
    response_model=TermsOut,
    responses={204: {"description": "Terms set by a write-only token."}},
    dependencies=[disclose(_terms_disclosure)],
)
def put_loan_terms(
    account_id: UUID, body: TermsInput, token: WriteToken, session: DbSession
) -> TermsOut | Response:
    """Set loan terms and the original rate. Later rate changes stay recorded."""
    try:
        loans.set_terms(session, account_id, body, token=token)
        result = (
            loans.get_terms(session, ledger.get_account(session, account_id))
            if security.can_read(token.scopes)
            else None
        )
        session.commit()
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return result if result is not None else Response(status_code=204)


@router.delete("/{account_id}/loan-terms", status_code=204)
def delete_loan_terms(account_id: UUID, token: WriteToken, session: DbSession) -> Response:
    """Remove the loan's terms and rate history."""
    try:
        loans.delete_terms(session, account_id, token=token)
        session.commit()
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return Response(status_code=204)


@router.post(
    "/{account_id}/loan-terms/rates",
    dependencies=[disclose(Emits(amount=("payment",), description=("note",)))],
)
def post_loan_rate(
    account_id: UUID, body: RateInput, token: WriteToken, session: DbSession
) -> RateInput:
    """Record or update a rate change, optionally including the lender's payment."""
    try:
        loans.change_rate(session, account_id, body.effective_on, body, token=token)
        session.commit()
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return body


@router.delete("/{account_id}/loan-terms/rates", status_code=204)
def delete_loan_rate(
    account_id: UUID,
    token: WriteToken,
    session: DbSession,
    effective_on: Annotated[TermDate, Query()],
) -> Response:
    """Remove a rate change by its effective date."""
    try:
        loans.change_rate(session, account_id, effective_on, None, token=token)
        session.commit()
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return Response(status_code=204)


@router.get("/{account_id}/payoff", dependencies=[disclose(_payoff_disclosure)])
@live(*FINANCE)
def get_loan_payoff(
    account_id: UUID,
    token: ReadToken,
    session: DbSession,
    extra: Annotated[str, Query(description="Extra amount each payment as a decimal string")] = "0",
    once_amount: Annotated[
        str | None, Query(description="One-time amount as a decimal string")
    ] = None,
    once_on: Annotated[TermDate | None, Query()] = None,
    recast: Annotated[bool, Query()] = False,
    rate: Annotated[
        str | None, Query(description="Adjustable annual percentage rate as a decimal string")
    ] = None,
) -> PayoffOut | None:
    """Compare loan payments from the balance dated today, with an unsaved what-if."""
    consistent_read(session)
    try:
        options = WhatIfInput.model_validate(
            dict(extra=extra, once_amount=once_amount, once_on=once_on, recast=recast, rate=rate)
        )
        return loans.payoff(session, ledger.get_account(session, account_id), options)
    except ValidationError as exc:
        raise HTTPException(422, jsonable_encoder(exc.errors(include_context=False))) from exc
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
