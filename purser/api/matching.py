"""Matching API: run, review queue, unmatched reports, transfer candidates
(a pure read, and "not a transfer"), transfer confirm."""

import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from purser import (
    hand_entries,
    match_criteria,
    matching,
    replacement,
    schedule_lines,
    splits,
    transaction_identity,
)
from purser import suggestions as suggestion_service
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.core import matching as core_matching
from purser.db import DbSession
from purser.decimals import PlainDecimal
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import LEDGER, SCHEDULES, live
from purser.models import Account, Match, Posting, Schedule, ScheduleLine, Suggestion, Transaction
from purser.schedule_lines import Placement

router = APIRouter(prefix="/matching", tags=["matching"])


class MatchLineOut(BaseModel):
    target: str = Field(description="category path, or [account path] for an account line")
    amount: PlainDecimal = Field(description="the line's share of the amount, in its sign")


class RecordedLineOut(MatchLineOut):
    difference: PlainDecimal | None = Field(
        default=None,
        description="on the one line that takes the difference from the scheduled lines: how "
        "much; null on every other line",
    )
    scheduled_amount: PlainDecimal | None = Field(
        default=None,
        description="on the line that takes the difference: its amount before it; null when the "
        "line was added for the difference",
    )


class DifferencePlacementOut(BaseModel):
    """Where the difference goes if the match is confirmed now (decision 493),
    so no app works it out."""

    amount: PlainDecimal = Field(description="the difference, in the bank transaction's sign")
    more: bool = Field(description="true: more money than expected; false: less")
    against: Literal["scheduled", "lines"] = Field(
        description="what it is a difference from: the scheduled amount, or the total of the "
        "schedule's lines where that is another figure"
    )
    goes: Literal["line", "added", "ask", "left", "category"] = Field(
        description="line = onto the line target; added = onto a line added for it, to target; "
        "ask = nothing is split until a person says so, and the split card proposes target; "
        "left = no line takes it, so that amount is left to place; category = the whole "
        "transaction is in target, which includes it"
    )
    target: str | None = Field(
        description="category path, or [account path]; null for left. income.uncategorized and "
        "expenses.uncategorized are lines that ask for a category"
    )
    scheduled_amount: PlainDecimal | None = Field(
        default=None, description="that line's amount before the difference; null when added"
    )
    new_amount: PlainDecimal | None = Field(
        default=None,
        description="that line's amount with it. Zero: the line is not written, so "
        "recorded_lines leaves it out",
    )
    can_change: bool = Field(
        description="confirming takes difference_category to put it somewhere else"
    )
    can_keep: bool = Field(
        description="confirming also takes keep_for_schedule, to keep that choice for the schedule"
    )


class MatchBankTextOut(BaseModel):
    """Whether the bank's text agreed with the schedule (#1622), and what the
    schedule could look for next time when it did not."""

    schedule_id: uuid.UUID
    accepted: bool = Field(description="the schedule's bank-text criterion took the transaction")
    offer: str | None = Field(
        default=None,
        description="not accepted: the bank text to offer, a starting point to trim to the words "
        "that name the payee. Add it with PATCH "
        "/schedules/{schedule_id} {add_payee_match_text}. Null when there is nothing to offer: "
        "the text is all numbers, or the schedule has no occurrence left to match or no room "
        "for another",
    )


class MatchOut(BaseModel):
    id: uuid.UUID
    expected_id: uuid.UUID
    posted_id: uuid.UUID
    score: float
    variance: PlainDecimal | None
    variance_ratio: PlainDecimal | None
    state: str
    # Context of the expected side, so proposal surfaces (register badges,
    # dashboard) can render without a second query per match.
    expected_date: date_type | None = None
    expected_amount: PlainDecimal | None = None
    expected_payee: str | None = None
    expected_description: str | None = None
    schedule_name: str | None = Field(
        default=None, description="the schedule whose occurrence this is; null for an entry"
    )
    expected_category: str | None = Field(
        default=None,
        description="the expected row's category path; null for a split (see expected_lines) "
        "and for a transfer",
    )
    expected_lines: list[MatchLineOut] = Field(
        default_factory=list,
        description="the lines the bank transaction is split into on a match: the expected "
        "split's, "
        "or its schedule's; empty for a one-category row",
    )
    # What confirming makes of the bank row (decision 426). The expected_*
    # fields above keep their meaning: released clients read them (312).
    expected_row_amount: PlainDecimal | None = Field(
        default=None,
        description="proposed only: the expected amount on the bank transaction's account, "
        "also where "
        "expected_amount is null (a transfer, a split with an account line)",
    )
    recorded_category: str | None = Field(
        default=None,
        description="proposed only: the category path the bank transaction is recorded in if "
        "the match "
        "is confirmed now; null when it is split (see recorded_lines) and for a transfer",
    )
    recorded_lines: list[RecordedLineOut] = Field(
        default_factory=list,
        description="proposed only: the lines the bank transaction is recorded as if the match is "
        "confirmed now, the difference placed by the schedule's rule; they sum to the bank "
        "transaction's amount. Empty for a one-category row",
    )
    asks_first: bool = Field(
        default=False,
        description="true: confirming does not split the row. It is recorded in "
        "recorded_category, and recorded_lines are what its split card then proposes",
    )
    difference_placement: DifferencePlacementOut | None = Field(
        default=None,
        description="proposed only: where the difference between the amounts goes; null when "
        "there is none, and when the match changes no category (a transfer, a row already split)",
    )
    bank_text: MatchBankTextOut | None = Field(
        default=None,
        description="on the answer to a match a person just made or confirmed; null when no "
        "schedule made the entry, and on every other read",
    )

    @classmethod
    def from_model(
        cls,
        m: Match,
        expected_amount: Decimal | None = None,
        *,
        expected: Transaction | None = None,
        schedule: Any = None,
        split_lines: list[dict[str, Any]] | None = None,
        row_amount: Decimal | None = None,
        category: Account | None = None,
        placement: Placement | None = None,
        difference: DifferencePlacementOut | None = None,
    ) -> "MatchOut":
        expected_date: date_type | None = None
        expected_payee: str | None = None
        expected_description: str | None = None
        expected_category: str | None = None
        lines: list[MatchLineOut] = []
        if expected is not None:
            real = [
                p for p in expected.postings if p.account is not None and not p.account.is_virtual
            ]
            if expected_amount is None and len(real) == 1:
                expected_amount = Decimal(real[0].amount)
            expected_date = expected.date
            expected_payee = expected.payee.name if expected.payee else None
            expected_description = expected.description
            if expected.split_account_id is not None:
                # An entered occurrence or a manual split is split with its
                # own lines (decision 308), a line held in clearing shown by
                # its account (``splits.describe_lines``).
                lines = [
                    MatchLineOut(target=line["target"], amount=line["amount"])
                    for line in split_lines or []
                ]
            elif schedule is not None and schedule.lines:
                lines = [
                    MatchLineOut(
                        target=(
                            str(line.account.path)
                            if line.account.is_virtual
                            else f"[{line.account.path}]"
                        ),
                        amount=line.amount,
                    )
                    for line in schedule.lines
                    if line.account is not None
                ]
            elif len(real) < 2:
                virtual = [p for p in expected.postings if p.account and p.account.is_virtual]
                if len(virtual) == 1:
                    expected_category = str(virtual[0].account.path)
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
            schedule_name=schedule.name if schedule is not None else None,
            expected_category=expected_category,
            expected_lines=lines,
            expected_row_amount=row_amount,
            recorded_category=str(category.path) if category is not None else None,
            recorded_lines=_recorded_lines(placement) if placement is not None else [],
            asks_first=placement is not None and placement.ask,
            difference_placement=difference,
        )


def decided_match(match: Match, outcome: dict[str, Any] | None) -> MatchOut:
    """A match just made, with whether the bank's text agreed."""
    out = MatchOut.from_model(match)
    out.bank_text = MatchBankTextOut(**outcome) if outcome is not None else None
    return out


def _recorded_lines(placement: Placement) -> list[RecordedLineOut]:
    out = [RecordedLineOut(target=target, amount=amount) for target, amount, _ in placement.lines]
    if placement.took is not None:
        line = out[placement.took]
        line.difference = placement.difference
        if not placement.added:
            line.scheduled_amount = line.amount - placement.difference
    return out


def _difference_placement(
    *,
    category: Account | None,
    placement: Placement | None,
    variance: Decimal | None,
    amount: Decimal | None,
    schedule: Schedule | None,
) -> DifferencePlacementOut | None:
    """``variance``: the bank amount less the scheduled one; ``amount``: the
    bank amount, both on the bank transaction's account."""
    if amount is None:
        return None
    if placement is None:
        if category is None or not variance:
            return None
        return DifferencePlacementOut(
            amount=variance,
            more=(variance > 0) == (amount > 0),
            against="scheduled",
            goes="category",
            target=str(category.path),
            can_change=False,
            can_keep=False,
        )
    difference = placement.difference
    if difference == 0:
        return None
    goes: Literal["line", "added", "ask", "left"] = "added" if placement.added else "line"
    if placement.taker is None:
        goes = "left"
    elif placement.ask:
        goes = "ask"
    can_change = matching.can_choose_difference(placement)
    return DifferencePlacementOut(
        amount=difference,
        more=(difference > 0) == (amount > 0),
        against="scheduled" if difference == variance else "lines",
        goes=goes,
        target=placement.taker,
        scheduled_amount=placement.before,
        new_amount=(placement.before or Decimal(0)) + difference if placement.taker else None,
        can_change=can_change,
        can_keep=can_change and schedule_lines.can_keep(schedule),
    )


def _amount_on(expected: Transaction, posted: Transaction) -> Decimal | None:
    """The expected amount on the bank transaction's account: a split's or a
    transfer's leg there, not its other account's."""
    accounts = {p.account_id for p in posted.postings if not p.account.is_virtual}
    legs = [p for p in expected.postings if p.account_id in accounts]
    return Decimal(legs[0].amount) if len(legs) == 1 else None


class UnmatchedOut(BaseModel):
    transaction_id: uuid.UUID
    account_id: uuid.UUID | None = None
    account_path: str | None = None
    account_name: str | None = None
    schedule_id: uuid.UUID | None = None
    schedule_status: str | None = None
    pending: bool = False
    amount_estimated: bool | None = None
    amount_source: str | None = None
    date_estimated: bool | None = None
    date: date_type
    amount: PlainDecimal | None
    payee: str | None
    description: str | None
    aging_days: int
    late: bool = Field(
        default=False,
        description=(
            "a late bill: past its date (aging_days > 0), except that a manual transaction (an "
            "entry a person or an agent entered, with no schedule) dated on or "
            "before the day it was entered waits the household's entry match window "
            f"(entry_match_days, {core_matching.ENTRY_MATCH_DEFAULT_DAYS} by default) plus "
            f"{hand_entries.HAND_ENTRY_LAG_DAYS} days for its bank transaction first; always false "
            "for posted"
        ),
    )
    hand_entry: bool = Field(
        default=False,
        description=(
            "an expected row a person or an agent entered, with no schedule: dated today or "
            "earlier it is listed in the register's Not cleared view (status=unmatched), every "
            "other expected row in Upcoming (status=upcoming)"
        ),
    )
    attention: Literal["late_bill", "unmatched_entry"] | None = Field(
        default=None,
        description=(
            "the Needs attention type that lists the row today (#1188): `unmatched_entry` "
            "for a late entry a person or an agent recorded after the fact (dated on or "
            "before the day it was entered), for a transfer recorded as pending from the day "
            "after its date (#1609), or for an occurrence its schedule entered that "
            "still waits for its bank transaction past the same wait (#1453), `late_bill` for "
            "every other late row; null "
            "when it is not late, a proposal holds it (its review card lists it) or it "
            "waits for `remind_on`; always null for posted"
        ),
    )
    flow: Literal["payment", "income", "transfer"] | None = Field(
        default=None, description="what the money does, seen from `account_id` (expected only)"
    )
    connected: bool | None = Field(
        default=None,
        description=(
            "one of the row's accounts has a bank feed, so a bank transaction can come for it "
            "(GET /expected/{transaction_id}/candidates); false: POST "
            "/expected/{transaction_id}/settle records what was paid (expected only). On a loan "
            "or property with a feed that transaction need not come, and settle enters a planned "
            "payment as pending"
        ),
    )
    one_time: bool | None = Field(
        default=None,
        description="no series behind it: no schedule, or a one-time one (expected only)",
    )
    remind_on: date_type | None = Field(
        default=None,
        description=(
            "the ledger day Needs attention lists the row again, while that day is ahead "
            "(POST /expected/{transaction_id}/remind)"
        ),
    )
    has_proposed_match: bool
    proposed_posted_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "the bank transaction an open match proposal pairs this expected with; "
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
    amount: PlainDecimal
    date_gap_days: int
    outgoing_description: str | None
    incoming_description: str | None
    outgoing_account_name: str | None = Field(
        default=None,
        description="the account the outgoing side stands for (a transfer waiting for a row: "
        "its account other than the row's)",
    )
    incoming_account_name: str | None = None
    outgoing_date: date_type | None = None
    incoming_date: date_type | None = None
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


DIFFERENCE_CATEGORY_DOC = (
    "where this match's difference goes, a category id or path, whatever the schedule's rule: on "
    "the split line that already has the category, else on one added line. Only where the "
    "proposal's difference_placement says can_change; refused otherwise"
)
KEEP_FOR_SCHEDULE_DOC = (
    "with difference_category: also make it where the schedule's difference goes from now on "
    "(can_keep). Occurrences already entered keep the rule they were entered with"
)


class ConfirmMatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    difference_category: str | None = Field(default=None, description=DIFFERENCE_CATEGORY_DOC)
    keep_for_schedule: bool | None = Field(default=None, description=KEEP_FOR_SCHEDULE_DOC)

    def difference(self) -> matching.DifferenceChoice | None:
        return matching.difference_choice(self.difference_category, bool(self.keep_for_schedule))


class ManualMatchRequest(ConfirmMatchRequest):
    # As before it took the difference: a field it does not know is ignored.
    model_config = ConfigDict(extra="ignore")

    expected_id: uuid.UUID
    posted_id: uuid.UUID


CREATE_RULE_DOC = (
    "true: also create the transfer_link rule that links pairs like this one automatically "
    "from now on (decision 241): active, starting on the pair's date; POST "
    "/matching/link-preview shows it first. No second rule when one already covers the pair "
    "(`covered_by`)"
)
LINK_EARLIER_DOC = (
    "with create_rule: start the rule with no date and link every pair it covers now, later "
    "ones included (N = link-preview's `earlier`, sent as confirm_links)"
)
CONFIRM_LINKS_DOC = (
    "with link_earlier: N, the count link-preview answered as `earlier`; refused (and nothing "
    "written) when the count is no longer N"
)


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
    create_rule: bool | None = Field(default=None, description=CREATE_RULE_DOC)
    link_earlier: bool | None = Field(default=None, description=LINK_EARLIER_DOC)
    confirm_links: int | None = Field(default=None, description=CONFIRM_LINKS_DOC)


class LinkPreviewRequest(BaseModel):
    transaction_ids: list[uuid.UUID] = Field(
        min_length=2,
        max_length=51,
        description=(
            "the rows a link would join: two one-sided rows, a bank transaction and a transfer "
            "waiting for its other side, or a split and the bank transaction(s) that match "
            "its entry"
        ),
    )
    counts: bool = Field(
        default=False,
        description=(
            "count `earlier`/`later` for a rule of the whole pair too (a pair with no payee): "
            "its counts are taken only when asked"
        ),
    )


class LinkRuleFieldsOut(BaseModel):
    pair_account_a: uuid.UUID
    pair_account_b: uuid.UUID
    payee_scope_id: uuid.UUID | None
    match_field: str | None
    match_mode: str | None
    match_text: str | None
    amount_exact: PlainDecimal | None
    window_days: int | None
    effective_from: date_type | None


class LinkRuleDraftOut(BaseModel):
    sentence: str
    fields: LinkRuleFieldsOut = Field(
        description="the rule as POST /rules fields; type transfer_link, created active"
    )


class CoveringRuleOut(BaseModel):
    id: uuid.UUID
    state: str
    sentence: str | None


class LinkRuleOutcomeOut(BaseModel):
    """What a link answers about its transfer_link rule (decision 241)."""

    repeats: bool = Field(
        default=False,
        description="no rule was made and the pattern repeats: ask whether to link it "
        "automatically (create_rule)",
    )
    rule_id: uuid.UUID | None = Field(default=None, description="the rule create_rule made")
    rule: str | None = Field(
        default=None, description="that rule, or the one it would make, as a sentence"
    )
    linked_by_rule: int | None = Field(
        default=None, description="earlier pairs the new rule linked at once (link_earlier)"
    )
    covered_by: CoveringRuleOut | None = Field(
        default=None, description="a rule that already covers the pair: no second one was made"
    )


class LinkReasonOut(BaseModel):
    linked_before: int = Field(
        description="other links of the pair with this payee in the last 400 days"
    )
    would_link: int = Field(description="pairs the rule would link now (`earlier`)")


class LinkPreviewOut(BaseModel):
    rule: LinkRuleDraftOut | None = Field(
        description="the transfer_link rule the link would make; null when no rule can link "
        "these rows again (a split loan payment's unequal legs)"
    )
    covered_by: CoveringRuleOut | None = Field(
        description="a rule (any state but deleted) that already covers the pair's accounts "
        "and payee, whatever its window: no second rule is made"
    )
    repeats: bool = Field(
        description="the pattern repeats: the checkbox's default (on). True when the rule "
        "would link another pair now or the payee was on another link of the pair in the "
        "last 400 days, no rule or active transfer schedule covers the pair, and the rows "
        "carry a payee"
    )
    reason: LinkReasonOut
    start: date_type | None = Field(description="the rule's start: the linked pair's date")
    earlier: int | None = Field(
        description="N for 'Also link the N earlier ones': the pairs the rule would link now "
        "with its start unset, later ones included; the count link_earlier confirms. Null "
        "for a rule of the whole pair unless `counts`"
    )
    later: int | None = Field(
        description="of those, the ones dated on or after the start: the ordinary pass links "
        "them once the rule exists (offers them as cards under Recommend); `earlier` less "
        "`later` are the ones before the start"
    )
    automatic: bool = Field(
        description="the household's matching option links on its own (when certain); false "
        "under Recommend, where a rule's later pairs are offered as cards"
    )


class AttentionDifferenceOut(BaseModel):
    direction: Literal["same", "more", "less"]
    amount: PlainDecimal
    percent: int | None
    days: int


def attention_difference(
    *,
    expected_amount: Decimal,
    posted_amount: Decimal,
    expected_date: date_type,
    posted_date: date_type,
) -> AttentionDifferenceOut:
    difference = abs(posted_amount) - abs(expected_amount)
    return AttentionDifferenceOut(
        direction="less" if difference < 0 else "more" if difference > 0 else "same",
        amount=abs(difference),
        percent=(
            int((abs(difference / expected_amount) * 100).to_integral_value(rounding=ROUND_HALF_UP))
            if expected_amount
            else None
        ),
        days=(posted_date - expected_date).days,
    )


class RuleConfirmedOut(BaseModel):
    """A scheduled transaction matched on its own at another amount than the
    scheduled one (#705, decisions 142 and 456), from the schedule account's
    side."""

    match_id: uuid.UUID
    schedule_id: uuid.UUID
    label: str = Field(description="the payee, else a transfer's other account")
    account_id: uuid.UUID
    account_name: str
    expected_date: date_type
    expected_amount: PlainDecimal
    posted_date: date_type
    posted_amount: PlainDecimal
    posted_description: str | None = Field(description="the bank's text for its row")
    variance: PlainDecimal = Field(description="posted - expected")
    rule: Literal["exact", "within", "any"]
    decided_at: datetime
    attention_difference: AttentionDifferenceOut | None = None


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
    """Match open expected transactions against bank transactions, then book due entries."""
    from purser import due_entries

    deferred: set[uuid.UUID] = set()
    stats = matching.run_matching(session, actor_token_id=token.id, deferred_entry_ids=deferred)
    session.commit()
    due_entries.run_job(deferred=deferred)
    return stats


@router.get(
    "/proposed",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=("[].expected_description",),
                amount=(
                    "[].expected_amount",
                    "[].variance",
                    "[].expected_lines[].amount",
                    "[].expected_row_amount",
                    "[].recorded_lines[].amount",
                    "[].recorded_lines[].difference",
                    "[].recorded_lines[].scheduled_amount",
                    "[].difference_placement.amount",
                    "[].difference_placement.scheduled_amount",
                    "[].difference_placement.new_amount",
                ),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
def list_proposed(token: ReadToken, session: DbSession) -> list[MatchOut]:
    rows = list(
        session.execute(
            select(Match).where(Match.state == "proposed").order_by(Match.created_at)
        ).scalars()
    )
    occupied = matching.receipts_claimed_elsewhere(session, {row.posted_id for row in rows})
    rows = [row for row in rows if row.posted_id not in occupied]
    if any(row.restore_expected_status == "pending" for row in rows):
        stale = {
            match.id
            for match, _, eligible in matching.pending_transfer_proposals(session)
            if not eligible
        }
        rows = [row for row in rows if row.id not in stale]
    return _proposed_out(session, rows)


def _proposed_out(
    session: DbSession, rows: list[Match], *, difference: Account | None = None
) -> list[MatchOut]:
    """Open proposals with what confirming each makes of its bank row, the
    difference in ``difference`` when one is named."""
    by_id = (
        {
            t.id: t
            for t in session.scalars(
                select(Transaction)
                .options(
                    selectinload(Transaction.postings).selectinload(Posting.account),
                    selectinload(Transaction.payee),
                )
                .where(Transaction.id.in_({i for m in rows for i in (m.expected_id, m.posted_id)}))
            )
        }
        if rows
        else {}
    )
    schedule_ids = {
        by_id[m.expected_id].schedule_id for m in rows if by_id[m.expected_id].schedule_id
    }
    # Held here, so the preview's reads of each schedule stay in the session.
    schedules = (
        {
            s.id: s
            for s in session.scalars(
                select(Schedule)
                .options(
                    selectinload(Schedule.lines).selectinload(ScheduleLine.account),
                    selectinload(Schedule.lines).selectinload(ScheduleLine.tags),
                )
                .where(Schedule.id.in_(schedule_ids))
            )
        }
        if schedule_ids
        else {}
    )
    pairs = [(by_id[m.expected_id], by_id[m.posted_id]) for m in rows]
    described = splits.describe_lines_many(
        session, [expected for expected, _ in pairs if expected.split_account_id is not None]
    )
    previews = replacement.preview(session, pairs, described=described, difference=difference)
    out = []
    for m, (expected, posted), (category, placement) in zip(rows, pairs, previews, strict=True):
        schedule = schedules.get(expected.schedule_id) if expected.schedule_id else None
        row_amount, amount = _amount_on(expected, posted), _amount_on(posted, expected)
        variance = Decimal(m.variance) if m.variance is not None else None
        if row_amount is not None and amount is not None:
            variance = amount - row_amount
        out.append(
            MatchOut.from_model(
                m,
                expected=expected,
                schedule=schedule,
                split_lines=described.get(expected.id),
                row_amount=row_amount,
                category=category,
                placement=placement,
                difference=_difference_placement(
                    category=category,
                    placement=placement,
                    variance=variance,
                    amount=amount,
                    schedule=schedule,
                ),
            )
        )
    return out


@router.get(
    "/{match_id}/preview",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=("expected_description",),
                amount=(
                    "expected_amount",
                    "variance",
                    "expected_lines[].amount",
                    "expected_row_amount",
                    "recorded_lines[].amount",
                    "recorded_lines[].difference",
                    "recorded_lines[].scheduled_amount",
                    "difference_placement.amount",
                    "difference_placement.scheduled_amount",
                    "difference_placement.new_amount",
                ),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
def preview_match(
    match_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    difference_category: Annotated[
        str | None, Query(description=DIFFERENCE_CATEGORY_DOC + ". Omit for the proposal as it is")
    ] = None,
) -> MatchOut:
    """What confirming an open proposal makes of its bank transaction, with the difference in
    another category when one is named. A pure read: confirm with the same difference_category
    to record it."""
    try:
        match = matching.get_match(session, match_id)
        if match.state != "proposed":
            raise LedgerError(f"match is {match.state}, not proposed")
        category = (
            matching.previewed_difference(session, match, difference_category)
            if difference_category is not None
            else None
        )
        (out,) = _proposed_out(session, [match], difference=category)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return out


@router.get(
    "/unmatched",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=("[].description",),
                amount=("[].amount", "[].amount_source"),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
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
@live(LEDGER, SCHEDULES)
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
    account: Annotated[
        str | None,
        Query(
            description=(
                "only pairs with a row on this account, id or path (one register's); "
                "omit for every account"
            )
        ),
    ] = None,
    transaction: Annotated[
        uuid.UUID | None,
        Query(
            description=(
                "only pairs this transaction is a side of, over its whole history (a "
                "register row's Find transfer); omit for every row"
            )
        ),
    ] = None,
) -> list[TransferCandidateOut]:
    """Opposite-amount pairs across accounts that nothing linked on its own —
    candidates only, never linked without confirm. A pure read: it emits
    nothing and writes nothing (the matching pass after each import, and the
    daily job, emits `transfer.candidate` and keeps the inbox cards). Pairs
    a person unlinked or rejected as not a transfer are left out; each pair
    names its open inbox card, `suggestion_id`, when it has one. `account`
    keeps the pairs one register shows: those with a row on that account (a
    transfer's row is on both of its accounts), the same pairs as in the
    whole list."""
    from purser import ledger as ledger_service

    try:
        account_id = (
            ledger_service.resolve_account(session, account).id if account is not None else None
        )
        transaction_id = (
            transaction_identity.resolve(session, transaction) if transaction is not None else None
        )
        rows = matching.list_transfer_candidates(
            session,
            lookback_days=lookback_days,
            account_id=account_id,
            transaction_id=transaction_id,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    return [TransferCandidateOut(**r) for r in rows]


class TransferPartnerOut(BaseModel):
    id: uuid.UUID
    date: date_type
    amount: PlainDecimal
    payee: str | None
    description: str | None
    days_apart: int


class TransferPartnersOut(BaseModel):
    window_days: int = Field(
        description="the household's transfer window (Settings): a row within it is the one "
        "'Transfer to' links on its own"
    )
    rows: list[TransferPartnerOut]


@router.get(
    "/transfer-partners",
    dependencies=[
        disclose(Emits(payee=True, description=("rows[].description",), amount=("rows[].amount",)))
    ],
)
@live(LEDGER, SCHEDULES)
def transfer_partners(
    token: ReadToken,
    session: DbSession,
    transaction_id: Annotated[
        uuid.UUID, Query(description="the row to link: a bank transaction or a manual transaction")
    ],
    account: Annotated[str, Query(description="the other account, id or path")],
) -> TransferPartnersOut:
    """The rows a person may link `transaction_id` with by hand as a transfer
    to `account`, whatever their dates: that account's live one-sided rows
    of exactly the opposite amount (bank transactions and manual transactions,
    decision 242), nearest date first, at most 5. A pure read; POST
    /matching/confirm-transfer links the one picked. The register asks this
    when "Transfer to" finds no row within the window."""
    from purser import appsettings, transfers
    from purser import ledger as ledger_service

    try:
        row = session.get(Transaction, transaction_identity.resolve(session, transaction_id))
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
    pair: both must be live one-sided bank transactions of exactly opposite amounts
    on two accounts, at most 14 days apart (the widest reach of any
    recommendation: the 7-day band, a transfer_link rule's own window)."""
    from purser import suggestions as suggestions_service

    try:
        inputs = transaction_identity.resolve_many(session, [body.outgoing_id, body.incoming_id])
        row, changed = suggestions_service.reject_transfer_pair(
            session,
            outgoing_id=inputs.get(body.outgoing_id, body.outgoing_id),
            incoming_id=inputs.get(body.incoming_id, body.incoming_id),
            token=token,
            note=body.note,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return RejectTransferCandidateOut(
        suggestion_id=row.id, status=row.status, already_rejected=not changed
    )


class CompetingProposalOut(BaseModel):
    suggestion_id: uuid.UUID
    match_id: uuid.UUID
    source_match_id: uuid.UUID
    draft: suggestion_service.MatchDraft


class UndoProposalsRequest(BaseModel):
    match_ids: tuple[uuid.UUID, uuid.UUID]


class ConfirmProposalsRequest(UndoProposalsRequest):
    suggestion_ids: tuple[uuid.UUID, uuid.UUID]
    swapped: bool


@router.get(
    "/competing-proposal/{suggestion_id}",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=(
                    "draft.label",
                    "draft.posted_description",
                    "draft.note",
                    "draft.account_name",
                ),
                amount=(
                    "draft.expected_amount",
                    "draft.posted_amount",
                    "draft.variance",
                    "draft.amount_source",
                ),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
def competing_proposal(
    suggestion_id: uuid.UUID, token: ReadToken, session: DbSession
) -> CompetingProposalOut | None:
    """The other match card when exactly two proposals compete with each other."""
    try:
        pair = matching.competing_proposal(session, suggestion_id)
    except LedgerError as exc:
        raise _handle(exc) from exc
    if pair is None:
        return None
    source, other = pair
    parts = suggestion_service._match_card(session, other.match, other.expected, other.posted)
    if parts is None:
        return None
    return CompetingProposalOut(
        suggestion_id=other.suggestion.id,
        match_id=other.match.id,
        source_match_id=source.match.id,
        draft=parts[0],
    )


@router.post("/confirm-proposals")
def confirm_proposals(
    body: ConfirmProposalsRequest, token: WriteToken, session: DbSession
) -> list[MatchOut]:
    """Confirm both competing proposals together, optionally swapping their bank transactions."""
    outcomes: dict[uuid.UUID, dict[str, Any] | None] = {}
    try:
        if security.can_read(token.scopes):
            first, second = (matching.get_match(session, m) for m in body.match_ids)
            posted = [first.posted_id, second.posted_id]
            for match, posted_id in zip(
                (first, second), posted[::-1] if body.swapped else posted, strict=True
            ):
                outcomes[match.expected_id] = match_criteria.text_outcome(
                    session, expected_id=match.expected_id, posted_id=posted_id
                )
        matches = matching.confirm_proposals(
            session,
            suggestion_ids=body.suggestion_ids,
            match_ids=body.match_ids,
            swapped=body.swapped,
            token=token,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return [decided_match(match, outcomes.get(match.expected_id)) for match in matches]


@router.post("/undo-proposals", status_code=status.HTTP_204_NO_CONTENT)
def undo_proposals(body: UndoProposalsRequest, token: WriteToken, session: DbSession) -> None:
    """Return both matches confirmed together to review in one transaction."""
    try:
        matching.undo_proposals(session, match_ids=body.match_ids, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()


@router.post("/{match_id}/confirm")
def confirm_match(
    match_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    body: ConfirmMatchRequest | None = None,
) -> MatchOut:
    try:
        outcome = (
            match_criteria.proposal_text_outcome(session, match_id)
            if security.can_read(token.scopes)
            else None
        )
        match = matching.confirm_match(
            session,
            match_id=match_id,
            token=token,
            difference=body.difference() if body is not None else None,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return decided_match(match, outcome)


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
    """Mark an expected row paid by a bank transaction (write scope). When the matcher
    already proposed exactly this pair (the unmatched report's
    `proposed_posted_id`), the proposal is confirmed in place; a bank transaction
    proposed for a different expected is refused, naming it (decision 76)."""
    try:
        expected_id = transaction_identity.resolve(session, body.expected_id)
        posted_id = transaction_identity.resolve(session, body.posted_id)
        outcome = (
            match_criteria.text_outcome(session, expected_id=expected_id, posted_id=posted_id)
            if security.can_read(token.scopes)
            else None
        )
        match = matching.manual_match(
            session,
            expected_id=expected_id,
            posted_id=posted_id,
            token=token,
            difference=body.difference(),
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return decided_match(match, outcome)


@router.get(
    "/auto-confirmed",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("[].posted_description", "[].label"),
                amount=(
                    "[].expected_amount",
                    "[].posted_amount",
                    "[].variance",
                    "[].attention_difference",
                ),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
def list_auto_confirmed(
    token: ReadToken,
    session: DbSession,
    days: Annotated[
        int, Query(ge=1, le=90, description="how far back, by when the rule confirmed")
    ] = matching.RULE_CONFIRMED_DAYS,
    account: Annotated[str | None, Query(description="account id or path")] = None,
) -> list[RuleConfirmedOut]:
    """The scheduled transactions matched on their own lately at another
    amount than the scheduled one (decisions 142 and 456), newest first: each
    scheduled amount against what the bank posted, so a difference nobody
    reviewed is still in view. A match at the scheduled amount is not listed. POST
    /matching/{match_id}/review sends one back to review."""
    from purser import ledger as ledger_service

    try:
        account_id = (
            ledger_service.resolve_account(session, account).id if account is not None else None
        )
        rows = matching.list_rule_confirmed(session, days=days, account_id=account_id)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return [
        RuleConfirmedOut(
            **r,
            attention_difference=attention_difference(
                expected_amount=r["expected_amount"],
                posted_amount=r["posted_amount"],
                expected_date=r["expected_date"],
                posted_date=r["posted_date"],
            ),
        )
        for r in rows
    ]


@router.post("/{match_id}/review")
def return_to_review(
    match_id: uuid.UUID, token: WriteToken, session: DbSession
) -> ReturnedToReviewOut:
    """Send a confirmed match back to review (write scope, #705): the
    match is released as by unmatch, and the same pair is proposed
    again with its card open in the suggestions inbox. The matcher leaves a
    returned pair to the person, and an earlier rejection of it is
    forgotten. 422 when the bank transaction has moved on (unmatch instead)."""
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
    """Undo a confirmed match (write scope): the entry is open again and the
    pair is remembered as rejected, so the matcher does not make or suggest it
    again. Another bank transaction can still match. To be asked about the
    same pair, use /matching/{match_id}/review."""
    try:
        clone = matching.unmatch(session, match_id=match_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return {"recreated_expected_id": str(clone.id)}


@router.post("/confirm-transfer")
def confirm_transfer(
    body: ConfirmTransferRequest, token: WriteToken, session: DbSession
) -> dict[str, Any]:
    """Link a one-sided pair into ONE transfer (write scope). With
    `remainder_category` it is a split loan payment: exact cash and principal
    legs plus one interest/fee posting; the response then also carries
    `remainder` and `remainder_category`. A pair with an open kind=transfer_pair
    card accepts that card. With `create_rule` it also creates the
    transfer_link rule that links pairs like it automatically from now on
    (`rule_id`, `rule`, `linked_by_rule`; decision 241); without it the
    response says whether the pattern `repeats`, with the drafted `rule`."""
    try:
        merged, outcome = matching.confirm_transfer_linked(
            session,
            outgoing_id=transaction_identity.resolve(session, body.outgoing_id),
            incoming_id=transaction_identity.resolve(session, body.incoming_id),
            token=token,
            remainder_category_ref=body.remainder_category,
            create_rule=bool(body.create_rule),
            link_earlier=bool(body.link_earlier),
            confirm_links=body.confirm_links,
        )
        result = matching.transfer_confirmation(session, merged, outcome)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return result


@router.post("/link-preview", dependencies=[disclose(Emits(payee=True, rule_text=True))])
def link_preview(body: LinkPreviewRequest, _: ReadToken, session: DbSession) -> LinkPreviewOut:
    """What "Link these automatically from now on" would create for a link of
    these rows, before the link (read scope; decision 241): the drafted
    transfer_link rule (a sentence and its fields), a rule that already
    covers the pair, whether the pattern `repeats` (the checkbox's default)
    and why, and `earlier`, N for "Also link the N earlier ones"."""
    from purser import link_rules

    resolved = transaction_identity.resolve_many(session, body.transaction_ids)
    return LinkPreviewOut.model_validate(
        link_rules.preview(
            session,
            [resolved.get(row, row) for row in body.transaction_ids],
            counts=body.counts,
        )
    )
