"""Suggestions inbox API (issue #233, DESIGN decisions 57 and 67).

Read with `read`, decide with `write`. There is no create route: suggestions
are made by detection, by the liability-added hook, by `create_schedule`
with `propose=true`, by a manual transfer confirm (a `transfer_link`
suggestion), by the matcher (a `match` card mirroring each open match
proposal, decision 86) and by the matching pass after an import (a
`transfer_pair` card for each recent transfer candidate, decision 102) —
never by hand.
"""

import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from purser import rules as rules_service
from purser import suggestions as service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.api.matching import MatchOut
from purser.api.rules import RuleOut, _Accounts
from purser.api.schedules import ScheduleOut
from purser.db import get_session
from purser.ledger import LedgerError, NotFoundError
from purser.models import Match, Rule, Schedule, Transaction

DbSession = Annotated[Session, Depends(get_session)]

router = APIRouter(prefix="/suggestions", tags=["suggestions"])

SuggestionKind = Literal[
    "schedule",
    "transfer_link",
    "match",
    "transfer_pair",
    "split",
    "trade_rule",
    "price_change",
    "sign_change",
    "split_backing",
]
SuggestionStatus = Literal["open", "accepted", "rejected", "withdrawn"]


class SuggestionOut(BaseModel):
    id: uuid.UUID
    kind: SuggestionKind = Field(
        description=(
            "schedule: a recurring bill or transfer to expect (draft = a schedule). "
            "transfer_link: proposed by a manual transfer confirm (draft = a transfer_link "
            "rule for that account pair, scoped to the payee and its aliases). "
            "match: an open match proposal pairing an expected row with a bank row "
            "(draft = the pair; accept confirms it, reject rejects it for good). "
            "transfer_pair: a transfer candidate, two bank rows of exactly opposite amounts on "
            "two accounts that nothing links automatically (draft = the pair; accept confirms "
            "the transfer, reject remembers it is not one). "
            "split: split like last time? A new bank row from a payee whose last split a person "
            "or an agent made (draft = the row and the lines to apply; accept splits it). "
            "trade_rule: proposed by marking a row a securities trade (draft = a categorize "
            "rule that marks rows like it on that brokerage account as a securities trade). "
            "price_change: a fixed-amount schedule's latest charges posted at a new price "
            "(draft = schedule_id, from_amount, to_amount; accept sets the schedule's amount, "
            "reject dismisses that price). "
            "sign_change: a problem, not an offer — the bank re-sent transactions the ledger "
            "holds with the opposite sign, so it may have changed how it signs amounts on that "
            "account (draft = account, count, skipped, imported, pairs; accept acknowledges it, "
            "and only a newly re-sent transaction opens it again). "
            "split_backing: a bank row (or one day's rows from one fetch) that may be the other "
            "side of a split's unbacked [Account] line (draft = the split, the line and the rows; "
            "accept attaches them, reject remembers they are not its backing). Only when the "
            "household turns automatic attach on is a certain row attached at import, recorded "
            "already accepted, source automatic."
        )
    )
    status: str = Field(
        description="open | accepted | rejected | withdrawn (closed by the system: the "
        "match proposal it mirrored was rescinded, carried or purged; the transfer pair "
        "stopped being a candidate or was linked automatically; a detected schedule "
        "pattern is no longer supported by current history)"
    )
    source: str = Field(
        description="detected | agent | account_added | confirm | mark | automatic (an "
        "automatic split attach, recorded already accepted)"
    )
    confidence: str | None
    headline: str = Field(
        description=(
            "One line to show or relay, with accounts by name (#552); the draft keeps their "
            "paths, which accept applies and other calls take."
        )
    )
    draft: dict[str, Any] = Field(
        description=(
            "The typed draft accept applies unchanged. schedule: name, account, "
            "counterparty_account, rrule, dtstart, amount_type, amount, estimate_basis, payee, "
            "category, autopost_policy. transfer_link: from_account, to_account, payee, "
            "payee_id, amount_exact, window_days, effective_from. match: expected_id, "
            "posted_id, account, label, expected_date, expected_amount, posted_date, "
            "posted_amount, variance (posted - expected). transfer_pair: outgoing_id, "
            "incoming_id, from_account, to_account, amount (moved, positive), outgoing_date, "
            "incoming_date, date_gap_days, outgoing_description, incoming_description. split: "
            "transaction_id, template_id, account, date, amount, template_amount, payee, lines "
            "({target, amount, memo, backing_ids}). trade_rule: account, account_id, "
            "match_field, match_mode, match_text, direction. sign_change: account, account_id, "
            "feed_invert (the account's setting when last seen), count, skipped, imported, "
            "first_date, last_date, pairs ({date, was, now, original_id, outcome, voided when the "
            "line was one a person voided}: what the bank "
            "sent before and now, raw, before feed_invert; at most 20). split_backing: "
            "split_transaction_id, split_account, split_date, payee, line_target, line_amount "
            "(flat-form sign; the leg on account is its negation), account, rows ({id, date, "
            "amount, status}), automatic."
        )
    )
    evidence_summary: dict[str, Any]
    evidence: dict[str, Any] | None = None
    snooze_until: date_type | None
    seen_count: int
    created_at: str
    decided_at: str | None
    reject_scope: str | None
    result_entity_type: str | None
    result_entity_id: uuid.UUID | None


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["accept", "reject", "snooze", "edit_then_accept"]
    edits: dict[str, Any] | None = Field(
        default=None,
        description=(
            "draft fields to change before applying (edit_then_accept). A schedule takes any "
            "draft field; a transfer_link takes amount_exact (a decimal string), window_days "
            "(0 to 14) and effective_from (YYYY-MM-DD) — its pair and payee are what it "
            "proposes. A split takes lines (the draft's line shape); a trade_rule takes "
            "match_field, match_mode, match_text and direction (debit, credit or null) — its "
            "account is what it proposes."
        ),
    )
    note: str | None = None
    reject_scope: Literal["exact", "counterparty"] = Field(
        default="exact",
        description=(
            "exact = just this suggestion. counterparty = never suggest this (account, "
            "counterparty/payee) again — for a transfer_link, this account pair with any payee; "
            "for a trade_rule, any trade rule for this account. "
            "A match and a transfer_pair reject exactly."
        ),
    )
    snooze_until: date_type | None = Field(default=None, description="default today + 30d")


class TransferPairDecisionOut(BaseModel):
    merged_transaction_id: uuid.UUID = Field(
        description="the ONE transfer transaction the two bank rows became"
    )
    suggestion_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "the payee-scoped transfer_link suggestion the confirm proposed (or refreshed) in "
            "the inbox, as POST /matching/confirm-transfer does (decision 67); null when it "
            "proposed none (no payee on either row, or a rule or rejection already covers it)"
        ),
    )


class AutoConfirmOfferOut(BaseModel):
    """After a person confirms a match of a schedule that still asks (#705):
    offer to confirm its occurrences automatically from now on (PATCH
    /schedules/{schedule_id} with auto_confirm)."""

    schedule_id: uuid.UUID
    confirmed: int = Field(description="the schedule's confirmed matches, this one included")
    suggested_percent: Decimal | None = Field(
        description="the smallest of 1, 2, 5, 10 and 25 percent its last six differences all "
        "fit inside; null when one was larger (offer any amount)"
    )


class PriceChangeOfferOut(BaseModel):
    """After a person confirms a match whose bank row differs from a fixed
    schedule's amount (#715): offer to make it the schedule's amount (PATCH
    /schedules/{schedule_id} with amount)."""

    schedule_id: uuid.UUID
    from_amount: Decimal = Field(description="the schedule's amount now")
    to_amount: Decimal = Field(description="what the bank posted, from the schedule's account")


class SplitBackingDecisionOut(BaseModel):
    transaction_id: uuid.UUID
    backing_ids: list[uuid.UUID]


class AttachedAutomaticallyOut(BaseModel):
    """One row the split attach step attached at import (decision 180)."""

    suggestion_id: uuid.UUID = Field(description="POST /suggestions/{id}/undo detaches it")
    split_transaction_id: uuid.UUID
    label: str = Field(description="the split's payee, else its account")
    account_id: uuid.UUID | None = Field(description="the line's account")
    account_name: str
    line_target: str
    split_date: date_type
    posted_date: date_type = Field(description="the bank row's date (the first, for several)")
    posted_amount: Decimal = Field(description="its leg on the line's account (their sum)")
    rows: int
    decided_at: datetime


class DecisionOut(BaseModel):
    suggestion: SuggestionOut
    schedule: ScheduleOut | None = Field(
        default=None, description="the schedule an accept produced (active, materialized)"
    )
    rule: RuleOut | None = Field(
        default=None,
        description=(
            "the rule an accept produced — a DRAFT. A transfer_link rule links nothing until "
            "activated with POST /rules/{rule_id}/state {state: active, confirm_links: "
            "projected_links}; a trade_rule's categorize rule marks nothing until activated "
            "(POST /rules/{rule_id}/state {state: active}), and history only through "
            "apply-history."
        ),
    )
    projected_links: int | None = Field(
        default=None,
        description=(
            "transfer_link accepts: how many historical pairs activating that rule would link "
            "now — the count its activation asks you to confirm."
        ),
    )
    projected_matches: int | None = Field(
        default=None,
        description=(
            "trade_rule accepts: how many live rows the rule selects now — what its "
            "apply-history dry run would offer to mark as securities trades."
        ),
    )
    match: MatchOut | None = Field(
        default=None,
        description="match decisions: the match the decision produced (confirmed or rejected)",
    )
    transfer: TransferPairDecisionOut | None = Field(
        default=None,
        description=(
            "transfer_pair accepts: the transfer the pair merged into and the transfer_link "
            "suggestion the confirm proposed"
        ),
    )
    split_transaction_id: uuid.UUID | None = Field(
        default=None, description="split accepts: the split row (a posted row's replacement)"
    )
    split_backing: SplitBackingDecisionOut | None = Field(
        default=None,
        description="split_backing accepts: the split the rows were attached to (it keeps its "
        "id: attaching writes no correction pair) and the rows",
    )
    price_change_offer: PriceChangeOfferOut | None = Field(
        default=None,
        description="match accepts on a fixed schedule whose bank row differs by enough to "
        "count (decision 146), unless it ignores price changes",
    )
    auto_confirm_offer: AutoConfirmOfferOut | None = Field(
        default=None,
        description="match accepts: the schedule may now confirm its occurrences on its own "
        "(decision 142); null when it already does, or has fewer than two confirmed matches",
    )


def _handle(exc: LedgerError) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if "requires write scope" in str(exc):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


def suggestion_out(
    session: Session,
    row: Any,
    *,
    with_evidence: bool = False,
    names: service.AccountNames | None = None,
) -> SuggestionOut:
    return SuggestionOut(
        **service.serialize(session, row, with_evidence=with_evidence, names=names)
    )


@router.get(
    "",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                rule_text=True,
                description=(
                    "[].draft.name",
                    "[].draft.label",
                    "[].draft.note",
                    "[].draft.posted_description",
                    "[].draft.memo",
                    "[].draft.description",
                    "[].draft.outgoing_description",
                    "[].draft.incoming_description",
                    "[].evidence_summary.note",
                    "[].draft.lines[].memo",
                    "[].draft.match_text",
                ),
                amount=(
                    "[].draft.amount",
                    "[].draft.expected_amount",
                    "[].draft.posted_amount",
                    "[].draft.variance",
                    "[].draft.from_amount",
                    "[].draft.to_amount",
                    "[].draft.template_amount",
                    "[].draft.lines[].amount",
                    # A sign change's pairs: what the bank sent before and now.
                    "[].draft.pairs[].was",
                    "[].draft.pairs[].now",
                    "[].draft.line_amount",
                    "[].draft.rows[].amount",
                    "[].evidence_summary.amount_range",
                    "[].evidence_summary.latest_amount",
                ),
            )
        )
    ],
)
def list_suggestions(
    token: ReadToken,
    session: DbSession,
    status_: Annotated[
        Literal["open", "accepted", "rejected", "withdrawn", "all"], Query(alias="status")
    ] = "open",
    kind: SuggestionKind | None = None,
    account: Annotated[str | None, Query(description="account id or path (either side)")] = None,
    include_snoozed: bool = False,
    sort: Annotated[
        Literal["confidence", "oldest", "difference"],
        Query(
            description="confidence (scored first), oldest, or difference: match cards with "
            "the largest difference from the scheduled amount first, other kinds by confidence"
        ),
    ] = "confidence",
    limit: Annotated[int, Query(ge=1, le=service.LIST_MAX_ROWS)] = service.LIST_MAX_ROWS,
    offset: Annotated[
        int, Query(ge=0, description="rows of earlier pages to skip, for the next page")
    ] = 0,
) -> list[SuggestionOut]:
    """The inbox: open suggestions by confidence (snoozed ones hidden until
    their date unless include_snoozed). `kind` narrows it to schedules, to
    the transfer-link rules manual confirms proposed, to the matcher's open
    match proposals, or to the recent transfer candidates (transfer_pair).
    At most `limit` rows a page; GET /suggestions/counts says how many of
    each kind there are, and `offset` reaches the next page."""
    try:
        rows = service.list_suggestions(
            session,
            status=status_,
            kind=kind,
            account_ref=account,
            include_snoozed=include_snoozed,
            limit=limit,
            offset=offset,
            sort=sort,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    names = service.AccountNames(session)
    return [suggestion_out(session, r, names=names) for r in rows]


@router.get(
    "/attached-automatically",
    dependencies=[
        disclose(Emits(payee=True, description=("[].label",), amount=("[].posted_amount",)))
    ],
)
def attached_automatically(
    token: ReadToken,
    session: DbSession,
    days: Annotated[
        int, Query(ge=1, le=90, description="how far back, by when the row was attached")
    ] = 7,
    account: Annotated[str | None, Query(description="account id or path (either side)")] = None,
) -> list[AttachedAutomaticallyOut]:
    """What the import attached to a split's unbacked [Account] line on its
    own (an exact, unique match; decision 180) and still backs it, newest
    first: Done for you lists it beside what schedules' rules confirmed.
    POST /suggestions/{suggestion_id}/undo detaches one, exactly and for
    good."""
    from purser import ledger as ledger_service
    from purser import split_backing

    try:
        account_id = (
            ledger_service.resolve_account(session, account).id if account is not None else None
        )
        rows = split_backing.list_attached_automatically(session, days=days, account_id=account_id)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return [AttachedAutomaticallyOut(**r) for r in rows]


class SuggestionCountsOut(BaseModel):
    """Open suggestions the inbox shows, snoozed ones left out: the total
    and each kind's count."""

    total: int
    schedule: int
    transfer_link: int
    match: int
    transfer_pair: int
    split: int
    trade_rule: int = 0
    price_change: int = 0
    sign_change: int = 0
    split_backing: int = 0


@router.get("/counts", dependencies=[disclose(NOTHING)])
def suggestion_counts(
    token: ReadToken, session: DbSession, account: str | None = None
) -> SuggestionCountsOut:
    """How many open suggestions of each kind wait (snoozed ones hidden
    until their date, as in the inbox): the totals beside the pages GET
    /suggestions lists, so a page never hides a kind (#386 review)."""
    try:
        counts = service.open_counts(session, account_ref=account)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return SuggestionCountsOut(total=sum(counts.values()), **counts)


@router.get(
    "/{suggestion_id}",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                rule_text=True,
                description=(
                    "draft.name",
                    "draft.label",
                    "draft.note",
                    "draft.posted_description",
                    "draft.memo",
                    "draft.description",
                    "draft.outgoing_description",
                    "draft.incoming_description",
                    "evidence_summary.note",
                    "draft.lines[].memo",
                    "draft.match_text",
                    # The full evidence only this route returns (#648 M2): a
                    # match card's bank row text, an agent proposal's note.
                    "evidence.occurrences[].description",
                    "evidence.note",
                ),
                amount=(
                    "draft.amount",
                    "draft.expected_amount",
                    "draft.posted_amount",
                    "draft.variance",
                    "draft.from_amount",
                    "draft.to_amount",
                    "draft.template_amount",
                    "draft.lines[].amount",
                    "draft.pairs[].was",
                    "draft.pairs[].now",
                    "draft.line_amount",
                    "draft.rows[].amount",
                    "evidence_summary.amount_range",
                    "evidence_summary.latest_amount",
                    # Every kind's occurrences carry one row's amount; a
                    # detected schedule adds statistics of single amounts
                    # (its cv, a ratio, and price_changed stay).
                    "evidence.occurrences[].amount",
                    "evidence.amount.typical",
                    "evidence.amount.latest",
                    "evidence.amount.low",
                    "evidence.amount.high",
                ),
            )
        )
    ],
)
def get_suggestion(suggestion_id: uuid.UUID, token: ReadToken, session: DbSession) -> SuggestionOut:
    """One suggestion with its full evidence (the occurrences behind it, or
    for a transfer_link the confirmed pairs)."""
    try:
        row = service.get_suggestion(session, suggestion_id)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return suggestion_out(session, row, with_evidence=True)


def _auto_confirm_offer(session: Session, match: Match) -> dict[str, Any] | None:
    from purser import schedules as schedules_service
    from purser.models import Transaction

    expected = session.get(Transaction, match.expected_id)
    if expected is None or expected.schedule_id is None:
        return None
    schedule = session.get(Schedule, expected.schedule_id)
    return schedules_service.auto_confirm_offer(session, schedule) if schedule else None


def _price_change_offer(session: Session, match: Match) -> dict[str, Any] | None:
    from purser import price_changes
    from purser.core import price_changes as core_price
    from purser.matching import _load_tx

    expected = session.get(Transaction, match.expected_id)
    if expected is None or expected.schedule_id is None:
        return None
    schedule = session.get(Schedule, expected.schedule_id)
    scheduled = price_changes.fixed_amount(schedule) if schedule is not None else None
    if schedule is None or scheduled is None or schedule.on_price_change == "ignore":
        return None
    posted = price_changes.posted_amount(schedule, _load_tx(session, match.posted_id))
    if posted is None or not core_price.counts(scheduled, posted, price_changes.threshold()):
        return None
    return {"schedule_id": schedule.id, "from_amount": scheduled, "to_amount": posted}


@router.post("/{suggestion_id}/undo")
def undo(suggestion_id: uuid.UUID, token: WriteToken, session: DbSession) -> SuggestionOut:
    """Take back a decision on a match or split_backing card (write scope).
    A match card (#705): accepted → the match goes back to review; rejected
    → the pair is proposed again and the rejection forgotten; returns the
    open card — the same one for a schedule occurrence. A split_backing card
    (decision 180): accepted (by a person, or automatically at import) → its
    rows are detached exactly, which is remembered (the card is returned
    rejected, and nothing attaches them again); rejected → the card is open
    again. 422 when the rows moved on since, or for any other kind or
    status."""
    try:
        row = service.undo_match_decision(session, suggestion_id=suggestion_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return suggestion_out(session, row)


@router.post("/{suggestion_id}/decide")
def decide(
    suggestion_id: uuid.UUID, body: DecisionRequest, token: WriteToken, session: DbSession
) -> DecisionOut:
    """accept / edit_then_accept apply the draft: a schedule suggestion
    creates the schedule (active, materialized); a transfer_link suggestion
    creates the rule as a DRAFT and returns `projected_links` — activate it
    through POST /rules/{rule_id}/state with that count confirmed; a trade_rule
    suggestion creates its categorize rule as a DRAFT and returns
    `projected_matches` (activate it, then apply-history to mark history,
    dry run first). reject is
    durable and scoped; snooze hides it until a date. Nothing ever
    auto-accepts, and nothing here activates a rule. A match suggestion's
    accept confirms the proposal and reject
    rejects it for good; it has nothing to edit. If its proposal is already
    gone the suggestion is withdrawn and the call answers 422. A
    transfer_pair suggestion's accept confirms the transfer (as POST
    /matching/confirm-transfer does: `transfer` names the merged row and the
    transfer_link suggestion it proposed) and reject remembers that the pair
    is not a transfer — the automatic link paths leave it alone too; nothing
    to edit, and a pair whose rows moved on withdraws it with a 422. A split
    suggestion's accept splits the row with the draft's lines (or the
    edited `lines`, edit_then_accept) through PUT /transactions/{id}/split;
    a row that stopped being splittable answers 422. A sign_change
    suggestion's accept (or reject) acknowledges it; nothing else changes. A
    split_backing suggestion's accept attaches its rows to the split line
    without rewriting the split (`split_backing`), reject remembers they are
    not its backing (exactly); nothing to edit, and rows that moved on
    withdraw it with a 422."""
    try:
        row, created = service.decide(
            session,
            suggestion_id=suggestion_id,
            decision=body.decision,
            token=token,
            edits=body.edits,
            note=body.note,
            reject_scope=body.reject_scope,
            snooze_until=body.snooze_until,
        )
    except service.SuggestionWithdrawn as exc:
        session.commit()  # the withdrawal stands; the card leaves the inbox
        raise _handle(exc) from exc
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    out = DecisionOut(suggestion=suggestion_out(session, row))
    if isinstance(created, Schedule):
        out.schedule = ScheduleOut.from_model(created)
    elif isinstance(created, Rule):
        out.rule = RuleOut.from_model(created, _Accounts(session))
        if created.type == rules_service.TYPE_TRANSFER_LINK:
            out.projected_links = rules_service.project_links(session, created)
        else:
            out.projected_matches = rules_service.project_matches(session, created)
    elif isinstance(created, Match):
        out.match = MatchOut.from_model(created)
    if row.kind == service.KIND_SPLIT and row.result_entity_id is not None:
        out.split_transaction_id = row.result_entity_id
    if row.kind == service.KIND_SPLIT_BACKING and row.result_entity_id is not None:
        out.split_backing = SplitBackingDecisionOut(
            transaction_id=row.result_entity_id,
            backing_ids=[r["id"] for r in (row.draft or {}).get("rows", [])],
        )
    if (
        row.kind == service.KIND_MATCH
        and isinstance(created, Match)
        and created.state == "confirmed"
    ):
        offer = _auto_confirm_offer(session, created)
        if offer is not None:
            out.auto_confirm_offer = AutoConfirmOfferOut(**offer)
        price_offer = _price_change_offer(session, created)
        if price_offer is not None:
            out.price_change_offer = PriceChangeOfferOut(**price_offer)
    if isinstance(created, service.TransferPairConfirmed):
        out.transfer = TransferPairDecisionOut(
            merged_transaction_id=created.merged.id,
            suggestion_id=created.proposed.id if created.proposed is not None else None,
        )
    return out
