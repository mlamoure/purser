"""Matching API: run, review queue, unmatched reports, transfer candidates
(a pure read, and "not a transfer"), transfer confirm."""

import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from purser import hand_entries, matching
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.core import matching as core_matching
from purser.db import DbSession
from purser.ledger import LedgerError, NotFoundError
from purser.models import Match, Posting, Suggestion, Transaction

router = APIRouter(prefix="/matching", tags=["matching"])


class MatchOut(BaseModel):
    id: uuid.UUID
    expected_id: uuid.UUID
    posted_id: uuid.UUID
    score: float
    variance: Decimal | None
    variance_ratio: Decimal | None
    state: str
    # Context of the expected side, so proposal surfaces (register badges,
    # dashboard) can render without a second query per match.
    expected_date: date_type | None = None
    expected_amount: Decimal | None = None
    expected_payee: str | None = None
    expected_description: str | None = None

    @classmethod
    def from_model(
        cls,
        m: Match,
        expected_amount: Decimal | None = None,
        *,
        expected: Transaction | None = None,
    ) -> "MatchOut":
        expected_date: date_type | None = None
        expected_payee: str | None = None
        expected_description: str | None = None
        if expected is not None:
            real = [
                p for p in expected.postings if p.account is not None and not p.account.is_virtual
            ]
            if expected_amount is None and len(real) == 1:
                expected_amount = Decimal(real[0].amount)
            expected_date = expected.date
            expected_payee = expected.payee.name if expected.payee else None
            expected_description = expected.description
        ratio = None
        if m.variance is not None and expected_amount:
            ratio = core_matching.variance_ratio(expected_amount, Decimal(m.variance))
        return cls(
            id=m.id,
            expected_id=m.expected_id,
            posted_id=m.posted_id,
            score=m.score,
            variance=m.variance,
            variance_ratio=ratio,
            state=m.state,
            expected_date=expected_date,
            expected_amount=expected_amount,
            expected_payee=expected_payee,
            expected_description=expected_description,
        )


class UnmatchedOut(BaseModel):
    transaction_id: uuid.UUID
    account_id: uuid.UUID | None = None
    account_path: str | None = None
    account_name: str | None = None
    schedule_id: uuid.UUID | None = None
    schedule_status: str | None = None
    amount_estimated: bool | None = None
    date_estimated: bool | None = None
    date: date_type
    amount: Decimal | None
    payee: str | None
    description: str | None
    aging_days: int
    late: bool = Field(
        default=False,
        description=(
            "a late bill: past its date (aging_days > 0), except that a hand entry (an "
            "expected row a person or an agent entered, with no schedule) dated on or "
            f"before the day it was entered waits {hand_entries.HAND_ENTRY_GRACE_DAYS} days "
            f"(the matcher's {core_matching.DATE_WINDOW_DAYS}-day date window plus "
            f"{hand_entries.HAND_ENTRY_LAG_DAYS}) for its bank row first; always false for posted"
        ),
    )
    has_proposed_match: bool
    proposed_posted_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "the bank row an open match proposal pairs this expected with; "
            "POST /matching/match with this pair confirms the proposal (decision 76)"
        ),
    )
    proposal_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "the open match proposal's id (POST /matching/{match_id}/confirm or /reject); "
            "it also waits in the suggestions inbox as a kind=match card (decision 86)"
        ),
    )


class TransferCandidateOut(BaseModel):
    outgoing_id: uuid.UUID
    incoming_id: uuid.UUID
    amount: Decimal
    date_gap_days: int
    outgoing_description: str | None
    incoming_description: str | None
    suggestion_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "the pair's open kind=transfer_pair card in the suggestions inbox (decide it with "
            "POST /suggestions/{suggestion_id}/decide); null when it has none — a row is still "
            "pending (cards are for posted pairs only), its newer leg is older than the card "
            "window, or no matching pass has run since it appeared. "
            "POST /matching/transfer-candidates/reject says 'not a transfer' either way"
        ),
    )


class RejectTransferCandidateRequest(BaseModel):
    outgoing_id: uuid.UUID
    incoming_id: uuid.UUID
    note: str | None = Field(default=None, description="why it is not a transfer (kept encrypted)")


class RejectTransferCandidateOut(BaseModel):
    suggestion_id: uuid.UUID = Field(
        description="the pair's kind=transfer_pair suggestion, now rejected (exact)"
    )
    status: str = Field(description="rejected")
    already_rejected: bool = Field(
        description="true when the pair was already rejected: nothing changed"
    )


class ManualMatchRequest(BaseModel):
    expected_id: uuid.UUID
    posted_id: uuid.UUID


class ConfirmTransferRequest(BaseModel):
    outgoing_id: uuid.UUID
    incoming_id: uuid.UUID
    remainder_category: str | None = Field(
        default=None,
        description=(
            "split loan payment (DESIGN §3.3, decision 62): an expense category id "
            "or path (e.g. expenses.fees.interest). The two bank legs keep their exact, "
            "unequal amounts (the incoming principal positive and smaller than the "
            "outgoing cash) and the difference books to this category. Omit for an "
            "ordinary transfer (opposite amounts)."
        ),
    )


class RuleConfirmedOut(BaseModel):
    """A match a schedule's amount match settled on its own (#705,
    decisions 142 and 186), from the schedule account's side."""

    match_id: uuid.UUID
    schedule_id: uuid.UUID
    label: str = Field(description="the payee, else a transfer's other account")
    account_id: uuid.UUID
    account_name: str
    expected_date: date_type
    expected_amount: Decimal
    posted_date: date_type
    posted_amount: Decimal
    posted_description: str | None = Field(description="the bank's text for its row")
    variance: Decimal = Field(description="posted - expected")
    rule: Literal["exact", "within", "any"]
    decided_at: datetime


class ReturnedToReviewOut(BaseModel):
    match_id: uuid.UUID = Field(description="the new proposal, review_reason=returned")
    suggestion_id: uuid.UUID | None = Field(
        default=None, description="its open kind=match card in the suggestions inbox"
    )


def _handle(exc: LedgerError) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if "requires write scope" in str(exc):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


@router.post("/run")
def run_matching(token: WriteToken, session: DbSession) -> dict[str, int]:
    """Score open expected transactions against imported reality."""
    stats = matching.run_matching(session, actor_token_id=token.id)
    session.commit()
    return stats


@router.get(
    "/proposed",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=("[].expected_description",),
                amount=("[].expected_amount", "[].variance"),
            )
        )
    ],
)
def list_proposed(token: ReadToken, session: DbSession) -> list[MatchOut]:
    rows = list(
        session.execute(
            select(Match).where(Match.state == "proposed").order_by(Match.created_at)
        ).scalars()
    )
    expected_by_id: dict[uuid.UUID, Transaction] = {}
    if rows:
        expected_by_id = {
            t.id: t
            for t in session.execute(
                select(Transaction)
                .options(
                    selectinload(Transaction.postings).selectinload(Posting.account),
                    selectinload(Transaction.payee),
                )
                .where(Transaction.id.in_({m.expected_id for m in rows}))
            ).scalars()
        }
    return [MatchOut.from_model(m, expected=expected_by_id.get(m.expected_id)) for m in rows]


@router.get(
    "/unmatched",
    dependencies=[
        disclose(
            Emits(
                payee=True, narrative=True, description=("[].description",), amount=("[].amount",)
            )
        )
    ],
)
def list_unmatched(
    token: ReadToken,
    session: DbSession,
    direction: Annotated[Literal["expected", "posted"], Query()] = "expected",
) -> list[UnmatchedOut]:
    """Both directions with aging: expected-but-missing (late bills) and
    posted-but-unexpected (new-spend triage)."""
    try:
        rows = matching.list_unmatched(session, direction=direction)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return [UnmatchedOut(**r) for r in rows]


@router.get(
    "/transfer-candidates",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("[].incoming_description", "[].outgoing_description"),
                amount=("[].amount",),
            )
        )
    ],
)
def transfer_candidates(
    token: ReadToken,
    session: DbSession,
    lookback_days: Annotated[
        int | None,
        Query(
            ge=0,
            le=matching.CANDIDATE_LOOKBACK_MAX_DAYS,
            description=(
                "only pairs whose newer leg is at most this many days old (0 = dated today, "
                "at most 36500); omit for the whole history"
            ),
        ),
    ] = None,
) -> list[TransferCandidateOut]:
    """Opposite-amount pairs across accounts that nothing linked on its own —
    candidates only, never merged without confirm. A pure read: it emits
    nothing and writes nothing (the matching pass after each import, and the
    daily job, emits `transfer.candidate` and keeps the inbox cards). Pairs
    a person unlinked or rejected as not a transfer are left out; each pair
    names its open inbox card, `suggestion_id`, when it has one."""
    try:
        rows = matching.list_transfer_candidates(session, lookback_days=lookback_days)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return [TransferCandidateOut(**r) for r in rows]


class TransferPartnerOut(BaseModel):
    id: uuid.UUID
    date: date_type
    amount: Decimal
    payee: str | None
    description: str | None
    days_apart: int


class TransferPartnersOut(BaseModel):
    window_days: int = Field(
        description="the household's transfer window (Settings): a row within it is the one "
        "'Transfer to' merges on its own"
    )
    rows: list[TransferPartnerOut]


@router.get(
    "/transfer-partners",
    dependencies=[
        disclose(Emits(payee=True, description=("rows[].description",), amount=("rows[].amount",)))
    ],
)
def transfer_partners(
    token: ReadToken,
    session: DbSession,
    transaction_id: Annotated[uuid.UUID, Query(description="the bank row to link")],
    account: Annotated[str, Query(description="the other account, id or path")],
) -> TransferPartnersOut:
    """The rows a person may link `transaction_id` with by hand as a transfer
    to `account`, whatever their dates: that account's live one-sided bank
    rows of exactly the opposite amount, nearest date first, at most 5. A
    pure read; POST /matching/confirm-transfer links the one picked. The
    register asks this when "Transfer to" finds no row within the window."""
    from purser import appsettings, transfers
    from purser import ledger as ledger_service

    try:
        row = session.get(Transaction, transaction_id)
        if row is None:
            raise NotFoundError(f"transaction {transaction_id} not found")
        target = ledger_service.resolve_account(session, account)
        if target.is_virtual:
            raise LedgerError(f"{target.path} is a category: a transfer connects two accounts")
        found = transfers.transfer_partners(session, row=row, account_id=target.id)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return TransferPartnersOut(
        window_days=appsettings.transfer_window_days(),
        rows=[
            TransferPartnerOut(
                id=t.id,
                date=t.date,
                amount=Decimal(leg.amount),
                payee=t.payee.name if t.payee else None,
                description=t.description,
                days_apart=abs((t.date - row.date).days),
            )
            for t in found
            if (leg := matching._real_leg(t)) is not None
        ],
    )


@router.post("/transfer-candidates/reject")
def reject_transfer_candidate(
    body: RejectTransferCandidateRequest, token: WriteToken, session: DbSession
) -> RejectTransferCandidateOut:
    """Not a transfer (write scope, like rejecting the card): remember that
    these two rows are not one transfer, whether or not the pair has an
    inbox card and however old it is. The pair's kind=transfer_pair
    suggestion is rejected — written rejected when it had no card — and from
    then on the automatic link paths, the candidate list and the inbox leave
    the pair alone; an explicit confirm-transfer can still link it. Repeating
    it changes nothing (`already_rejected`). 422 when the rows no longer
    pair: both must be live one-sided bank rows of exactly opposite amounts
    on two accounts, at most 14 days apart (the widest reach of any
    recommendation: the 7-day band, a transfer_link rule's own window)."""
    from purser import suggestions as suggestions_service

    try:
        row, changed = suggestions_service.reject_transfer_pair(
            session,
            outgoing_id=body.outgoing_id,
            incoming_id=body.incoming_id,
            token=token,
            note=body.note,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return RejectTransferCandidateOut(
        suggestion_id=row.id, status=row.status, already_rejected=not changed
    )


@router.post("/{match_id}/confirm")
def confirm_match(match_id: uuid.UUID, token: WriteToken, session: DbSession) -> MatchOut:
    try:
        match = matching.confirm_match(session, match_id=match_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return MatchOut.from_model(match)


@router.post("/{match_id}/reject")
def reject_match(match_id: uuid.UUID, token: WriteToken, session: DbSession) -> MatchOut:
    try:
        match = matching.reject_match(session, match_id=match_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return MatchOut.from_model(match)


@router.post("/match")
def manual_match(body: ManualMatchRequest, token: WriteToken, session: DbSession) -> MatchOut:
    """Mark an expected row paid by a bank row (write scope). When the matcher
    already proposed exactly this pair (the unmatched report's
    `proposed_posted_id`), the proposal is confirmed in place; a bank row
    proposed for a different expected is refused, naming it (decision 76)."""
    try:
        match = matching.manual_match(
            session, expected_id=body.expected_id, posted_id=body.posted_id, token=token
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return MatchOut.from_model(match)


@router.get(
    "/auto-confirmed",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("[].posted_description", "[].label"),
                amount=("[].expected_amount", "[].posted_amount", "[].variance"),
            )
        )
    ],
)
def list_auto_confirmed(
    token: ReadToken,
    session: DbSession,
    days: Annotated[
        int, Query(ge=1, le=90, description="how far back, by when the rule confirmed")
    ] = matching.RULE_CONFIRMED_DAYS,
    account: Annotated[str | None, Query(description="account id or path")] = None,
) -> list[RuleConfirmedOut]:
    """What a schedule's amount match settled on its own lately (decisions
    142 and 186),
    newest first: each scheduled amount against what the bank posted, so a
    difference nobody reviewed is still in view. POST
    /matching/{match_id}/review sends one back to review."""
    from purser import ledger as ledger_service

    try:
        account_id = (
            ledger_service.resolve_account(session, account).id if account is not None else None
        )
        rows = matching.list_rule_confirmed(session, days=days, account_id=account_id)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return [RuleConfirmedOut(**r) for r in rows]


@router.post("/{match_id}/review")
def return_to_review(
    match_id: uuid.UUID, token: WriteToken, session: DbSession
) -> ReturnedToReviewOut:
    """Send a confirmed match back to review (write scope, #705): the
    settlement is released as by unmatch, and the same pair is proposed
    again with its card open in the suggestions inbox. The matcher leaves a
    returned pair to the person, and a schedule rule never confirms that
    occurrence again. 422 when the bank row has moved on (unmatch instead)."""
    from purser import suggestions as suggestions_service

    try:
        proposal = matching.return_to_review(session, match_id=match_id, token=token)
        expected = session.get(Transaction, proposal.expected_id)
        assert expected is not None
        card = session.execute(
            select(Suggestion).where(
                Suggestion.fingerprint
                == suggestions_service.match_fingerprint(expected, proposal.posted_id)
            )
        ).scalar_one_or_none()
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return ReturnedToReviewOut(
        match_id=proposal.id,
        suggestion_id=card.id if card is not None and card.status == "open" else None,
    )


@router.post("/{match_id}/unmatch")
def unmatch(match_id: uuid.UUID, token: WriteToken, session: DbSession) -> dict[str, str]:
    try:
        clone = matching.unmatch(session, match_id=match_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return {"recreated_expected_id": str(clone.id)}


@router.post("/confirm-transfer")
def confirm_transfer(
    body: ConfirmTransferRequest, token: WriteToken, session: DbSession
) -> dict[str, str]:
    """Merge a one-sided pair into ONE transfer (write scope). With
    `remainder_category` it is a split loan payment: exact cash and principal
    legs plus one interest/fee posting; the response then also carries
    `remainder` and `remainder_category`. An ordinary confirm also proposes a
    payee-scoped transfer_link rule in the suggestions inbox (never active
    until accepted and its link count confirmed); the response then carries
    that suggestion's `suggestion_id`. A pair with an open kind=transfer_pair
    card accepts that card."""
    try:
        merged, suggestion = matching.confirm_transfer_and_propose(
            session,
            outgoing_id=body.outgoing_id,
            incoming_id=body.incoming_id,
            token=token,
            remainder_category_ref=body.remainder_category,
        )
        result = matching.transfer_confirmation(merged, suggestion)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return result
