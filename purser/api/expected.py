"""Expected rows a person acts on where Needs attention lists them (issue
#1188, decision 231): find the payment, mark paid, change the date, skip,
remind tomorrow. The service is ``purser.expected``."""

import uuid
from datetime import date as date_type
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from purser import due_entries, expected, match_criteria, matching, transaction_identity
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.api.matching import MatchBankTextOut
from purser.db import DbSession
from purser.decimals import PlainDecimal
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import LEDGER, SCHEDULES, live

router = APIRouter(prefix="/expected", tags=["expected"])

SETTLED_CODE = "expected_settled"

Flow = Literal["payment", "income", "transfer"]
Attention = Literal["late_bill", "unmatched_entry"]
ResolutionKind = Literal["matched", "posted", "skipped", "cancelled", "removed", "changed"]


class ResolutionOut(BaseModel):
    """What happened to an expected row that is no longer open."""

    kind: ResolutionKind = Field(
        description=(
            "matched: a bank transaction matched it · posted: it was recorded as paid (or counts "
            "as pending) · skipped: an occurrence of a series was skipped · cancelled: a one-time "
            "payment was cancelled or a hand entry deleted · removed: its schedule changed and "
            "no longer plans it · changed: anything else (a match undone since: its open copy "
            "is listed in its place)"
        )
    )
    auto: bool | None = Field(
        default=None, description="matched: the matcher decided it, not a person or an agent"
    )
    status: str | None = Field(default=None, description="posted: the row's status now")
    transaction_id: uuid.UUID | None = Field(
        default=None,
        description="matched: the row that stands for the bank line now · posted: the row itself",
    )
    date: date_type | None = None
    amount: PlainDecimal | None = None
    payee: str | None = None
    description: str | None = None


class SettledDetail(BaseModel):
    """The `detail` of a 409: the row is no longer open and nothing changed."""

    code: Literal["expected_settled"]
    message: str
    resolution: ResolutionOut = Field(
        description="what happened to it, without payee, description or amount: "
        "GET /expected/{transaction_id} has them"
    )


class SettledError(BaseModel):
    detail: SettledDetail


_SETTLED: dict[int | str, dict[str, Any]] = {
    409: {
        "model": SettledError,
        "description": "The expected row is no longer open (matched, recorded as paid, skipped "
        "or cancelled since it was listed). Nothing was changed; `detail.resolution` says what "
        "happened to it.",
    }
}


class ExpectedOut(BaseModel):
    transaction_id: uuid.UUID
    open: bool = Field(
        description="still open for the actions here; false for an occurrence its schedule "
        "entered, which only a bank transaction can match (`can_match`)"
    )
    can_match: bool = Field(description="eligible for Find payment and matching")
    status: str
    account_id: uuid.UUID | None = Field(description="the account the row is listed on")
    account_name: str | None
    currency: str | None
    counterparty_name: str | None = Field(description="a transfer's other account")
    payee: str | None
    description: str | None
    date: date_type
    amount: PlainDecimal | None = Field(description="the leg on `account_id`, signed")
    flow: Flow = Field(description="what the money does, seen from `account_id`")
    connected: bool = Field(
        description=(
            "one of the row's accounts has a bank feed: a bank transaction can come for it (find "
            "it with GET /expected/{transaction_id}/candidates). false: nothing will arrive, so "
            "POST /expected/{transaction_id}/settle records what was paid. On a loan or property "
            "with a feed that transaction need not come, and settle enters a planned payment "
            "as pending"
        )
    )
    schedule_id: uuid.UUID | None
    one_time: bool = Field(description="no series behind it: no schedule, or a one-time one")
    recurring: bool = Field(description="an occurrence of a repeating schedule")
    next_date: date_type | None = Field(
        description="recurring: when the series comes next after this occurrence"
    )
    hand_entry: bool
    late: bool
    attention: Attention | None = Field(
        description="the Needs attention type that lists it today, if any"
    )
    remind_on: date_type | None = Field(
        description="the ledger day Needs attention lists it again, while that is ahead"
    )
    change_note: str | None = None
    ledger_today: date_type = Field(description="the ledger day: date choices count from it")
    resolution: ResolutionOut | None = Field(
        description="what happened to it, once `open` is false"
    )


class CandidateOut(BaseModel):
    transaction_id: uuid.UUID
    account_id: uuid.UUID
    account_name: str
    date: date_type
    amount: PlainDecimal = Field(description="the bank transaction's leg on `account_id`, signed")
    payee: str | None
    description: str | None
    status: str = Field(description="posted: a pending bank transaction is not offered")
    days_apart: int = Field(description="bank date minus expected date, in days")
    amount_difference: PlainDecimal = Field(description="bank amount minus expected amount")
    in_automatic_window: bool = Field(
        description="dated within the window the matcher checks on its own"
    )


class CandidatesOut(BaseModel):
    transaction_id: uuid.UUID
    days: int = Field(description="how far from the expected date this search reached")
    automatic_days: int = Field(
        description="the window the matcher checks on its own: the schedule's match_days, or "
        "the household's entry match window for a row no schedule made"
    )
    wider_days: int | None = Field(
        description="the `days` that searches more dates; null when this was the widest"
    )
    rows: list[CandidateOut] = Field(description="best first, at most 25")
    truncated: bool = Field(description="more rows were found than are listed")


class LinkIn(BaseModel):
    posted_id: uuid.UUID = Field(description="the bank transaction that paid it (a candidate)")


class SettleIn(BaseModel):
    amount: PlainDecimal | None = Field(
        default=None,
        description="what was actually paid: the leg on the row's account, signed as "
        "GET /expected/{transaction_id} shows `amount`; omit to keep the planned amount",
    )
    date: date_type | None = Field(
        default=None, description="the day it was paid; omit to keep the planned date"
    )


class RescheduleIn(BaseModel):
    note: str | None = Field(default=None, max_length=200)
    date: date_type = Field(description="the new expected date, for this row only")


class ActionOut(BaseModel):
    transaction_id: uuid.UUID
    status: str = Field(description="the expected row's status after the action")
    date: date_type
    remind_on: date_type | None = None
    match_id: uuid.UUID | None = Field(default=None, description="link: the confirmed match")
    posted_id: uuid.UUID | None = Field(default=None, description="link: the bank transaction")
    bank_text: MatchBankTextOut | None = Field(
        default=None,
        description="link: whether the schedule looks for the bank's text, as POST /matching/match "
        "answers it; null when no schedule made the entry",
    )


class RescheduleOut(ActionOut):
    change_note: str | None = None


async def settled_handler(request: Request, exc: Exception) -> JSONResponse:
    """409 for a request about an expected row that is no longer open: what
    settled it, by ids and dates only (the read has the rest under the
    caller's disclosure). Registered on the app; the request's session is
    closed by its dependency, with nothing written."""
    assert isinstance(exc, expected.AlreadySettled)
    found = {
        k: v
        for k, v in exc.resolution.items()
        if k in ("kind", "auto", "status", "transaction_id", "date")
    }
    body = SettledError(
        detail=SettledDetail(
            code="expected_settled", message=str(exc), resolution=ResolutionOut(**found)
        )
    )
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=body.model_dump(mode="json"))


def _handle(exc: LedgerError) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, due_entries.MatchProposed):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.detail)
    if "requires write scope" in str(exc):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


_ROW_EMITS = Emits(
    payee=True,
    narrative=True,
    description=("description", "resolution.description", "change_note"),
    amount=("amount", "resolution.amount", "change_note"),
)


@router.get("/{transaction_id}", dependencies=[disclose(_ROW_EMITS)])
@live(LEDGER, SCHEDULES)
def get_expected(transaction_id: uuid.UUID, token: ReadToken, session: DbSession) -> ExpectedOut:
    """One expected row as its actions need it: what it is, which actions
    fit (`connected`, `one_time`, `recurring`), the series' `next_date`, the
    ledger day, and once it is no longer open what happened to it
    (`resolution`). Any row that counts (pending or posted) reads as
    `posted`."""
    try:
        return ExpectedOut.model_validate(
            expected.describe(
                session, transaction_identity.resolve(session, transaction_id, role="occurrence")
            )
        )
    except LedgerError as exc:
        raise _handle(exc) from exc


@router.get(
    "/{transaction_id}/candidates",
    responses=_SETTLED,
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("rows[].description",),
                amount=("rows[].amount", "rows[].amount_difference"),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
def list_candidates(
    transaction_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    account: Annotated[
        str | None, Query(description="Only search this account, by id or path")
    ] = None,
    days: Annotated[
        int | None,
        Query(
            ge=0,
            le=expected.SEARCH_MAX_DAYS,
            description=(
                "how far from the expected date to search; omit to start with the automatic "
                "window and widen to 30 days if no bank transaction has the exact amount or "
                "meets the bank text rule. "
                "The response's `wider_days` is the value that searches more dates"
            ),
        ),
    ] = None,
) -> CandidatesOut:
    """The posted bank transactions that could match an open expected row, best
    first, for a person to compare and pick from: on one of its accounts, in
    the same direction and currency, that nothing else has matched (the
    matcher's own pool), dated at most `days` from it. Exact amounts come
    first, with agreeing payees before others. Then come agreeing payees
    with different amounts, then the rest. Each group is ordered by
    closest amount and then nearest date. A payee's first word can affect
    the order when both payees start with it and it consists of five or
    more letters. Each row says how far it is from
    the expected row. A pure read; POST
    /expected/{transaction_id}/link matches it to the one picked, at any
    distance in date or amount. What matches on its own does not change."""
    try:
        return CandidatesOut.model_validate(
            expected.candidates(
                session,
                tx_id=transaction_identity.resolve(session, transaction_id, role="occurrence"),
                days=days,
                account=account,
            )
        )
    except expected.AlreadySettled:
        raise
    except LedgerError as exc:
        raise _handle(exc) from exc


def _out(tx: Any, **extra: Any) -> ActionOut:
    return ActionOut(
        transaction_id=tx.id, status=tx.status, date=tx.date, remind_on=tx.remind_on, **extra
    )


@router.post("/{transaction_id}/link", responses=_SETTLED)
def link_expected(
    transaction_id: uuid.UUID, body: LinkIn, token: WriteToken, session: DbSession
) -> ActionOut:
    """Match the expected row to the bank transaction a person picked (write
    scope): the explicit match of POST /matching/match, taken under the
    expected row's lock. 409 when the row is no longer open; 422 when the
    bank transaction is not posted or was matched to something else meanwhile (read
    the candidates again)."""
    try:
        expected_id = transaction_identity.resolve(session, transaction_id, role="occurrence")
        posted_id = transaction_identity.resolve(session, body.posted_id)
        outcome = (
            match_criteria.text_outcome(session, expected_id=expected_id, posted_id=posted_id)
            if security.can_read(token.scopes)
            else None
        )
        match = expected.link(session, tx_id=expected_id, posted_id=posted_id, token=token)
        tx = matching._load_tx(
            session, transaction_identity.resolve(session, transaction_id, role="occurrence")
        )
    except expected.AlreadySettled:
        raise
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _out(
        tx,
        match_id=match.id,
        posted_id=match.posted_id,
        bank_text=MatchBankTextOut(**outcome) if outcome is not None else None,
    )


@router.post("/{transaction_id}/settle", responses=_SETTLED)
def settle_expected(
    transaction_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    body: SettleIn | None = None,
) -> ActionOut:
    """Record the expected row as paid with what was actually paid (write
    scope): Mark paid, Mark received and Record transfer on an account no
    bank feeds. `amount` and `date` replace the planned ones when they
    differ (both legs of a transfer move), then the row itself is posted,
    in one database transaction: once, whole, or not at all. 409 when the
    row is no longer open. 422 on an account a bank feeds (find and link
    the payment instead, or the bank's transaction would count it twice), for a
    planned occurrence with a proposed match (`match_proposed`, with
    `match_id` and `posted_id`: confirm or reject it first), for a `date`
    after the ledger day, and for an `amount` of the opposite sign."""
    payload = body or SettleIn()
    try:
        tx = expected.settle(
            session,
            tx_id=transaction_identity.resolve(session, transaction_id, role="occurrence"),
            token=token,
            amount=payload.amount,
            date=payload.date,
        )
    except expected.AlreadySettled:
        raise
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _out(tx)


@router.post(
    "/{transaction_id}/reschedule",
    responses=_SETTLED,
    dependencies=[disclose(Emits(description=("change_note",), amount=("change_note",)))],
)
def reschedule_expected(
    transaction_id: uuid.UUID, body: RescheduleIn, token: WriteToken, session: DbSession
) -> RescheduleOut:
    """Change the expected date of this one row (write scope). A schedule's
    occurrence keeps its slot and is pinned, so the series is unchanged and
    the rule does not move it back; the forecast and the dates the matcher
    checks follow the new date. Send the current date with a note to keep the
    date and add the note. 409 when the row is no longer open."""
    try:
        tx = expected.reschedule(
            session,
            tx_id=transaction_identity.resolve(session, transaction_id, role="occurrence"),
            date=body.date,
            token=token,
            note=body.note,
        )
    except expected.AlreadySettled:
        raise
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return RescheduleOut(
        **_out(tx).model_dump(),
        change_note=tx.change_note if security.can_read(token.scopes) else None,
    )


@router.post("/{transaction_id}/enter")
def enter_expected(transaction_id: uuid.UUID, token: WriteToken, session: DbSession) -> ActionOut:
    """Enter a scheduled transaction as pending. A live match proposal keeps it planned."""
    try:
        tx = transaction_identity.write(
            session,
            transaction_id,
            lambda exact: due_entries.enter(session, tx_id=exact, token=token),
            role="occurrence",
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _out(tx)


@router.post("/{transaction_id}/skip", responses=_SETTLED)
def skip_expected(transaction_id: uuid.UUID, token: WriteToken, session: DbSession) -> ActionOut:
    """Skip this occurrence of a series, or cancel a one-time payment (write
    scope): the row is voided. A schedule's slot stays filled, so it does
    not come back and the series goes on; a one-time schedule is finished.
    409 when the row is no longer open."""
    try:
        tx = expected.skip(
            session,
            tx_id=transaction_identity.resolve(session, transaction_id, role="occurrence"),
            token=token,
        )
    except expected.AlreadySettled:
        raise
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _out(tx)


@router.post("/{transaction_id}/remind", responses=_SETTLED)
def remind_expected(transaction_id: uuid.UUID, token: WriteToken, session: DbSession) -> ActionOut:
    """Remind me tomorrow (write scope): Needs attention leaves the row out
    of Late bills and Unmatched entries until the next ledger day
    (`remind_on`). Nothing else changes: its date, the forecast and what may
    match it are as before. 409 when the row is no longer open."""
    try:
        tx = expected.remind(
            session,
            tx_id=transaction_identity.resolve(session, transaction_id, role="occurrence"),
            token=token,
        )
    except expected.AlreadySettled:
        raise
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _out(tx)
