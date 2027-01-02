"""A schedule's matching criteria against real bank transactions (DESIGN
§6.1, #1622): the preview beside the form, and whether the bank's text agreed
when a person matched by hand. The test itself is ``core.criteria``; both
only read."""

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal
from enum import IntEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from purser import amount_choice, clock, matching, schedule_timing
from purser import ledger as ledger_service
from purser import schedules as schedules_service
from purser import suggestions as suggestions_service
from purser.core import criteria as core_criteria
from purser.core import cycles as core_cycles
from purser.core import forecasting as core_forecasting
from purser.core import ledger as core
from purser.core import matching as core_matching
from purser.db import id_in
from purser.ledger import LedgerError
from purser.ledger.errors import refuse_out_of_range
from purser.models import Account, Match, Posting, Schedule, Suggestion, Transaction

PREVIEW_DAYS = 180
# Read newest first, so a busy account costs no more than this many rows.
PREVIEW_SCAN = 500
PREVIEW_ROWS = 50


@dataclass(frozen=True)
class BankWords:
    """What the bank wrote on a transaction: its payee and description."""

    payee: str | None
    description: str | None


def _words(row: Transaction, *, payee: bool = True) -> BankWords:
    return BankWords(
        payee=row.payee.name if payee and row.payee is not None else None,
        description=row.description or None,
    )


class SearchPayeeAgreement(IntEnum):
    NONE = 0
    PARTIAL = 1
    FULL = 2


def search_payee_agreement(
    rule: core_matching.PayeeRule | None,
    payee: str | None,
    side: core_matching.TransferSide | None,
    row: Transaction,
    *,
    linked: bool | None,
) -> SearchPayeeAgreement:
    """Payee agreement for Find transaction. The schedule's bank text rule
    gives full agreement. A distinctive part is the first normalized word
    of both payee names, if it is the same word and consists of at least five
    letters. That partial agreement affects order only."""
    words = _words(row)
    if core_criteria.bank_text_agrees(
        rule, payee, side, row_payee=words.payee, description=words.description, linked=linked
    ):
        return SearchPayeeAgreement.FULL
    first_word = core.normalize_payee(payee or "").partition(" ")[0]
    if (
        len(first_word) >= 5
        and first_word.isalpha()
        and first_word == core.normalize_payee(words.payee or "").partition(" ")[0]
    ):
        return SearchPayeeAgreement.PARTIAL
    return SearchPayeeAgreement.NONE


def bank_words(
    session: Session,
    rows: Collection[Transaction],
    sent: Mapping[uuid.UUID, Sequence[Transaction]],
) -> dict[uuid.UUID, list[BankWords]]:
    """The bank's own text for each row, read as the matcher reads it: a
    linked transfer has one per row the bank sent for it (``sent``, from
    ``matching.bank_text_rows``), any other row one. A row that a match
    already gave its schedule's payee is read as the bank sent it."""
    matched = {
        row_id: match.posted_id
        for row_id, matches in matching._live_matches_on_lineage(session, rows).items()
        for match in matches
        if match.state == "confirmed"
    }
    by_id = {row.id: row for row in rows}
    earlier = [posted_id for posted_id in matched.values() if posted_id not in by_id]
    if earlier:
        by_id |= {
            row.id: row
            for row in session.scalars(
                select(Transaction)
                .options(selectinload(Transaction.payee))
                .where(id_in(Transaction.id, earlier))
            )
        }

    def own_words(row: Transaction) -> BankWords:
        source = by_id[matched.get(row.id, row.id)]
        # A match corrects a posted row, whose original keeps the bank's
        # payee, but renames a pending one in place: only its description is
        # still the bank's.
        renamed = row.id in matched and source.status == "pending" and bool(source.description)
        return _words(source, payee=not renamed)

    return {
        row.id: [
            own_words(row) if text.id == row.id else _words(text)
            for text in sent.get(row.id) or [row]
        ]
        for row in rows
    }


# ---------------------------------------------------------------------------
# "Also match this bank text next time."


def offered_text(text: str) -> str | None:
    """The part of a bank's text worth looking for next time (decision 397):
    its first run of words without a digit, since bank text leads with the
    merchant and numbers change from one payment to the next."""
    found = ""
    for word in text.split():
        longer = f"{found} {word}".strip()
        if not any(ch.isdigit() for ch in word):
            if len(longer) > schedules_service.PAYEE_MATCH_TEXT_MAX:
                break
            found = longer
        elif found:
            break
    return found if core.normalize_payee(found) else None


def _transfer_side(
    session: Session, schedule: Schedule, posted: Transaction
) -> tuple[core_matching.TransferSide | None, bool | None]:
    """The side of a transfer schedule a bank transaction is on, and whether
    it is already linked: a match takes only a transfer between the same two
    accounts. (None, None) for a bill or income."""
    if schedule.counterparty_account_id is None:
        return None, None
    legs = matching._real_legs(posted)
    if len(legs) != 1:
        return None, True
    (leg,) = legs
    at_far_end = leg.account_id == schedule.counterparty_account_id
    other = session.get(
        Account, schedule.account_id if at_far_end else schedule.counterparty_account_id
    )
    name = other.name if other is not None else ""
    return core_matching.TransferSide(name, receiving=Decimal(leg.amount) > 0), None


def text_outcome(
    session: Session, *, expected_id: uuid.UUID, posted_id: uuid.UUID
) -> dict[str, Any] | None:
    """Whether the bank's text agreed with the schedule of a pair a person is
    about to match, and the text to offer when it did not. Read before the
    match, which gives the bank transaction the schedule's payee. None when
    no schedule made the entry, or either row is gone."""
    expected = session.get(Transaction, expected_id)
    posted = session.get(Transaction, posted_id)
    if expected is None or posted is None or expected.schedule_id is None:
        return None
    schedule = session.get(Schedule, expected.schedule_id)
    if schedule is None:
        return None
    rule = matching.schedule_payee_rule(schedule)
    payee = schedules_service.schedule_payee(schedule)
    side, linked = _transfer_side(session, schedule, posted)
    texts = bank_words(session, [posted], matching.bank_text_rows(session, [posted]))[posted.id]
    accepted = any(
        core_criteria.bank_text_agrees(
            rule, payee, side, row_payee=t.payee, description=t.description, linked=linked
        )
        for t in texts
    )
    offer = None
    if not accepted and schedules_service.goes_on_after(session, schedule, expected.id):
        words = (t.description or t.payee for t in texts)
        offer = next((found for w in words if w and (found := offered_text(w))), None)
        if offer is not None and not schedules_service.takes_another_text(schedule):
            offer = None
    return {"schedule_id": schedule.id, "accepted": accepted, "offer": offer}


def proposal_text_outcome(session: Session, match_id: uuid.UUID) -> dict[str, Any] | None:
    """``text_outcome`` for a proposal about to be confirmed."""
    match = session.get(Match, match_id)
    if match is None:
        return None
    return text_outcome(session, expected_id=match.expected_id, posted_id=match.posted_id)


def card_text_outcome(session: Session, suggestion_id: uuid.UUID) -> dict[str, Any] | None:
    """``text_outcome`` for a suggested match about to be accepted, None for
    every other card."""
    card = session.get(Suggestion, suggestion_id)
    if card is None or card.kind != suggestions_service.KIND_MATCH:
        return None
    draft = suggestions_service.MatchDraft.model_validate(card.draft)
    return text_outcome(session, expected_id=draft.expected_id, posted_id=draft.posted_id)


# ---------------------------------------------------------------------------
# The preview


@dataclass(frozen=True)
class Form:
    """The values of a scheduled-transaction form, saved or not."""

    account: str
    rrule: str | None = None
    once: bool = False
    dtstart: date_type | None = None
    ends_on: date_type | None = None
    payee: str | None = None
    memo: str | None = None
    counterparty_account: str | None = None
    amount_type: str = "fixed"
    amount: Decimal | None = None
    estimate_basis: str | None = None
    payment_amount: str | None = None
    later_estimate: str | None = None
    later_window: int | None = None
    # The amount as a person chooses it, in place of the settings above.
    choice: amount_choice.Request | None = None
    statement_close_day: int | None = None
    statement_close_day_set: bool = False
    amount_match: str | None = None
    within_amount: Decimal | None = None
    within_percent: Decimal | None = None
    match_days: int | None = None
    timing_varies: bool = False
    payee_match: str = "automatic"
    payee_match_texts: Sequence[core_matching.BankText] = ()
    schedule_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Resolved:
    """A form's accounts, repeat rule and first date, checked as a save would."""

    account: Account
    other: Account | None
    saved: Schedule | None
    rrule: str
    dtstart: date_type

    @property
    def close_day(self) -> int | None:
        return self.other.statement_close_day if self.other is not None else None


def resolve(session: Session, form: Form) -> Resolved:
    account = ledger_service.resolve_account(session, form.account)
    if account.is_virtual:
        raise LedgerError("schedules attach to real accounts")
    saved = (
        schedules_service.get_schedule(session, form.schedule_id)
        if form.schedule_id is not None
        else None
    )
    refuse_out_of_range(form.dtstart, "dtstart")
    refuse_out_of_range(form.ends_on, "ends_on")
    if form.once and form.dtstart is None:
        raise LedgerError("once=true needs dtstart, the day it happens")
    dtstart = form.dtstart or clock.ledger_today()
    rrule = schedules_service._cadence_rule(
        form.rrule,
        once=form.once,
        ends_on=form.ends_on,
        ends_on_set=form.ends_on is not None,
        dtstart=dtstart,
    )
    if rrule is None:
        raise LedgerError("send rrule, or once=true for a one-time schedule")
    schedules_service._validate_rule(rrule, dtstart)
    other = schedules_service._resolve_counterparty(session, account, form.counterparty_account)
    return Resolved(account, other, saved, rrule, dtstart)


def close_day_of(form: Form, at: Resolved) -> int | None:
    """The card's closing day as the form would save it."""
    return form.statement_close_day if form.statement_close_day_set else at.close_day


def unsaved(form: Form, at: Resolved) -> Schedule:
    """The schedule the form would save, never added to the session: the
    estimator reads a schedule's fields and its matched history, which it
    finds by id. Raises ``AmountMissing`` while a needed amount is not typed."""
    saved = amount_choice.Settings.of(at.saved) if at.saved is not None else None
    if form.choice is not None:
        settings = amount_choice.edited(saved, form.choice, kind=amount_choice.kind_of(at.other))
        if form.choice == amount_choice.Request() and form.amount is not None:
            settings = replace(settings, amount=form.amount)  # alone, it is stored as sent
    else:
        if form.amount is None and (
            form.amount_type == "fixed"
            or form.payment_amount == amount_choice.OLD_PAYMENT_FIXED
            or form.later_estimate == core_cycles.LATER_FIXED
        ):
            raise amount_choice.AmountMissing("a fixed amount needs an amount")
        settings = schedules_service.settings_by_old_names(
            counterparty=at.other,
            close_day=close_day_of(form, at),
            saved=saved,
            amount_type=form.amount_type,
            amount=form.amount,
            estimate_basis=form.estimate_basis,
            payment_amount=form.payment_amount,
            later_estimate=form.later_estimate,
            later_window=form.later_window,
        )
    schedule = Schedule(
        id=form.schedule_id or uuid.uuid4(),
        account_id=at.account.id,
        counterparty_account_id=at.other.id if at.other is not None else None,
        rrule=at.rrule,
        dtstart=at.dtstart,
        timing_varies=form.timing_varies,
    )
    settings.put(schedule)
    return schedule


def _expected(
    session: Session, form: Form, at: Resolved
) -> tuple[schedules_service.ScheduleEstimate | None, str]:
    """What the form's next occurrence would be, by the estimator the
    schedule uses, and its amount option. None while there is no amount to
    compare: none typed, or an estimate with no history and no fallback."""
    try:
        schedule = unsaved(form, at)
    except amount_choice.AmountMissing:
        if form.choice is None:
            kind = schedules_service.default_amount_match(form.amount_type, form.payment_amount)
        else:
            typed = form.choice.estimate_from is not None
            kind = schedules_service.DEFAULT_AMOUNT_MATCH["estimated" if typed else "fixed"]
        return None, form.amount_match or kind
    estimate = schedules_service.schedule_estimate(session, schedule, close_day_of(form, at))
    option = form.amount_match or schedules_service.default_amount_match(
        schedule.amount_type, schedule.payment_amount
    )
    return (estimate if estimate.amount != 0 else None), option


def _payee(form: Form) -> str | None:
    """What "Looks like the payee" compares: the payee, else the memo, as the
    saved schedule would (``schedules.schedule_payee``). Only a transfer has
    none; any other form with neither typed agrees with no text yet."""
    payee = (form.payee or "").strip()
    if form.counterparty_account is not None:
        return payee or None
    return payee or (form.memo or "").strip()


def _criteria(form: Form, option: str, other: Account | None) -> core_criteria.Criteria:
    """The form's criteria as they stand while it is being filled in: a blank
    text agrees with nothing, and "give or take" with nothing typed takes the
    amount alone."""
    if form.payee_match not in core_matching.PAYEE_MATCH_MODES:
        raise LedgerError("payee_match must be automatic | equals | contains")
    within = option == "within"
    if within and form.within_amount is None and form.within_percent is None:
        within, option = False, "exact"
    days = form.match_days if form.match_days is not None else schedules_service.MATCH_DAYS_DEFAULT
    fields = schedules_service._validate_amount_match(
        option,
        form.within_amount if within else None,
        form.within_percent if within else None,
        days,
    )
    return core_criteria.Criteria(
        rule=None
        if form.payee_match == "automatic"
        else core_matching.PayeeRule(form.payee_match, tuple(form.payee_match_texts)),
        payee=_payee(form),
        other_account=other.name if other is not None else None,
        amount=core_matching.AmountMatch(
            mode=fields.mode, amount=fields.amount, percent=fields.percent, days=fields.days
        ),
    )


def _recent(
    session: Session, account: Account, since: date_type
) -> tuple[list[Transaction], dict[uuid.UUID, list[Transaction]]]:
    """The account's newest bank transactions, as they stand now, and the
    rows the bank sent for those that are a linked transfer."""
    rows = session.scalars(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            Transaction.status.in_(matching.MATCHABLE_STATUSES),
            Transaction.superseded_by.is_(None),
            matching.bank_line_head_clause(),
            Transaction.date >= since,
            Transaction.id.in_(
                select(Posting.transaction_id).where(Posting.account_id == account.id)
            ),
        )
        .order_by(Transaction.date.desc(), Transaction.id)
        .limit(PREVIEW_SCAN)
    ).all()
    sent = matching.bank_text_rows(session, rows)
    rooted = matching.bank_line_ids(session, [row for row in rows if row.id not in sent])
    return [row for row in rows if row.id in sent or row.id in rooted], sent


def preview(session: Session, form: Form) -> dict[str, Any]:
    """The account's recent bank transactions, each held to the form's three
    criteria. A transaction is compared with the due date nearest to it, on
    the rule as if it had always run (``core.forecasting.pattern_dates``), and with
    the one amount the next occurrence would have."""
    at = resolve(session, form)
    account, other, saved, rrule, dtstart = at.account, at.other, at.saved, at.rrule, at.dtstart
    if saved is not None:
        payee = schedules_service.original_payee_input(saved.payee, form.payee)
        if payee != form.payee:
            form = replace(form, payee=payee)
    today = clock.ledger_today()
    estimate, option = _expected(session, form, at)
    wanted = _criteria(form, option, other)
    expected = estimate.amount if estimate is not None else None

    since = today - timedelta(days=PREVIEW_DAYS)
    margin = timedelta(
        days=schedule_timing.MAX_DAYS if form.timing_varies else schedules_service.MATCH_DAYS_MAX
    )
    slots = core_forecasting.pattern_dates(
        rrule, dtstart=dtstart, start=since - margin, end=today + margin
    )
    timing_window = None
    windows: dict[date_type, schedule_timing.Window] = {}
    if form.timing_varies:
        history_since = since - margin * 3
        timeline = (
            schedule_timing.load(
                session,
                [Schedule(id=saved.id, rrule=rrule, dtstart=dtstart)],
                history_since=history_since,
            )[saved.id]
            if saved is not None
            else schedule_timing.Timeline(rrule, dtstart, {}, {})
        )
        effective = timeline.dates(history_since, today + margin * 3)
        # Keep the historical comparison for a draft beginning after the bank rows.
        effective.update({slot: slot for slot in slots if slot < dtstart})
        slots = sorted(set(effective.values()))
        windows = {due: schedule_timing.window(rrule, due, slots) for due in slots}
        next_due = (
            saved.next_due
            if saved is not None and saved.rrule == rrule and saved.dtstart == dtstart
            else timeline.next_free(today)
        )
        if next_due is not None:
            timing_window = timeline.for_date(next_due)
    rows, sent = _recent(session, account, since)
    texts = bank_words(session, rows, sent)
    judged: list[tuple[dict[str, Any], core_matching.Agreement]] = []
    for row in rows:
        leg = matching._perspective_leg(row, account.id)
        if leg is None:
            continue
        linked = None
        if other is not None and len(legs := matching._real_legs(row)) > 1:
            linked = other.id in {p.account_id for p in legs}
        due = min(
            slots,
            key=lambda slot: (
                abs((slot - row.date).days),
                slot.toordinal() if not windows else -slot.toordinal(),
            ),
            default=None,
        )
        verdicts = [
            (
                words,
                core_criteria.check(
                    wanted,
                    expected_amount=expected,
                    due=due,
                    date_agrees=windows[due].includes(row.date) if due in windows else None,
                    row=core_criteria.BankRow(
                        words.payee, words.description, Decimal(leg.amount), row.date, linked
                    ),
                ),
            )
            for words in texts[row.id]
        ]
        words, agreement = next((v for v in verdicts if v[1].bank_text), verdicts[0])
        judged.append(
            (
                {
                    "transaction_id": row.id,
                    "date": row.date,
                    "payee": words.payee,
                    "description": words.description,
                    "amount": Decimal(leg.amount),
                    "bank_text_agrees": agreement.bank_text,
                    "amount_agrees": agreement.amount,
                    "date_agrees": agreement.date,
                    "matches": agreement.matches,
                },
                agreement,
            )
        )
    # The list is short: a match, then a transaction with the bank's text, is
    # kept before a newer one that has neither.
    order = sorted(
        range(len(judged)),
        key=lambda i: (not judged[i][1].matches, not judged[i][1].bank_text, i),
    )
    span = core_criteria.amount_range(wanted.amount, expected) if expected is not None else None
    return {
        "timing_window": asdict(timing_window) if timing_window is not None else None,
        "rows": [judged[i][0] for i in sorted(order[:PREVIEW_ROWS])],
        "scanned": len(judged),
        "matched": sum(agreement.matches for _, agreement in judged),
        "expected_amount": expected,
        "expected_basis": estimate.basis if estimate is not None else None,
        "amount_low": span[0] if span is not None else None,
        "amount_high": span[1] if span is not None else None,
        # What "automatic" looks for on a transfer that has no payee.
        "transfer_text": {
            "account_name": other.name,
            "transfer_words": (expected or form.amount or Decimal(0)) > 0,
        }
        if other is not None and wanted.payee is None
        else None,
    }
