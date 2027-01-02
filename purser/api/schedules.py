"""Schedules & forecast API."""

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import date as date_value_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session, selectinload

from purser import (
    amount_choice,
    match_criteria,
    occurrences,
    schedule_amounts,
    schedule_form,
    schedule_lines,
    schedule_timing,
    tags,
    transaction_identity,
)
from purser import schedules as service
from purser import suggestions as suggestions_service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import Emits, disclose
from purser.api.tags import TAG_REFS_HELP, TagBrief
from purser.core import forecasting as core_forecasting
from purser.core import matching as core_matching
from purser.db import DbSession, id_in
from purser.decimals import PlainDecimal
from purser.feed.sync_window import ForecastUpdating, start_forecast_snapshot
from purser.ledger import LedgerError, NotFoundError
from purser.live.topics import FINANCE, LEDGER, SCHEDULES, live
from purser.models import Account, Payee, Schedule, ScheduleLine, Suggestion

router = APIRouter(prefix="/schedules", tags=["schedules"])
forecast_router = APIRouter(prefix="/forecast", tags=["forecast"])


EstimateBasisLiteral = Literal[
    "last",
    "rolling_avg_3",
    "rolling_avg_12",
    "counterparty_balance",
    "rolling_avg",
    "same_time_last_year",
    "typed",
    "none",
]
# Where an expected amount came from (decision 80): core_forecasting.AMOUNT_BASES.
AmountBasisLiteral = Literal[
    "fixed",
    "last",
    "rolling_avg_3",
    "rolling_avg_12",
    "counterparty_balance",
    "rolling_avg",
    "same_time_last_year",
    "typed",
    "none",
    "override",
    "statement",
    "statement_close",
    "cycle_to_date",
    "cycle_projection",
    "statement_average",
    "same_cycle_last_year",
    "last_statement",
    "minimum_due",
]
_BASIS_DESCRIPTION = (
    "where the amount comes from: fixed, an estimate basis (last, rolling_avg_3, "
    "rolling_avg_12, rolling_avg, same_time_last_year, typed, none, counterparty_balance = the "
    "card's current balance), override (a "
    "pinned instance: the amount is yours), statement (a recorded card statement, decision "
    "80), or a card payment sized from its statement cycle (decision 136): statement_close "
    "(the statement has closed; what remains of it), cycle_to_date (what is owed so far, "
    "less closed statements still to be paid), cycle_projection (the next statement, "
    "projected to its close), statement_average, same_cycle_last_year or last_statement (later "
    "payments), minimum_due (an estimated minimum payment)"
)
AmountFromLiteral = Literal[
    "fixed", "estimate", "statement_balance", "current_balance", "minimum_due"
]
EstimateFromLiteral = Literal["last", "average", "last_year", "typed", "none"]
_AMOUNT_FROM = (
    "how the amount is decided. A bill, income or transfer: fixed (amount) or estimate; a "
    "transfer to a loan also current_balance (what it owes). A "
    "payment to a credit card: statement_balance (a closed statement; the open one is what is "
    "charged so far plus the usual daily spending), current_balance (the next payment is what "
    "the card owes today), minimum_due (amount; without one, 40.00 or 1% of the statement when "
    "that is more, never more than the statement) or fixed; one already "
    "saved as estimate (from its own past payments) keeps it until it is changed. GET "
    "/schedules/amount-form lists what a schedule offers"
)
_ESTIMATE_FROM = (
    "where an estimate comes from, for estimate, statement_balance, current_balance and a "
    "minimum_due without an amount: last (the last payment, or the card's last statement), "
    "average (of the last estimate_count of them), last_year (the payment or statement a year "
    "earlier, else an average), typed (amount) or none (a card payment is planned only from "
    "what the card says; not for minimum_due). Null where it does not apply"
)
_ESTIMATE_COUNT = (
    "with estimate_from=average: how many payments (default 3) or statements (default 6)"
)
_CLOSE_DAY_DESCRIPTION = (
    "a payment to a credit card: the day of the month its statement closes, saved on the card "
    "account itself, so it changes every schedule that pays the card. Null clears it; not sent "
    "leaves it. Refused with propose=true"
)
_AMOUNT_DESCRIPTION = (
    "the fixed amount, the typed estimate or minimum due, or, under any other estimate, the "
    "amount until there are past payments; negative = money out. Sent beside amount_from, "
    "estimate_from or estimate_count, a payment to a credit card is money out whichever sign it "
    "has; sent without them, every amount is stored as it is sent"
)
_OLD_NAME = "an older name; send amount_from and estimate_from instead, never both"
PaymentAmountLiteral = Literal[
    "statement_balance", "cycle_to_date", "minimum_due", "fixed", "current_balance"
]
LaterEstimateLiteral = Literal[
    "statement_average", "same_cycle_last_year", "last_statement", "fixed", "none"
]
_PAYMENT_AMOUNT_DESCRIPTION = (
    "a payment to a credit card with a statement closing day (decision 136): how much is "
    "paid — statement_balance (what the statement showed, less credits since), "
    "cycle_to_date (the same, but the next statement is what is owed so far, with no "
    "projected spending, and nothing is planned while nothing is owed), minimum_due "
    "(a recorded statement's minimum; else the schedule's amount), fixed (the schedule's "
    "amount; saved and read back as amount_type fixed) or current_balance (the card's "
    "balance now). Null: the estimate basis sizes every payment"
)
_LATER_ESTIMATE_DESCRIPTION = (
    "with payment_amount: how payments after the next are estimated — statement_average "
    "(the average of the last later_window statements), same_cycle_last_year (the "
    "statement a year earlier, else the average), last_statement, fixed (the schedule's "
    "amount) or none "
    "(not planned until their statement is the next one)"
)
AutopostLiteral = Literal["auto_post", "wait_for_match"]
AmountMatchLiteral = Literal["exact", "within", "any"]
PayeeMatchLiteral = Literal["automatic", "equals", "contains"]
_AUTOPOST_DESCRIPTION = (
    "auto_post enters an occurrence on its due date; wait_for_match leaves it planned "
    "until you enter it or its bank transaction matches it"
)
_AMOUNT_MATCH_DESCRIPTION = (
    "how far a bank transaction's amount may differ from an occurrence's for the match to be "
    "certain (decisions 186, 197): exact = the same amount; within = at most within_amount or "
    "within_percent of the scheduled amount; any = any amount. The bank's text must agree "
    "too, the dates be within match_days, and nothing else meet the same criteria. A certain "
    "match is automatic unless the household's auto_match is recommend; a differing "
    "amount the option does not allow is a card saying the amount changed. Default: exact "
    "for a fixed amount, any for an estimated one (a card payment sized from its statement "
    "is estimated)"
)


_PAYEE_MATCH_DESCRIPTION = (
    "how a bank transaction agrees on who (decision 224): automatic = the schedule's payee as "
    "whole words, or on a transfer without a payee the other account's name; equals = the one "
    "text of payee_match_texts is the bank transaction's payee or its description; contains = any "
    "of payee_match_texts is in either, as a run of whole words. "
    "Both sides are compared normalized (case, accents and punctuation ignored). A bank "
    "transaction that does not agree never matches on its own; at the scheduled amount and date it "
    "is suggested. A linked transfer can match through the text of an original bank transaction"
)
_PAYEE_MATCH_TEXTS_DESCRIPTION = (
    "the bank's texts for payee_match: one for equals, 1 to "
    f"{service.PAYEE_MATCH_TEXTS_MAX} for contains, where any of them is enough; at most "
    f"{service.PAYEE_MATCH_TEXT_MAX} characters each"
)

_ON_DIFFERENCE_DESCRIPTION = (
    "when a matched bank transaction's amount differs from the lines' total: line = add the "
    "difference to one line (difference_target, else the largest line in the row's "
    "direction), category = one extra line to the category difference_target names, "
    "uncategorized = one extra line with no category, so the transaction asks for review, ask = "
    "split nothing on its own and offer a split card with the difference placed as line would"
)


class BankTextIn(BaseModel):
    """One text the bank writes on a schedule's transactions (#1622)."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(description="needs letters or digits")
    anywhere: bool = Field(
        default=False,
        description="contains only: also find the text inside a longer word; it then needs at "
        f"least {core_matching.ANYWHERE_MIN_CHARACTERS} letters or digits",
    )


class BankTextOut(BaseModel):
    text: str
    anywhere: bool = Field(description="also found inside a longer word")


def _bank_texts(texts: list[BankTextIn] | None) -> list[core_matching.BankText] | None:
    if texts is None:
        return None
    return [core_matching.BankText(t.text, anywhere=t.anywhere) for t in texts]


class ScheduleLineIn(BaseModel):
    """One split line of a schedule, written as a split's line is."""

    model_config = ConfigDict(extra="forbid")

    category: str = Field(
        description="category path or id, or '[account path or id]' for an account line"
    )
    amount: PlainDecimal = Field(
        decimal_places=4,
        max_digits=20,
        description="the line's share in the schedule amount's sign (negative = money out)",
    )
    memo: str | None = Field(default=None, max_length=500)
    takes_difference: bool | None = None
    from_loan_terms: bool | None = Field(
        default=None,
        description="mark the loan account and its interest category to compute at entry",
    )
    tags: list[str] | None = Field(
        default=None,
        description="put on the split line written from this one; an empty list removes them. "
        f"Left out, the line keeps the tags of the one it replaces. {TAG_REFS_HELP}",
    )


class ScheduleLineOut(BaseModel):
    category: str | None = Field(
        description="its target, as a split line writes it; null once that account was deleted"
    )
    amount: PlainDecimal
    memo: str | None = None
    takes_difference: bool = False
    from_loan_terms: bool = False
    tags: list[TagBrief] = Field(default_factory=list, description="the line's own tags, by name")


_TIMING_VARIES_DESCRIPTION = (
    "For purchases whose day can move. Wait for the bank transaction and count future "
    "dates from the last payment or date someone set. Off unless chosen."
)


class TimingWindowOut(BaseModel):
    due_date: date_value_type
    early_days: int
    late_days: int


_TAGS_DESCRIPTION = (
    "Put on each transaction the schedule enters or is matched to, beside the tags it has. A tag "
    "somebody takes off one of them stays off"
)


class ScheduleOut(BaseModel):
    id: uuid.UUID
    name: str = Field(
        description="the label, derived: the memo, else the payee, else the transfer "
        "counterparty account's name; written as each instance's description"
    )
    payee: str | None = Field(default=None, description="who is paid or pays (#534)")
    memo: str | None = Field(default=None, description="free-text note (#534)")
    account_id: uuid.UUID
    counterparty_account_id: uuid.UUID | None = Field(
        default=None, description="set = transfer schedule (two-leg instances); null = flat"
    )
    category_path: str | None = Field(default=None, description="posting template (flat schedules)")
    rrule: str
    dtstart: date_value_type
    once: bool = Field(
        default=False, description="a one-time schedule: one occurrence, on dtstart (COUNT=1)"
    )
    ends_on: date_value_type | None = Field(
        default=None,
        description="the last day an occurrence can fall on (the rule's UNTIL); null = no end",
    )
    date_type: Literal["fixed", "estimated"] = "fixed"
    amount_type: str
    amount: PlainDecimal | None
    estimate_basis: str | None
    payment_amount: PaymentAmountLiteral | None = Field(
        default=None, description=_PAYMENT_AMOUNT_DESCRIPTION
    )
    later_estimate: LaterEstimateLiteral | None = Field(
        default=None, description=_LATER_ESTIMATE_DESCRIPTION
    )
    later_window: int | None = Field(
        default=None, description="statements later_estimate averages; null = 6"
    )
    estimate_window: int | None = Field(
        default=None, description="payments estimate_basis=rolling_avg averages; else null"
    )
    amount_from: AmountFromLiteral = Field(description=_AMOUNT_FROM)
    estimate_from: EstimateFromLiteral | None = Field(description=_ESTIMATE_FROM)
    estimate_count: int | None = Field(description=_ESTIMATE_COUNT + "; else null")
    statement_close_day: int | None = Field(
        description="the closing day of the credit card it pays; null for none and for any "
        "other schedule"
    )
    currency: str
    next_due: date_value_type | None
    next_due_estimated: bool = Field(
        default=False,
        description="next_due is an estimate, shown as 'around' it (decision 504): the timing "
        "varies and nobody set or confirmed that payment's date",
    )
    autopost_policy: str = Field(description=_AUTOPOST_DESCRIPTION)
    next_amount: PlainDecimal | None = Field(
        default=None,
        description="The amount of the payment on next_due, signed like amount; null when no "
        "payment is planned or it has no figure.",
    )
    next_amount_estimated: bool = Field(
        default=False, description="next_amount is an estimate, shown with the ≈ sign."
    )
    next_amount_source: str | None = Field(
        default=None,
        description="Where next_amount comes from, in words to show as they are; with no "
        "next_amount, why there is none.",
    )
    timing_varies: bool = Field(default=False, description=_TIMING_VARIES_DESCRIPTION)
    timing_window: TimingWindowOut | None = None
    amount_match: AmountMatchLiteral = Field(description=_AMOUNT_MATCH_DESCRIPTION)
    within_amount: PlainDecimal | None = Field(
        default=None, description="within: the largest difference confirmed, in money"
    )
    within_percent: PlainDecimal | None = Field(
        default=None, description="within: the largest difference confirmed, in percent"
    )
    match_days: int = Field(
        default=3, description="the largest date difference a rule confirms (0 to 5)"
    )
    payee_match: PayeeMatchLiteral = Field(
        default="automatic", description=_PAYEE_MATCH_DESCRIPTION
    )
    payee_match_texts: list[BankTextOut] = Field(
        default_factory=list,
        description=_PAYEE_MATCH_TEXTS_DESCRIPTION + "; empty for automatic",
    )
    source: str
    status: str
    ended_at: datetime | None
    tags: list[TagBrief] = Field(default_factory=list, description="by name. " + _TAGS_DESCRIPTION)
    lines: list[ScheduleLineOut] = Field(
        default_factory=list,
        description="split lines (#1079): the bank transaction a matched occurrence is split into; "
        "empty = none",
    )
    on_difference: Literal["line", "category", "uncategorized", "ask"] = Field(
        default="line", description=_ON_DIFFERENCE_DESCRIPTION
    )
    difference_target: str | None = Field(
        default=None,
        description="line: the target of the line that takes the difference (null = the "
        "largest line in the row's direction); category: the category of its own line",
    )

    @classmethod
    def from_model(cls, s: Schedule, timing: schedule_timing.Window | None = None) -> "ScheduleOut":
        session = object_session(s)
        assert session is not None
        described = schedule_lines.describe(s)
        described["lines"] = [
            {**line, "tags": TagBrief.many(line["tags"])} for line in described["lines"]
        ]
        return cls(
            **described,
            tags=TagBrief.many(tags.ordered(s.tags)),
            **service.amount_fields(session, s),
            id=s.id,
            name=service.display_label(s),
            payee=s.payee.label if s.payee is not None else None,
            memo=s.memo,
            account_id=s.account_id,
            counterparty_account_id=s.counterparty_account_id,
            category_path=str(s.category_path) if s.category_path else None,
            rrule=s.rrule,
            dtstart=s.dtstart,
            once=core_forecasting.is_once(s.rrule),
            ends_on=core_forecasting.rule_until(s.rrule),
            date_type=s.date_type,
            amount_type=s.amount_type,
            amount=s.amount,
            estimate_basis=s.estimate_basis,
            payment_amount=s.payment_amount,
            later_estimate=s.later_estimate,
            later_window=s.later_window,
            estimate_window=s.estimate_window,
            currency=s.currency.strip(),
            next_due=s.next_due,
            autopost_policy=s.autopost_policy,
            timing_varies=s.timing_varies,
            timing_window=TimingWindowOut(
                due_date=timing.due_date, early_days=timing.early_days, late_days=timing.late_days
            )
            if timing
            else None,
            amount_match=s.amount_match,
            within_amount=s.within_amount,
            within_percent=s.within_percent,
            match_days=s.match_days,
            payee_match=s.payee_match,
            payee_match_texts=[BankTextOut(**t) for t in s.payee_match_texts or ()],
            source=s.source,
            status=s.status,
            ended_at=s.ended_at,
        )


def _outs(session: Session, rows: Sequence[Schedule]) -> list[ScheduleOut]:
    windows = schedule_timing.next_windows(session, rows)
    around = occurrences.next_due_estimated(session, rows)
    # Held so each row's other account is read from the session, not one by one.
    others = session.scalars(
        select(Account).where(
            id_in(
                Account.id, {s.counterparty_account_id for s in rows if s.counterparty_account_id}
            )
        )
    ).all()
    out = []
    for schedule in rows:
        item = ScheduleOut.from_model(schedule, windows.get(schedule.id))
        item.next_due_estimated = schedule.id in around
        if schedule.next_due is not None:
            for payment in schedule_amounts.next_payments(session, schedule):
                item.next_amount = payment.amount
                item.next_amount_estimated = payment.estimated
                item.next_amount_source = payment.source
        out.append(item)
    del others
    return out


class SuggestionRef(BaseModel):
    """What a `propose=true` create returns (#233, #436): the suggestion the
    draft landed in, not a schedule. `status='proposed'` keeps the old
    contract readable; `suggestion_id` is the row to decide on."""

    id: uuid.UUID
    suggestion_id: uuid.UUID
    status: Literal["proposed"] = "proposed"
    source: str
    kind: Literal["schedule", "schedule_update"] = "schedule"
    headline: str


def _suggestion_ref(row: Suggestion, names: suggestions_service.AccountNames) -> SuggestionRef:
    return SuggestionRef(
        id=row.id,
        suggestion_id=row.id,
        source=row.source,
        headline=suggestions_service.headline(row, names),
    )


class InstanceOut(BaseModel):
    status: str
    """A live (unmatched) expected instance of a schedule."""

    transaction_id: uuid.UUID
    certainty: occurrences.CertaintyOut | None = None
    change_note: str | None = None
    date: date_value_type
    occurrence_date: date_value_type | None = Field(
        description="the rule slot the instance fills; differs from date after an edit"
    )
    amount: PlainDecimal | None
    tags: list[TagBrief] = Field(
        default_factory=list,
        description="the payment's own tags, by name: the schedule's, and what somebody added or "
        "took off. In `matched_instances`, the tags its bank transaction has now",
    )
    pinned: bool = Field(description="edited by a human/agent; exempt from rule refresh/resync")
    overdue: bool
    basis: AmountBasisLiteral = Field(description=_BASIS_DESCRIPTION)
    statement_balance: PlainDecimal | None = Field(
        default=None,
        description="the card statement balance recorded for this payment, as printed (owed)",
    )
    statement_date: date_value_type | None = Field(
        default=None, description="the statement's closing date, when recorded"
    )
    statement_source: Literal["human", "agent"] | None = Field(
        default=None, description="who recorded the statement"
    )
    minimum_due: PlainDecimal | None = Field(
        default=None, description="the recorded statement's minimum payment, when given"
    )


class ScheduleDetail(ScheduleOut):
    instances: list[InstanceOut]
    matched_instances: list[InstanceOut] = Field(
        default_factory=list, description="Most recent 50 matched occurrences"
    )


class DaySummary(BaseModel):
    min: int
    median: int | float
    max: int


class HistoryAmount(BaseModel):
    min: PlainDecimal
    max: PlainDecimal
    currency: str


class ScheduleHistory(BaseModel):
    matched_count: int
    gap_days: DaySummary | None
    from_planned_days: DaySummary | None
    planned_count: int | None
    amount: HistoryAmount | None


class ScheduleRead(ScheduleDetail):
    history: ScheduleHistory


_ENDS_ON_DESCRIPTION = (
    "the last day an occurrence can fall on, inclusive (stored as the rule's UNTIL, replacing a "
    "COUNT; the rest of the rule stays): expected occurrences after it are dropped, earlier "
    "ones stay"
)
_LINES_DESCRIPTION = (
    "split lines (#1079, decision 189): two or more {category, amount, memo}, as "
    "split_transaction's lines; a matched occurrence's posted bank transaction is split into them. "
    "On a fixed-amount schedule sent without amount, the amount becomes their total. "
    "[] clears them; a transfer schedule takes none"
)
_LINES_FROM_DESCRIPTION = (
    "a split transaction on the schedule's account whose current lines become the "
    "schedule's lines (instead of lines)"
)


class ScheduleCreate(BaseModel):
    # A field the API does not know is refused, not ignored: a client still
    # sending a retired name (auto_confirm*, #1047) must not believe it set
    # a tolerance.
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        default=None,
        description="deprecated (#534): send payee and memo. Without a memo it is split: "
        "a transfer's memo, a flat schedule's payee when none is sent, else its memo",
    )
    account: str = Field(description="account id or path")
    rrule: str | None = Field(
        default=None,
        description="RFC 5545 RRULE, e.g. FREQ=MONTHLY;BYMONTHDAY=19; omitted with once=true",
    )
    dtstart: date_value_type | None = Field(
        default=None,
        description="RRULE anchor (first occurrence for anchor-sensitive rules); default today. "
        "With once=true: the day it happens (required)",
    )
    once: bool = Field(
        default=False,
        description="a one-time schedule: one occurrence on dtstart, no rrule, no ends_on",
    )
    ends_on: date_value_type | None = Field(
        default=None,
        description=_ENDS_ON_DESCRIPTION,
    )
    date_type: Literal["fixed", "estimated"] = "fixed"
    amount_from: AmountFromLiteral | None = Field(default=None, description=_AMOUNT_FROM)
    estimate_from: EstimateFromLiteral | None = Field(default=None, description=_ESTIMATE_FROM)
    estimate_count: int | None = Field(default=None, ge=1, le=24, description=_ESTIMATE_COUNT)
    statement_close_day: int | None = Field(
        default=None, ge=1, le=31, description=_CLOSE_DAY_DESCRIPTION
    )
    amount: PlainDecimal | None = Field(
        default=None, decimal_places=4, max_digits=20, description=_AMOUNT_DESCRIPTION
    )
    amount_type: Literal["fixed", "estimated"] = Field(default="fixed", description=_OLD_NAME)
    payee: str | None = Field(
        default=None, description="who is paid or pays; required for a flat schedule without a memo"
    )
    memo: str | None = Field(default=None, max_length=200, description="free-text note")
    category: str | None = Field(default=None, description="category path for instances")
    counterparty_account: str | None = Field(
        default=None,
        description="the other real account of a recurring transfer (exclusive with category)",
    )
    estimate_basis: EstimateBasisLiteral | None = Field(default=None, description=_OLD_NAME)
    payment_amount: PaymentAmountLiteral | None = Field(
        default=None,
        description=_PAYMENT_AMOUNT_DESCRIPTION
        + ". Omitted on an estimated payment to a card with a closing day: statement_balance",
    )
    later_estimate: LaterEstimateLiteral | None = Field(
        default=None, description=_LATER_ESTIMATE_DESCRIPTION
    )
    later_window: int | None = Field(default=None, ge=1, le=24, description="default 6")
    autopost_policy: AutopostLiteral = Field(default="auto_post", description=_AUTOPOST_DESCRIPTION)
    timing_varies: bool = Field(default=False, description=_TIMING_VARIES_DESCRIPTION)
    amount_match: AmountMatchLiteral | None = Field(
        default=None, description=_AMOUNT_MATCH_DESCRIPTION + ". Omitted: the kind's default"
    )
    within_amount: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=4, max_digits=20, description="within only"
    )
    within_percent: PlainDecimal | None = Field(
        default=None, gt=0, le=100, decimal_places=2, max_digits=5, description="within only"
    )
    match_days: int | None = Field(default=None, ge=0, le=5, description="default 3")
    payee_match: PayeeMatchLiteral | None = Field(
        default=None, description=_PAYEE_MATCH_DESCRIPTION + ". Omitted: automatic"
    )
    payee_match_texts: list[BankTextIn] | None = Field(
        default=None,
        description=_PAYEE_MATCH_TEXTS_DESCRIPTION + " (required with them)",
    )
    note: str | None = Field(
        default=None,
        max_length=200,
        description="with propose=true: evidence for the person deciding the proposal, such "
        "as the statement line it came from; kept encrypted with the suggestion and shown on "
        "its card. A direct create has no suggestion and keeps no note.",
    )
    propose: bool = Field(
        default=False,
        description="land a suggestion in the inbox for the user to decide instead of "
        "creating the schedule; for an agent acting on its own initiative (#436)",
    )
    tags: list[str] = Field(
        default_factory=list, description=f"{_TAGS_DESCRIPTION}. {TAG_REFS_HELP}"
    )
    lines: list[ScheduleLineIn] | None = Field(
        default=None,
        description=_LINES_DESCRIPTION,
    )
    lines_from: uuid.UUID | None = Field(default=None, description=_LINES_FROM_DESCRIPTION)
    on_difference: Literal["line", "category", "uncategorized", "ask"] | None = Field(
        default=None,
        description=_ON_DIFFERENCE_DESCRIPTION
        + ". Default with lines: uncategorized; line when a line is marked, a target is named or a "
        "line pays a loan",
    )
    difference_target: str | None = Field(
        default=None, description="see on_difference: a line's target, or a category path"
    )


class ScheduleUpdate(BaseModel):
    """Every field optional; only the fields sent change. A rule change
    resyncs live un-pinned instances; a new name or payee relabels live
    instances whose label still equals the old one (see DESIGN §6). A field
    the API does not know is refused (#1047)."""

    model_config = ConfigDict(extra="forbid")

    propose: bool | None = None
    note: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, description="deprecated (#534): send payee and memo")
    rrule: str | None = Field(
        default=None, description="replaces the whole rule, its UNTIL, EXDATE and RDATE included"
    )
    dtstart: date_value_type | None = None
    once: bool | None = Field(
        default=None,
        description="true makes it a one-time schedule on dtstart (required; no rrule, no "
        "ends_on); send rrule to make it repeat",
    )
    ends_on: date_value_type | None = Field(
        default=None,
        description=_ENDS_ON_DESCRIPTION + "; null removes the end. Not sent: the end stays",
    )
    date_type: Literal["fixed", "estimated"] | None = None
    amount_from: AmountFromLiteral | None = Field(default=None, description=_AMOUNT_FROM)
    estimate_from: EstimateFromLiteral | None = Field(default=None, description=_ESTIMATE_FROM)
    estimate_count: int | None = Field(default=None, ge=1, le=24, description=_ESTIMATE_COUNT)
    statement_close_day: int | None = Field(
        default=None, ge=1, le=31, description=_CLOSE_DAY_DESCRIPTION
    )
    amount: PlainDecimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description=_AMOUNT_DESCRIPTION
        + ". Null clears it when amount_from, estimate_from or estimate_count is sent too, and "
        "otherwise means not sent",
    )
    amount_type: Literal["fixed", "estimated"] | None = Field(default=None, description=_OLD_NAME)
    payee: str | None = Field(default=None, description='"" clears it (a memo must remain)')
    memo: str | None = Field(default=None, max_length=200, description='"" clears it')
    category: str | None = None
    counterparty_account: str | None = None
    estimate_basis: EstimateBasisLiteral | None = Field(default=None, description=_OLD_NAME)
    payment_amount: PaymentAmountLiteral | None = Field(
        default=None,
        description=_PAYMENT_AMOUNT_DESCRIPTION
        + ". Sending payment_amount, later_estimate and later_window all null turns "
        "statement-cycle sizing off",
    )
    later_estimate: LaterEstimateLiteral | None = Field(
        default=None, description=_LATER_ESTIMATE_DESCRIPTION
    )
    later_window: int | None = Field(default=None, ge=1, le=24, description="default 6")
    autopost_policy: AutopostLiteral | None = Field(default=None, description=_AUTOPOST_DESCRIPTION)
    timing_varies: bool | None = Field(default=None, description=_TIMING_VARIES_DESCRIPTION)
    amount_match: AmountMatchLiteral | None = Field(
        default=None,
        description=_AMOUNT_MATCH_DESCRIPTION
        + ". Sending it replaces the rule with the tolerance sent beside it; setting within "
        "or any confirms the schedule's waiting proposals the rule covers at once. An edit "
        "that switches the amount kind and sends none takes the new kind's default",
    )
    within_amount: PlainDecimal | None = Field(
        default=None, ge=0, decimal_places=4, max_digits=20, description="within only"
    )
    within_percent: PlainDecimal | None = Field(
        default=None, gt=0, le=100, decimal_places=2, max_digits=5, description="within only"
    )
    match_days: int | None = Field(
        default=None, ge=0, le=5, description="default 3; sent alone it adjusts the current rule"
    )
    payee_match: PayeeMatchLiteral | None = Field(
        default=None,
        description=_PAYEE_MATCH_DESCRIPTION
        + ". automatic clears the texts. A change withdraws the schedule's open match "
        "proposals whose bank transaction fails the rule and decides those occurrences again",
    )
    payee_match_texts: list[BankTextIn] | None = Field(
        default=None,
        description=_PAYEE_MATCH_TEXTS_DESCRIPTION
        + "; sent alone it replaces the current rule's texts",
    )
    add_payee_match_text: str | None = Field(
        default=None,
        max_length=service.PAYEE_MATCH_TEXT_MAX,
        description="one more bank text the schedule accepts, as whole words: what a match "
        "answer's bank_text.offer names. The rule becomes contains with it added; automatic "
        "keeps the payee (on a transfer without one, the other account's name) as the first "
        "text and equals keeps its text. Not sent together with the other bank-text fields",
    )
    tags: list[str] | None = Field(
        default=None,
        description=f"{_TAGS_DESCRIPTION}. The schedule's tags from now on, its upcoming payments "
        "included, not the transactions already entered; an empty list removes them, absent or "
        f"null leaves them. {TAG_REFS_HELP}",
    )
    lines: list[ScheduleLineIn] | None = Field(default=None, description=_LINES_DESCRIPTION)
    lines_from: uuid.UUID | None = Field(default=None, description=_LINES_FROM_DESCRIPTION)
    on_difference: Literal["line", "category", "uncategorized", "ask"] | None = Field(
        default=None,
        description=_ON_DIFFERENCE_DESCRIPTION
        + ". Unsent, a schedule keeps its rule; one given its first lines gets the default of a "
        "create",
    )
    difference_target: str | None = Field(
        default=None,
        description="see on_difference: a line's target, or a category path; null clears it",
    )


# The range's fields stay, empty, for the apps released before it went
# (decision 312).
RETIRED_RANGE = (
    "Retired, always null: the forecast has no estimate range. Kept for apps up to 2027.1.0"
)


class ForecastRangeOut(BaseModel):
    """Retired: the type of ``range``, which is always null."""

    low: PlainDecimal
    high: PlainDecimal


class ForecastPointOut(BaseModel):
    """Retired: the type of ``pessimistic_low`` and ``optimistic_low``, always null."""

    date: date_value_type
    balance: PlainDecimal


class ForecastEventOut(BaseModel):
    label: str
    amount: PlainDecimal
    transaction_id: uuid.UUID | None
    projected: bool = Field(
        default=False, description="expanded from the rule; no instance row exists yet"
    )
    overdue: bool = Field(default=False, description="dated before today and still due")
    basis: AmountBasisLiteral | None = Field(default=None, description=_BASIS_DESCRIPTION)
    certainty: occurrences.CertaintyOut | None = None
    range: ForecastRangeOut | None = Field(default=None, description=RETIRED_RANGE)
    payee: str | None = Field(
        default=None,
        description="the payee's name; null when there is none (a transfer). `label` is the "
        "row's description, which a schedule writes from its memo, payee or other account",
    )
    schedule_id: uuid.UUID | None = Field(
        default=None,
        description="the schedule the occurrence belongs to; null for a one-off expected row",
    )
    occurrence_date: date_value_type | None = Field(
        default=None,
        description=(
            "the rule slot it fills (null for a one-off expected row): with schedule_id it "
            "names the occurrence as the schedule's instances list it, and addresses a "
            "projected slot (/schedules/{schedule_id}/occurrences/{occurrence_date}/certainty); an "
            "instance's transaction_id names it as Needs attention does (#1442)"
        ),
    )


def forecast_event_out(e: core_forecasting.ForecastEvent) -> ForecastEventOut:
    """One forecast event as ``/forecast`` and the balance chart read send it."""
    return ForecastEventOut(
        label=e.label,
        amount=e.amount,
        transaction_id=e.transaction_id,
        projected=e.projected,
        overdue=e.overdue,
        basis=e.basis,
        certainty=e.certainty,
        payee=e.payee,
        schedule_id=e.schedule_id,
        occurrence_date=e.occurrence_date,
    )


class ForecastDayOut(BaseModel):
    date: date_value_type
    balance: PlainDecimal
    events: list[ForecastEventOut]
    low: PlainDecimal | None = Field(default=None, description=RETIRED_RANGE)
    high: PlainDecimal | None = Field(default=None, description=RETIRED_RANGE)


class ForecastCoverage(BaseModel):
    """What the projection is made of (#235) — zero active schedules means a
    line that is flat by construction, not a calm month."""

    schedules_active: int
    instances: int
    projected: int
    suggestions_open: int
    matches_pending: int = Field(
        default=0,
        description=(
            "instances left out of the line as paid: the bank transaction of an open match "
            "proposal's payment is already in the opening balance (decision 76)"
        ),
    )
    matches_pending_net: PlainDecimal | None = Field(
        default=None, description="net of the left-out instances' legs; null when zero"
    )


class ScheduleEndingOut(BaseModel):
    """A schedule whose last occurrence is inside the forecast (#1903); those
    that share a name are one entry (#1924)."""

    model_config = ConfigDict(from_attributes=True)

    schedule_id: uuid.UUID
    name: str = Field(
        description="its occurrence's payee, or its label when it has none; for several "
        'schedules of one name, with how many: "Example Corp (3 schedules)"'
    )
    last_date: date_value_type = Field(
        description="the day its last occurrence lands, the latest of several"
    )


SCHEDULES_ENDING_DESCRIPTION = (
    "the account's active schedules whose last occurrence falls inside the forecast, by that "
    "day then name, those that share a name as one entry; a one-time schedule is not listed"
)


class ForecastOut(BaseModel):
    account_id: uuid.UUID
    account_path: str
    start_balance: PlainDecimal
    min_balance: PlainDecimal | None
    first_shortfall: date_value_type | None
    coverage: ForecastCoverage
    days: list[ForecastDayOut]
    schedules_ending: list[ScheduleEndingOut] = Field(
        default=[], description=SCHEDULES_ENDING_DESCRIPTION
    )
    pessimistic_low: ForecastPointOut | None = Field(default=None, description=RETIRED_RANGE)
    optimistic_low: ForecastPointOut | None = Field(default=None, description=RETIRED_RANGE)
    opening_shortfall: bool = Field(
        default=False,
        description=(
            "today's opening balance (start_balance, before what is due today) is already "
            "below the floor (min_balance, else zero; not for a credit card). first_shortfall "
            "reads day 0 onward, so an account overdrawn now with a deposit due today has "
            "this and no first_shortfall"
        ),
    )


def _handle(exc: LedgerError) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if "requires write scope" in str(exc):
        return HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))


_SIZING = ("amount_from", "estimate_from", "estimate_count")
_OLD_SIZING = ("amount_type", "estimate_basis", "payment_amount", "later_estimate", "later_window")


def _choice(
    body: "ScheduleCreate | ScheduleUpdate | ScheduleFormRequest",
    amount: Decimal | None,
    lines: list[schedule_lines.Line] | None = None,
) -> amount_choice.Request | None:
    """The amount as the request chooses it; None when it uses the older
    names, or none."""
    if all(getattr(body, name) is None for name in _SIZING):
        return None
    if older := [name for name in _OLD_SIZING if name in body.model_fields_set]:
        raise LedgerError(
            f"{', '.join(older)}: an older name for the amount; it cannot be sent together with "
            f"{', '.join(_SIZING)}"
        )
    amount_from = body.amount_from
    if amount_from == amount_choice.FIXED:
        amount = schedule_lines.amount_for(lines, "fixed", amount)
    return amount_choice.Request(
        amount_from=amount_from,
        estimate_from=body.estimate_from,
        estimate_count=body.estimate_count,
        amount=amount,
        amount_set=amount is not None or "amount" in body.model_fields_set,
    )


def _line_inputs(session: Session, lines: list[ScheduleLineIn] | None) -> list[Any] | None:
    from purser import splits

    if lines is None:
        return None
    return [
        splits.LineInput(
            target=line.category,
            amount=line.amount,
            memo=line.memo,
            takes_difference=bool(line.takes_difference),
            from_loan_terms=bool(line.from_loan_terms),
            tags=tuple(t.id for t in tags.resolve(session, line.tags))
            if line.tags is not None
            else None,
        )
        for line in lines
    ]


def _requested_lines(
    session: Session, account_ref: str, body: "ScheduleCreate | ScheduleUpdate"
) -> list[schedule_lines.Line] | None:
    from purser import ledger

    account = ledger.resolve_account(session, account_ref)
    return schedule_lines.requested(
        session,
        account=account,
        lines=_line_inputs(session, body.lines),
        lines_from=(
            transaction_identity.resolve(session, body.lines_from)
            if body.lines_from is not None
            else None
        ),
    )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_schedule(
    body: ScheduleCreate, token: WriteToken, session: DbSession
) -> ScheduleOut | SuggestionRef:
    """Create a bill/income schedule, active. With `propose=true` it lands
    a SUGGESTION instead (`status='proposed'`, `suggestion_id`) that the
    user's decision turns into the schedule. A proposal for a payee or
    counterparty the account already has a schedule for is refused (422,
    naming that schedule). `lines` (or `lines_from`) gives it split lines and
    `on_difference` what a differing bank amount does with them."""
    try:
        lines = _requested_lines(session, body.account, body)
        if body.propose and (lines or body.on_difference or body.difference_target):
            raise LedgerError("a proposal carries no lines; give them once the schedule exists")
        schedule = service.create_schedule(
            session,
            name=body.name,
            account_ref=body.account,
            rrule=body.rrule,
            date_mode=body.date_type,
            amount_type=body.amount_type,
            amount=schedule_lines.amount_for(lines, body.amount_type, body.amount),
            payee_name=body.payee,
            memo=body.memo,
            category_path=body.category,
            estimate_basis=body.estimate_basis,
            autopost_policy=body.autopost_policy,
            timing_varies=body.timing_varies,
            source="manual" if token.kind == "session" else "agent",
            token=token,
            dtstart=body.dtstart,
            counterparty_account_ref=body.counterparty_account,
            choice=_choice(body, body.amount, lines),
            statement_close_day=body.statement_close_day,
            statement_close_day_set="statement_close_day" in body.model_fields_set,
            note=body.note,
            propose=body.propose,
            payment_amount=body.payment_amount,
            later_estimate=body.later_estimate,
            later_window=body.later_window,
            amount_match=body.amount_match,
            within_amount=body.within_amount,
            within_percent=body.within_percent,
            match_days=body.match_days,
            payee_match=body.payee_match,
            payee_match_texts=_bank_texts(body.payee_match_texts),
            once=body.once,
            ends_on=body.ends_on,
            lines=lines,
            on_difference=body.on_difference,
            difference_target=body.difference_target,
            difference_sent=body.difference_target is not None,
            tag_list=tags.resolve(session, body.tags),
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if isinstance(schedule, Suggestion):
        return _suggestion_ref(schedule, suggestions_service.AccountNames(session))
    return _outs(session, [schedule])[0]


@router.get(
    "",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=(
                    "[].name",
                    "[].memo",
                    "[].lines[].memo",
                    "[].payee_match_texts[].text",
                ),
                amount=(
                    "[].amount",
                    "[].lines[].amount",
                    "[].next_amount",
                    "[].next_amount_source",
                ),
            )
        )
    ],
)
@live(SCHEDULES, LEDGER)
def list_schedules(
    token: ReadToken,
    session: DbSession,
    status_in: Annotated[list[str] | None, Query(alias="status")] = None,
) -> list[ScheduleOut]:
    stmt = (
        select(Schedule)
        .options(
            selectinload(Schedule.payee).selectinload(Payee.alias_target),
            selectinload(Schedule.lines).selectinload(ScheduleLine.account),
            selectinload(Schedule.lines).selectinload(ScheduleLine.tags),
            selectinload(Schedule.tags),
        )
        .order_by(Schedule.created_at)
    )
    if status_in:
        stmt = stmt.where(Schedule.status.in_(status_in))
    rows = list(session.scalars(stmt))
    return _outs(session, rows)


class ScheduleFormRequest(BaseModel):
    """What a scheduled-transaction form says about when it happens and how
    much, saved or not."""

    model_config = ConfigDict(extra="forbid")

    account: str = Field(description="account id or path")
    schedule_id: uuid.UUID | None = Field(
        default=None,
        description="the schedule being edited: its matched history is what an estimate reads",
    )
    rrule: str | None = Field(default=None, description="omitted with once=true")
    once: bool = False
    dtstart: date_value_type | None = Field(default=None, description="default today")
    ends_on: date_value_type | None = None
    counterparty_account: str | None = Field(default=None, description="a transfer's other account")
    timing_varies: bool = Field(default=False, description=_TIMING_VARIES_DESCRIPTION)
    amount_from: AmountFromLiteral | None = Field(default=None, description=_AMOUNT_FROM)
    estimate_from: EstimateFromLiteral | None = Field(default=None, description=_ESTIMATE_FROM)
    estimate_count: int | None = Field(default=None, ge=1, le=24, description=_ESTIMATE_COUNT)
    statement_close_day: int | None = Field(
        default=None,
        ge=1,
        le=31,
        description="the closing day the card would be saved with; null = none, not sent = the "
        "card's own",
    )
    amount: PlainDecimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description="the amount, or an estimate's fallback; negative = money out, with the "
        "same exception as on a save for a payment to a credit card",
    )

    def form(self, **more: Any) -> match_criteria.Form:
        names = {"amount_from", "estimate_from", "estimate_count"}
        values = {
            **self.model_dump(exclude=names),
            "choice": _choice(self, self.amount),
            "statement_close_day_set": "statement_close_day" in self.model_fields_set,
            **more,
        }
        return match_criteria.Form(**values)


class MatchPreviewRequest(ScheduleFormRequest):
    """The scheduled-transaction form as it stands, saved or not. The fields
    are those of a create; a form still being filled in is answered too: a
    blank bank text agrees with nothing, and with no amount yet the amount is
    not compared."""

    payee: str | None = None
    memo: str | None = Field(
        default=None, description="stands in for the payee on a flat schedule that has none"
    )
    amount_type: Literal["fixed", "estimated"] = Field(default="fixed", description=_OLD_NAME)
    estimate_basis: EstimateBasisLiteral | None = Field(default=None, description=_OLD_NAME)
    payment_amount: PaymentAmountLiteral | None = Field(default=None, description=_OLD_NAME)
    later_estimate: LaterEstimateLiteral | None = Field(default=None, description=_OLD_NAME)
    later_window: int | None = Field(default=None, ge=1, le=24, description=_OLD_NAME)
    amount_match: AmountMatchLiteral | None = Field(
        default=None, description="omitted: the amount kind's default"
    )
    within_amount: PlainDecimal | None = Field(default=None, ge=0, decimal_places=4, max_digits=20)
    within_percent: PlainDecimal | None = Field(
        default=None, gt=0, le=100, decimal_places=2, max_digits=5
    )
    match_days: int | None = Field(default=None, ge=0, le=5, description="default 3")
    payee_match: PayeeMatchLiteral = "automatic"
    payee_match_texts: list[BankTextIn] = Field(
        default_factory=list, max_length=service.PAYEE_MATCH_TEXTS_MAX
    )


class MatchPreviewRow(BaseModel):
    transaction_id: uuid.UUID
    date: date_value_type
    payee: str | None = Field(description="the bank's payee, as it was before any match")
    description: str | None = Field(description="the bank's description")
    amount: PlainDecimal = Field(description="on this account; negative = money out")
    bank_text_agrees: bool
    amount_agrees: bool
    date_agrees: bool
    matches: bool = Field(description="all three agree")


class TransferTextOut(BaseModel):
    """What `automatic` looks for in the bank's text on a transfer with no payee."""

    account_name: str = Field(description="the other account, whose name the text must have")
    transfer_words: bool = Field(
        description="true where the money arrives: a word such as payment or transfer is enough too"
    )


class MatchPreview(BaseModel):
    timing_window: TimingWindowOut | None = None
    rows: list[MatchPreviewRow] = Field(
        description=f"newest first, at most {match_criteria.PREVIEW_ROWS}. When there are more, "
        "those that match are kept first, then those whose bank text agrees"
    )
    scanned: int = Field(
        description="the bank transactions compared: the account's last "
        f"{match_criteria.PREVIEW_DAYS} days, at most the newest {match_criteria.PREVIEW_SCAN}"
    )
    matched: int = Field(description="how many of them match, listed or not")
    expected_amount: PlainDecimal | None = Field(
        description="the amount compared with: the fixed amount, or the estimate as it is now; "
        "null when there is none yet, and then the amount is not compared"
    )
    expected_basis: AmountBasisLiteral | None = Field(description=_BASIS_DESCRIPTION)
    amount_low: PlainDecimal | None = Field(
        description="the lowest amount the amount criterion accepts; null for any amount"
    )
    amount_high: PlainDecimal | None = Field(
        description="the highest amount it accepts; equal to amount_low when only one is"
    )
    transfer_text: TransferTextOut | None = Field(
        description="a transfer with no payee: what payee_match=automatic looks for; else null"
    )


@router.post(
    "/match-preview",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("rows[].description",),
                amount=("rows[].amount", "expected_amount", "amount_low", "amount_high"),
            )
        )
    ],
)
def match_preview(body: MatchPreviewRequest, token: ReadToken, session: DbSession) -> MatchPreview:
    """Which of the account's recent bank transactions a scheduled
    transaction would match, before it is saved (read scope; nothing is
    stored). Each is compared criterion by criterion: the bank's text, the
    amount, and the date against the nearest due date, on the repeat rule as
    if it had always run."""
    try:
        answer = match_criteria.preview(
            session,
            body.form(payee_match_texts=_bank_texts(body.payee_match_texts) or ()),
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    return MatchPreview(**answer)


class NextPaymentOut(BaseModel):
    date: date_value_type
    amount: PlainDecimal | None = Field(
        description="on this account, negative = money out; null when the schedule plans none"
    )
    amount_estimated: bool = Field(description="the amount is an estimate, not a known amount")
    amount_source: str = Field(description="where the amount comes from, with its figures")


class NextPayments(BaseModel):
    payments: list[NextPaymentOut] = Field(
        description="late payments first; empty while an amount the choice needs is not typed"
    )


@router.post(
    "/next-payments",
    dependencies=[
        disclose(Emits(amount=("payments[].amount", "payments[].amount_source"), narrative=False))
    ],
)
def next_payments(body: ScheduleFormRequest, token: ReadToken, session: DbSession) -> NextPayments:
    """The next three payments a scheduled transaction would plan, before it
    is saved (read scope; nothing is stored): each one's date, its amount,
    whether that is an estimate, and where it comes from. A payment whose
    amount a person set or a statement recorded shows that amount, since
    saving does not change it."""
    try:
        form = body.form()
        if form.choice is None and (body.schedule_id is not None or body.amount is None):
            form = replace(form, choice=schedule_form.UNCHANGED)
        rows = schedule_form.next_payments(session, form)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return NextPayments(
        payments=[
            NextPaymentOut(
                date=row.date,
                amount=row.amount,
                amount_estimated=row.estimated,
                amount_source=row.source,
            )
            for row in rows
        ]
    )


FormField = Literal[
    "amount", "estimate_from", "estimate_count", "first_amount", "statement_close_day"
]


AmountSignLiteral = Literal["signed", "positive"]
_SIGN = (
    "how the amount is typed: signed = negative is money out; positive = the size of the payment, "
    "which Purser stores as money out"
)


class AmountFormValues(BaseModel):
    amount_from: AmountFromLiteral
    estimate_from: EstimateFromLiteral | None
    estimate_count: int | None
    amount: PlainDecimal | None = Field(description="positive on a payment to a credit card")
    statement_close_day: int | None


class EstimateChoiceOut(BaseModel):
    value: EstimateFromLiteral
    label: str
    fields: list[FormField] = Field(description="the fields shown with this choice, in order")
    unit: str | None = Field(default=None, description="what estimate_count counts")
    count_default: int | None = None
    amount_label: str | None = None
    amount_help: str | None = None
    amount_sign: AmountSignLiteral | None = Field(default=None, description=_SIGN)


class AmountChoiceOut(BaseModel):
    value: AmountFromLiteral
    label: str
    amount_match: AmountMatchLiteral = Field(description="the amount option this choice starts at")
    fields: list[FormField] = Field(description="the fields shown with this choice, in order")
    estimate_choices: list[EstimateChoiceOut] = Field(
        description="what Estimate from lists; empty where it does not apply"
    )
    estimate_choices_without_close_day: list[EstimateChoiceOut] | None = Field(
        default=None,
        description="a payment to a credit card: what Estimate from lists while the card has no "
        "closing day, saved or typed in this form. The estimate then reads this schedule's past "
        "payments, not the card's statements",
    )
    amount_label: str | None = None
    amount_required: bool | None = None
    amount_help: str | None = Field(default=None, description="a line to show under the field")
    amount_sign: AmountSignLiteral | None = Field(default=None, description=_SIGN)
    estimate_from_when_amount_empty: bool | None = Field(
        default=None, description="true: estimate_from shows only while the amount is empty"
    )


class AmountFromOut(BaseModel):
    label: str
    choices: list[AmountChoiceOut]


class FormLabel(BaseModel):
    label: str


class FirstAmountOut(FormLabel):
    help: str | None = None
    sign: AmountSignLiteral = Field(description=_SIGN)


class CloseDayFormOut(BaseModel):
    label: str
    suggested: int | None = Field(description="a day worked out from the card's payments")
    suggestion: str | None = Field(description="the suggested day with what supports it")
    without: str = Field(description="what happens while no day is set")


class AmountForm(BaseModel):
    kind: Literal["bill", "transfer", "loan_payment", "card_payment"]
    values: AmountFormValues
    amount_from: AmountFromOut
    estimate_from: FormLabel
    first_amount: FirstAmountOut = Field(
        description="where amount is typed when an estimate has nothing to go on yet"
    )
    statement_close_day: CloseDayFormOut | None = Field(
        default=None, description="a payment to a credit card only"
    )


@router.get("/amount-form", dependencies=[disclose(Emits(amount=("values.amount",)))])
@live(SCHEDULES, LEDGER)
def amount_form(
    token: ReadToken,
    session: DbSession,
    counterparty_account: Annotated[
        str | None, Query(description="a transfer's other account, id or path; none = a bill")
    ] = None,
    schedule_id: Annotated[
        uuid.UUID | None, Query(description="the schedule being edited: its values are the start")
    ] = None,
) -> AmountForm:
    """The amount fields of a scheduled-transaction form (read scope): the
    choices a bill, a transfer or a payment to a credit card offers, the
    fields each shows with their labels, and the values to start from. Read it
    when the form opens and when the other account changes; it carries every
    branch, so changing a choice needs no request."""
    try:
        answer = schedule_form.amount_form(
            session, counterparty_ref=counterparty_account, schedule_id=schedule_id
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    return AmountForm(**answer)


def _detail(session: Session, schedule: Schedule) -> ScheduleDetail:
    base = _outs(session, [schedule])[0]
    live, matched = (
        [
            InstanceOut(**{**row, "tags": TagBrief.many(row["tags"])})
            for row in service.list_instances(session, schedule, matched=matched)
        ]
        for matched in (False, True)
    )
    return ScheduleDetail(**base.model_dump(), instances=live, matched_instances=matched)


@router.get(
    "/{schedule_id}",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=(
                    "name",
                    "memo",
                    "lines[].memo",
                    "payee_match_texts[].text",
                    "instances[].change_note",
                    "matched_instances[].change_note",
                    "instances[].certainty.amount.note",
                    "instances[].certainty.date.note",
                    "matched_instances[].certainty.amount.note",
                    "matched_instances[].certainty.date.note",
                ),
                amount=(
                    "amount",
                    "next_amount",
                    "next_amount_source",
                    "lines[].amount",
                    "instances[].amount",
                    "matched_instances[].amount",
                    "history.amount.min",
                    "history.amount.max",
                    "instances[].change_note",
                    "matched_instances[].change_note",
                    "instances[].certainty.amount.value",
                    "instances[].certainty.amount.evidence_value",
                    "instances[].certainty.amount_source",
                    "instances[].certainty.original.amount",
                    "instances[].certainty.actual.amount",
                    "instances[].certainty.actual.variance.amount",
                    "matched_instances[].certainty.amount.value",
                    "matched_instances[].certainty.amount.evidence_value",
                    "matched_instances[].certainty.amount_source",
                    "matched_instances[].certainty.original.amount",
                    "matched_instances[].certainty.actual.amount",
                    "matched_instances[].certainty.actual.variance.amount",
                ),
                balance=(
                    "instances[].statement_balance",
                    "matched_instances[].statement_balance",
                    "instances[].minimum_due",
                    "matched_instances[].minimum_due",
                ),
            )
        )
    ],
)
@live(SCHEDULES, LEDGER)
def get_schedule(schedule_id: uuid.UUID, token: ReadToken, session: DbSession) -> ScheduleRead:
    """The rule plus its live instances (oldest first; overdue flagged)."""
    try:
        schedule = service.get_schedule(session, schedule_id)
    except LedgerError as exc:
        raise _handle(exc) from exc
    return ScheduleRead(
        **_detail(session, schedule).model_dump(),
        history=ScheduleHistory.model_validate(service.payment_history(session, schedule)),
    )


@router.patch("/{schedule_id}")
def update_schedule(
    schedule_id: uuid.UUID, body: ScheduleUpdate, token: WriteToken, session: DbSession
) -> ScheduleDetail | SuggestionRef:
    """Edit the rule. Live un-pinned instances follow (slots the new rule no
    longer produces are voided and released, amounts re-estimated, missing
    slots materialized); pinned instances keep their amounts and dates. A new
    `payee` or `memo` relabels every live instance — pinned ones too — whose
    description or payee still equals the old one; labels you changed stay.
    `lines` (or `lines_from`) replaces the split lines, `[]` clears them.
    Send `propose=true` and an optional `note` to offer the edit in Needs attention."""
    from purser import schedule_changes

    try:
        current = service.get_schedule(session, schedule_id, lock=True)
        lines = _requested_lines(session, str(current.account_id), body)
        updated = schedule_changes.submit(
            session,
            schedule_id=schedule_id,
            token=token,
            propose_only=body.propose is True,
            note=body.note,
            name=body.name,
            rrule=body.rrule,
            dtstart=body.dtstart,
            date_mode=body.date_type,
            amount_type=body.amount_type,
            amount=schedule_lines.amount_for(
                lines, body.amount_type or current.amount_type, body.amount
            ),
            estimate_basis=body.estimate_basis,
            category_path=body.category,
            payee_name=body.payee,
            memo=body.memo,
            autopost_policy=body.autopost_policy,
            timing_varies=body.timing_varies,
            counterparty_account_ref=body.counterparty_account,
            choice=_choice(body, body.amount, lines),
            statement_close_day=body.statement_close_day,
            statement_close_day_set="statement_close_day" in body.model_fields_set,
            payment_amount=body.payment_amount,
            later_estimate=body.later_estimate,
            later_window=body.later_window,
            cycle_set=bool(
                {"payment_amount", "later_estimate", "later_window"} & body.model_fields_set
            ),
            amount_match=body.amount_match,
            within_amount=body.within_amount,
            within_percent=body.within_percent,
            match_days=body.match_days,
            payee_match=body.payee_match,
            payee_match_texts=_bank_texts(body.payee_match_texts),
            add_payee_match_text=body.add_payee_match_text,
            once=body.once is True,
            ends_on=body.ends_on,
            ends_on_set="ends_on" in body.model_fields_set,
            lines=lines,
            on_difference=body.on_difference,
            difference_target=body.difference_target,
            difference_sent="difference_target" in body.model_fields_set,
            tag_list=tags.resolve(session, body.tags) if body.tags is not None else None,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if isinstance(updated, Suggestion):
        return SuggestionRef(
            id=updated.id,
            suggestion_id=updated.id,
            kind="schedule_update",
            source=updated.source,
            headline="Proposed schedule change",
        )
    return _detail(session, updated.schedule)


@router.post("/{schedule_id}/resume")
def resume_schedule(schedule_id: uuid.UUID, token: WriteToken, session: DbSession) -> ScheduleOut:
    """paused -> active; materializes immediately."""
    try:
        schedule = service.resume_schedule(session, schedule_id=schedule_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _outs(session, [schedule])[0]


@router.post("/{schedule_id}/pause")
def pause_schedule(schedule_id: uuid.UUID, token: WriteToken, session: DbSession) -> ScheduleOut:
    """Stop expecting: live un-pinned instances are voided and their slots
    released; resume brings them back."""
    try:
        schedule = service.pause_schedule(session, schedule_id=schedule_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _outs(session, [schedule])[0]


@router.post("/{schedule_id}/end")
def end_schedule(schedule_id: uuid.UUID, token: WriteToken, session: DbSession) -> ScheduleOut:
    """Terminal: no more instances, history kept."""
    try:
        schedule = service.end_schedule(session, schedule_id=schedule_id, token=token)
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _outs(session, [schedule])[0]


@router.post("/materialize")
def materialize(token: WriteToken, session: DbSession) -> dict[str, int]:
    """Materialize expected instances for all active schedules (idempotent)."""
    stats = service.materialize_all(session)
    session.commit()
    return stats


class DetectResult(BaseModel):
    suggestions: list[SuggestionRef]
    created: int
    refreshed: int


@router.post("/detect")
def detect(token: WriteToken, session: DbSession) -> DetectResult:
    """Scan import history for recurring payees and land the patterns in the
    suggestions inbox (#233); re-running refreshes open rows and never
    re-proposes what was rejected. Nothing activates here."""
    before = {
        r.id
        for r in suggestions_service.list_suggestions(
            session, status="all", kind=suggestions_service.KIND_SCHEDULE, limit=25
        )
    }
    touched = service.detect_schedules(session, actor_token_id=token.id)
    session.commit()
    created = sum(1 for r in touched if r.id not in before)
    names = suggestions_service.AccountNames(session)
    return DetectResult(
        suggestions=[_suggestion_ref(r, names) for r in touched],
        created=created,
        refreshed=len(touched) - created,
    )


class StatementBalanceIn(BaseModel):
    """A card statement balance for the payment it is due on (decision 80).
    Address the payment instance by `transaction_id`, or by the card
    (`account`) plus the statement's `due_date`."""

    statement_balance: PlainDecimal = Field(
        decimal_places=4,
        max_digits=20,
        description="as the statement prints it: the amount owed, positive",
    )
    statement_date: date_value_type | None = Field(
        default=None,
        description="the statement's closing date (today or earlier); checked against the "
        "card's statement_close_day",
    )
    minimum_due: PlainDecimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description="the statement's minimum payment: a schedule that pays the minimum takes it",
    )
    transaction_id: uuid.UUID | None = Field(
        default=None, description="the payment instance (exclusive with account + due_date)"
    )
    account: str | None = Field(default=None, description="the credit card, id or path")
    due_date: date_value_type | None = Field(
        default=None,
        description=(
            "the statement's payment due date: the card's live payment instance nearest it, "
            f"within {service.STATEMENT_DUE_WINDOW_DAYS} days, takes the balance"
        ),
    )


class StatementBalanceOut(InstanceOut):
    schedule_id: uuid.UUID
    previous_amount: PlainDecimal = Field(
        description="the schedule account's leg before the statement was recorded"
    )
    close_day_hint: str | None = Field(
        default=None,
        description="set when the statement_date disagrees with the card's statement_close_day: "
        "what to set it to. Nothing is changed for you",
    )


@router.post("/statement-balance")
def record_statement_balance(
    body: StatementBalanceIn, token: WriteToken, session: DbSession
) -> StatementBalanceOut:
    """Record a credit card's statement balance against the payment it is due
    on. The payment instance takes the statement balance (both legs move, the
    card's leg = the balance), is pinned so the current-balance estimate no
    longer moves it, and reports `basis: statement`; the statement, its
    closing date and who recorded it stay on the instance. Recording again
    replaces it; resetting the instance removes it. Credit cards only — a
    loan payment is an ordinary override (`PATCH /transactions/{id}`)."""
    try:
        transaction_id = (
            transaction_identity.resolve(session, body.transaction_id, role="occurrence")
            if body.transaction_id is not None
            else None
        )
        recorded = service.record_statement_balance(
            session,
            token=token,
            statement_balance=body.statement_balance,
            statement_date=body.statement_date,
            transaction_id=transaction_id,
            account_ref=body.account,
            due_date=body.due_date,
            minimum_due=body.minimum_due,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    (row,) = [
        r
        for r in service.list_instances(session, recorded.schedule)
        if r["transaction_id"] == recorded.tx.id
    ]
    return StatementBalanceOut(
        **row,
        schedule_id=recorded.schedule.id,
        previous_amount=recorded.previous_amount,
        close_day_hint=recorded.close_day_hint,
    )


@forecast_router.get(
    "",
    responses={503: {"description": "The forecast is updating after a bank sync."}},
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=(
                    "days[].events[].label",
                    "days[].events[].certainty.amount.note",
                    "days[].events[].certainty.date.note",
                    "schedules_ending[].name",
                ),
                amount=(
                    "days[].events[].amount",
                    "days[].events[].certainty.amount.value",
                    "days[].events[].certainty.amount.evidence_value",
                    "days[].events[].certainty.amount_source",
                    "days[].events[].certainty.original.amount",
                    "days[].events[].certainty.actual.amount",
                    "days[].events[].certainty.actual.variance.amount",
                ),
            )
        )
    ],
)
@live(*FINANCE)
def forecast(
    token: ReadToken,
    session: DbSession,
    account: Annotated[str, Query(description="account id or path")],
    days: Annotated[int, Query(ge=1, le=service.FORECAST_MAX_DAYS)] = 30,
) -> ForecastOut:
    """Deterministic daily balance projection with annotated events —
    'checking goes negative on the 19th' is answerable in this one call.
    Instances beyond the materialized horizon are expanded from the rules
    (`projected`), so `days` is honoured up to 365; `coverage` says what the
    line is made of. Every event names its `basis`, and an estimated one
    counts at its estimate."""
    try:
        start_forecast_snapshot(session)
        result = service.forecast_account(session, account_ref=account, horizon_days=days)
    except ForecastUpdating as exc:
        raise HTTPException(
            503,
            {"code": "forecast_updating", "message": str(exc)},
            headers={"Retry-After": "2"},
        ) from exc
    except LedgerError as exc:
        raise _handle(exc) from exc
    fc = result["forecast"]
    return ForecastOut(
        account_id=result["account_id"],
        account_path=result["account_path"],
        start_balance=fc.start_balance,
        min_balance=fc.min_balance,
        first_shortfall=fc.first_shortfall,
        coverage=ForecastCoverage(**result["coverage"]),
        days=[
            ForecastDayOut(
                date=d.date,
                balance=d.balance,
                events=[forecast_event_out(e) for e in d.events],
            )
            for d in fc.days
        ],
        schedules_ending=[ScheduleEndingOut.model_validate(e) for e in result["schedules_ending"]],
        opening_shortfall=fc.opening_shortfall,
    )


@router.get(
    "/instances/{transaction_id}/certainty",
    dependencies=[
        disclose(
            Emits(
                description=("amount.note", "date.note"),
                amount=(
                    "amount.value",
                    "amount.evidence_value",
                    "amount_source",
                    "original.amount",
                    "actual.amount",
                    "actual.variance.amount",
                    "amount.note",
                    "date.note",
                ),
            )
        )
    ],
)
@live(SCHEDULES, LEDGER)
def get_occurrence_certainty(
    transaction_id: uuid.UUID, token: ReadToken, session: DbSession
) -> occurrences.CertaintyOut:
    """Original estimate, current independent evidence and linked actual; no writes."""
    from purser import ledger

    try:
        return occurrences.CertaintyOut(
            **occurrences.describe(
                session,
                ledger.get_transaction(
                    session,
                    transaction_identity.resolve(session, transaction_id, role="occurrence"),
                ),
                history=True,
            )
        )
    except LedgerError as exc:
        raise _handle(exc) from exc


@router.patch("/instances/{transaction_id}/certainty")
def update_occurrence_certainty(
    transaction_id: uuid.UUID,
    body: occurrences.CertaintyUpdate,
    token: WriteToken,
    session: DbSession,
) -> occurrences.CertaintyOut:
    """Update only the supplied dimensions on one occurrence, never post it.
    `clear` returns a dimension's certainty to the rule's without moving its value."""
    try:
        result = occurrences.update(
            session,
            tx_id=transaction_identity.resolve(session, transaction_id, role="occurrence"),
            change=body,
            token=token,
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return occurrences.CertaintyOut(**result)


@router.get(
    "/{schedule_id}/occurrences/{occurrence_date}/certainty",
    dependencies=[
        disclose(
            Emits(
                description=("amount.note", "date.note"),
                amount=(
                    "amount.value",
                    "amount.evidence_value",
                    "amount_source",
                    "original.amount",
                    "actual.amount",
                    "actual.variance.amount",
                    "amount.note",
                    "date.note",
                ),
            )
        )
    ],
)
@live(SCHEDULES, LEDGER)
def get_slot_certainty(
    schedule_id: uuid.UUID,
    occurrence_date: date_value_type,
    token: ReadToken,
    session: DbSession,
) -> occurrences.CertaintyOut:
    """One rule slot's certainty, with or without an instance (#518). A
    materialized slot reads its instance (`slot.transaction_id`); a projected
    slot (today .. 365 days) reads its slot evidence over the rule's states,
    with its first retained projection when previously annotated. No writes."""
    try:
        return occurrences.CertaintyOut(
            **occurrences.describe_slot(
                session, schedule_id=schedule_id, slot=occurrence_date, history=True
            )
        )
    except LedgerError as exc:
        raise _handle(exc) from exc


@router.patch("/{schedule_id}/occurrences/{occurrence_date}/certainty")
def update_slot_certainty(
    schedule_id: uuid.UUID,
    occurrence_date: date_value_type,
    body: occurrences.CertaintyUpdate,
    token: WriteToken,
    session: DbSession,
) -> occurrences.CertaintyOut:
    """Set or clear amount/date evidence on one rule slot (#518). A projected
    slot keeps the rule's amount and date (a `value` must equal them), moves
    no cash and creates no transaction; its evidence moves onto the instance
    when the slot materializes. This address is metadata-only even after
    materialization; numeric edits use the transaction endpoint. Other slots are
    untouched. Audited `schedule.slot_certainty_update`."""
    try:
        result = occurrences.update_slot(
            session, schedule_id=schedule_id, slot=occurrence_date, change=body, token=token
        )
    except LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return occurrences.CertaintyOut(**result)
