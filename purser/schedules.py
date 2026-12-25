"""Schedules service: bills as first-class objects (DESIGN §6).

Bill sources: manual, detected-from-history (confirmation required, never
auto-activated), agent-written via MCP (``propose=True`` -> a suggestion, #436).

The schedule is the durable *rule*; its *instances* are ``expected``
transactions materialized on a rolling horizon and consumed by the matcher
and the forecaster (decision 55). Instances are the thing users edit — skip
this month, override the amount, "it landed two days early" — so the rule
never mutates them behind the user's back: a token-bearing override (amount,
date, category) pins the instance (``schedule_pinned_at``), and pinned
instances are exempt from estimate refresh and from rule-change/pause
resyncs. Labels are different (decision 79): a description or payee edit
does not pin, and renaming the rule relabels every live instance — pinned
ones too — whose label still equals the old name. ``reset_instance`` hands a
pinned instance back to the rule.

Slot bookkeeping: an instance fills the rule slot ``occurrence_date``.
Materialization is idempotent on (schedule_id, occurrence_date) regardless
of status, so a user skip (void) keeps the slot occupied — the bill does not
come back — while a resync (rule edit, pause, end) voids the instance AND
releases its slot (``occurrence_date = NULL``) so a later rule can fill it
again.
"""

import itertools
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from datetime import date as date_type
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session, aliased, selectinload

from purser import (
    appsettings,
    audit,
    balances,
    clock,
    crypto,
    due_entries,
    events,
    memos,
    occurrences,
    schedule_lines,
    voids,
)
from purser import cycles as cycles_service
from purser import ledger as ledger_service
from purser import networth as networth_service
from purser.admin import security
from purser.core import cycles as core_cycles
from purser.core import forecasting as core_forecasting
from purser.core import ledger as core
from purser.core import matching as core_matching
from purser.core import recurrence as core_recurrence
from purser.ledger import LedgerError, NotFoundError
from purser.ledger.errors import refuse_out_of_range
from purser.models import (
    Account,
    ApiToken,
    InstanceStatement,
    Match,
    Payee,
    Posting,
    Schedule,
    ScheduleLine,
    Suggestion,
    Transaction,
)

MATERIALIZE_HORIZON_DAYS = 60
DETECTION_LOOKBACK_DAYS = 400
NEXT_DUE_LOOKAHEAD_DAYS = 366

AMOUNT_TYPES = ("fixed", "estimated")
ESTIMATE_BASES = tuple(b.value for b in core_forecasting.EstimateBasis)
AUTOPOST_POLICIES = ("auto_post", "wait_for_match")
# The amount match's date window can be no wider than the matcher's own
# candidate window (decision 142).
MATCH_DAYS_MAX = core_matching.DATE_WINDOW_DAYS
MATCH_DAYS_DEFAULT = 3
# The percentages the review card offers after a confirm, smallest first: the
# smallest one the schedule's recent differences all fit inside.
AMOUNT_MATCH_OFFER_STEPS = (Decimal(1), Decimal(2), Decimal(5), Decimal(10), Decimal(25))
AMOUNT_MATCH_OFFER_HISTORY = 6
AMOUNT_MATCH_OFFER_MIN_CONFIRMED = 2
# How far a card statement's due date may sit from the payment instance it
# addresses by card (#351): a statement names the cycle's due date, and the
# instance's date is the rule's slot or the user's override.
STATEMENT_DUE_WINDOW_DAYS = 14


def get_schedule(session: Session, schedule_id: uuid.UUID, *, lock: bool = False) -> Schedule:
    schedule = (
        due_entries.lock_schedule(session, schedule_id)
        if lock
        else session.get(Schedule, schedule_id)
    )
    if schedule is None:
        raise NotFoundError(f"schedule {schedule_id} not found")
    return schedule


def _validate_rule(rrule: str, dtstart: date_type) -> list[date_type]:
    """FREQ allowlist + a real expansion (dateutil is the parser); returns the
    upcoming occurrences from today so callers can seed ``next_due``."""
    today = clock.ledger_today()
    try:
        core_forecasting.validate_rrule(rrule)
        return core_forecasting.expand_rrule(
            rrule,
            dtstart=dtstart,
            start=today,
            end=today + timedelta(days=NEXT_DUE_LOOKAHEAD_DAYS),
        )
    except (ValueError, KeyError) as exc:
        raise LedgerError(f"invalid RRULE: {exc}") from exc


def _cadence_rule(
    rrule: str | None,
    *,
    once: bool,
    ends_on: date_type | None,
    ends_on_set: bool,
    dtstart: date_type,
) -> str | None:
    """The rule a request asks for (decision 211): ``once`` is the one-time
    rule (one occurrence, on dtstart); ``ends_on`` sets the rule's UNTIL
    (None removes it) and leaves the rest of the rule, EXDATE and RDATE
    lines included, as written. None: the request leaves the rule alone."""
    if once:
        if rrule is not None:
            raise LedgerError("send rrule or once=true, not both")
        if ends_on is not None:
            raise LedgerError("a one-time schedule has no ends_on")
        return core_forecasting.ONCE_RRULE
    if not ends_on_set or rrule is None:
        return rrule
    if ends_on is not None:
        if core_forecasting.is_once(rrule):
            raise LedgerError("a one-time schedule has no ends_on")
        if ends_on < dtstart:
            raise LedgerError(f"ends_on {ends_on} is before dtstart {dtstart}")
    return core_forecasting.with_until(rrule, ends_on)


def _validate_amount_fields(
    *,
    amount_type: str,
    amount: Decimal | None,
    estimate_basis: str | None,
    has_counterparty: bool = False,
) -> str | None:
    """Cross-field rules shared by create and update; returns the effective
    estimate basis."""
    if amount_type not in AMOUNT_TYPES:
        raise LedgerError("amount_type must be fixed | estimated")
    if amount_type == "fixed":
        if amount is None:
            raise LedgerError("fixed schedules need an amount")
        return None
    basis = estimate_basis or core_forecasting.EstimateBasis.ROLLING_AVG_3.value
    if basis not in ESTIMATE_BASES:
        raise LedgerError(f"estimate_basis must be one of {', '.join(ESTIMATE_BASES)}")
    if basis == core_forecasting.EstimateBasis.COUNTERPARTY_BALANCE.value and not has_counterparty:
        raise LedgerError("estimate_basis=counterparty_balance requires a counterparty account")
    return basis


@dataclass(frozen=True)
class CycleFields:
    """A card-payment schedule's statement-cycle settings (#674, decision
    136), validated: all None = sized by the estimate basis."""

    payment_amount: str | None = None
    later_estimate: str | None = None
    later_window: int | None = None


def _validate_cycle_fields(
    *,
    counterparty: Account | None,
    payment_amount: str | None,
    later_estimate: str | None,
    later_window: int | None,
    amount: Decimal | None,
) -> CycleFields:
    """Cross-field rules for the statement-cycle settings. Setting either
    mode sets both (the other takes its default); they apply to a transfer
    to a credit card only, and take effect once that card has a closing day.
    A fixed payment or a fixed later estimate pays the schedule's amount, so
    it needs one."""
    if payment_amount is None and later_estimate is None and later_window is None:
        return CycleFields()
    if counterparty is None or counterparty.type != "credit_card":
        raise LedgerError(
            "payment_amount and later_estimate size a payment to a credit card: the schedule "
            "must be a transfer whose counterparty is the card"
        )
    payment = payment_amount or core_cycles.PAYMENT_STATEMENT_BALANCE
    later = later_estimate or core_cycles.LATER_STATEMENT_AVERAGE
    if payment not in core_cycles.PAYMENT_AMOUNTS:
        raise LedgerError(f"payment_amount must be one of {', '.join(core_cycles.PAYMENT_AMOUNTS)}")
    if later not in core_cycles.LATER_ESTIMATES:
        raise LedgerError(f"later_estimate must be one of {', '.join(core_cycles.LATER_ESTIMATES)}")
    if later_window is not None and not 1 <= later_window <= core_cycles.MAX_LATER_WINDOW:
        raise LedgerError(f"later_window must be 1..{core_cycles.MAX_LATER_WINDOW} statements")
    if core_cycles.PAYMENT_FIXED in (payment, later) and amount is None:
        raise LedgerError("a fixed payment or a fixed later estimate pays the schedule's amount")
    return CycleFields(
        payment_amount=payment,
        later_estimate=later,
        later_window=later_window
        if later_window is not None and later_window != core_cycles.DEFAULT_LATER_WINDOW
        else None,
    )


def _default_cycle_fields(counterparty: Account | None, amount_type: str) -> CycleFields:
    """A new estimated payment to a card that has a closing day defaults to
    paying the statement balance, with later payments at the average of the
    last six statements (#674). Fixed schedules stay fixed: their amount was
    the user's choice."""
    if (
        amount_type == "estimated"
        and counterparty is not None
        and counterparty.type == "credit_card"
        and counterparty.statement_close_day is not None
    ):
        return CycleFields(
            payment_amount=core_cycles.PAYMENT_STATEMENT_BALANCE,
            later_estimate=core_cycles.LATER_STATEMENT_AVERAGE,
        )
    return CycleFields()


def _resolve_counterparty(
    session: Session, account: Account, counterparty_ref: str | None
) -> Account | None:
    """The other real account of a transfer schedule (#232): real, open,
    distinct, same currency."""
    if counterparty_ref is None:
        return None
    counterparty = ledger_service.resolve_account(session, counterparty_ref)
    if counterparty.is_virtual:
        raise LedgerError(f"{counterparty.path} is a category; a counterparty is a real account")
    if counterparty.id == account.id:
        raise LedgerError("a transfer schedule needs two different accounts")
    if counterparty.closed_at is not None:
        raise LedgerError(f"{counterparty.path} is closed")
    if counterparty.currency.strip() != account.currency.strip():
        raise LedgerError("currency mismatch (v1 has no FX)")
    return counterparty


def _clean(value: str | None) -> str | None:
    """Blank text is no text: ``""`` clears a field on update."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def resolve_labels(
    *,
    name: str | None,
    payee_name: str | None,
    memo: str | None,
    counterparty_name: str | None,
) -> tuple[str, str | None, str | None]:
    """A scheduled transaction's payee and memo, and the label they derive
    (#534): ``(label, payee, memo)``.

    ``name`` is the pre-#534 single field, still accepted from agents. Sent
    without a memo it is split the way migration 0050 split stored rows: a
    transfer's name is its memo; a flat schedule without a payee names its
    payee; one with a different payee keeps the name as its memo. The label
    is the memo, else the payee, else a transfer's counterparty account name
    — a flat schedule needs a payee or a memo."""
    payee_name = _clean(payee_name)
    memo = _clean(memo)
    name = _clean(name)
    is_transfer = counterparty_name is not None
    if name is not None and memo is None:
        if is_transfer:
            memo = name
        elif payee_name is None:
            payee_name = name
        elif core.normalize_payee(name) != core.normalize_payee(payee_name):
            memo = name
    label = memo or payee_name or counterparty_name
    if label is None:
        raise LedgerError("a scheduled transaction needs a payee (or a memo)")
    return label, payee_name, memo


@dataclass(frozen=True)
class AmountMatchFields:
    mode: str = "exact"
    amount: Decimal | None = None
    percent: Decimal | None = None
    days: int = MATCH_DAYS_DEFAULT


def _decimal_places(value: Decimal) -> int:
    exponent = value.normalize().as_tuple().exponent
    return -exponent if isinstance(exponent, int) and exponent < 0 else 0


# The amount option each kind starts at (decision 197): a fixed amount
# settles on its own only at that amount; an estimated one (and a card payment
# sized from its statement) at any amount. One constant, so a change of the
# estimated default is one line.
DEFAULT_AMOUNT_MATCH = {"fixed": "exact", "estimated": "any"}


def amount_kind(amount_type: str, payment_amount: str | None) -> str:
    """``fixed`` or ``estimated`` for the amount option (decision 197): a card
    payment sized from its statement is estimated, whatever its amount type;
    a fixed payment mode pays the schedule's amount."""
    if payment_amount is not None and payment_amount != core_cycles.PAYMENT_FIXED:
        return "estimated"
    return "fixed" if amount_type == "fixed" else "estimated"


def default_amount_match(amount_type: str, payment_amount: str | None) -> str:
    return DEFAULT_AMOUNT_MATCH[amount_kind(amount_type, payment_amount)]


def fixed_amount(schedule: Schedule) -> Decimal | None:
    """The schedule's declared amount when it has one a price can change:
    a fixed amount that no statement cycle sizes."""
    if (
        schedule.amount_type != "fixed"
        or schedule.payment_amount is not None
        or schedule.amount is None
    ):
        return None
    # Quantized as the column stores it, so an amount just set from a request
    # ("-84.00") reads the same as a stored one ("-80.0000").
    return Decimal(schedule.amount).quantize(Decimal("0.0001"))


def posted_amount(schedule: Schedule, tx: Transaction) -> Decimal | None:
    """One bank row's amount from the schedule's account: its leg there, or
    for a transfer settled from the far side the negated counterparty leg
    (as ``matched_actuals`` reads it)."""
    real = [p for p in tx.postings if not p.account.is_virtual]
    own = next((p for p in real if p.account_id == schedule.account_id), None)
    if own is not None:
        return Decimal(own.amount)
    far = next((p for p in real if p.account_id == schedule.counterparty_account_id), None)
    if far is not None:
        return -Decimal(far.amount)
    return Decimal(real[0].amount) if len(real) == 1 else None


def _validate_amount_match(
    mode: str, amount: Decimal | None, percent: Decimal | None, days: int | None
) -> AmountMatchFields:
    """The amount match (decisions 142 and 186): ``exact``, ``within`` with
    an amount and/or a percent of the scheduled amount, or ``any``; dates
    within 0 to 5 days. A tolerance sent with ``exact`` or ``any`` is
    refused rather than dropped, so a caller never believes it set one."""
    if mode not in core_matching.AMOUNT_MATCH_MODES:
        raise LedgerError("amount_match must be exact | within | any")
    if days is None:
        days = MATCH_DAYS_DEFAULT
    if not 0 <= days <= MATCH_DAYS_MAX:
        raise LedgerError(f"match_days must be 0 to {MATCH_DAYS_MAX}")
    if amount is not None and (not amount.is_finite() or amount < 0 or _decimal_places(amount) > 4):
        raise LedgerError("within_amount must be 0 or more, with at most 4 decimal places")
    if percent is not None and not (
        percent.is_finite() and 0 < percent <= 100 and _decimal_places(percent) <= 2
    ):
        raise LedgerError("within_percent must be more than 0 and at most 100 (2 decimals)")
    if mode == "within" and amount is None and percent is None:
        raise LedgerError("amount_match=within needs within_amount or within_percent (or both)")
    if mode != "within" and (amount is not None or percent is not None):
        raise LedgerError("within_amount and within_percent apply only to amount_match=within")
    # Stored as NUMERIC(20,4) / NUMERIC(5,2): quantized here, so what the
    # caller reads back now is what the database will hold.
    return AmountMatchFields(
        mode=mode,
        amount=amount.quantize(Decimal("0.0001")) if amount is not None else None,
        percent=percent.quantize(Decimal("0.01")) if percent is not None else None,
        days=days,
    )


# A schedule's bank texts (#1622): how many, and how long each may be.
PAYEE_MATCH_TEXTS_MAX = 10
PAYEE_MATCH_TEXT_MAX = 200

StoredTexts = list[dict[str, Any]]


def _validate_payee_match(
    mode: str, texts: Sequence[core_matching.BankText] | None
) -> tuple[str, StoredTexts | None]:
    """The bank-text rule (decision 224) as it is stored: ``automatic`` with
    no text, ``equals`` with one, or ``contains`` with a list. A text is kept
    as typed (trimmed) and compared normalized, so one that normalizes to
    nothing (punctuation only) is refused: it could match no row. Texts sent
    with ``automatic``, or ``anywhere`` with ``equals``, are refused rather
    than dropped, as a tolerance is. Two texts that compare alike are kept
    once, the one that also looks inside words."""
    if mode not in core_matching.PAYEE_MATCH_MODES:
        raise LedgerError("payee_match must be automatic | equals | contains")
    if mode == "automatic":
        if texts:
            raise LedgerError("payee_match_texts apply only to payee_match=equals or contains")
        return mode, None
    kept: dict[str, core_matching.BankText] = {}
    for wanted in texts or ():
        text = wanted.text.strip()
        normalized = core.normalize_payee(text)
        if not normalized:
            raise LedgerError("a bank text needs letters or digits")
        if len(text) > PAYEE_MATCH_TEXT_MAX:
            raise LedgerError(f"a bank text is at most {PAYEE_MATCH_TEXT_MAX} characters")
        if wanted.anywhere and mode == "equals":
            raise LedgerError("anywhere applies only to payee_match=contains")
        if (
            wanted.anywhere
            and core_matching.bank_text_size(text) < core_matching.ANYWHERE_MIN_CHARACTERS
        ):
            raise LedgerError(
                "a bank text looked for inside longer words needs at least "
                f"{core_matching.ANYWHERE_MIN_CHARACTERS} letters or digits"
            )
        if normalized not in kept or wanted.anywhere:
            kept[normalized] = core_matching.BankText(text, anywhere=wanted.anywhere)
    if not kept:
        raise LedgerError(
            f"payee_match={mode} needs payee_match_texts: letters or digits of the bank's text"
        )
    if mode == "equals" and len(kept) > 1:
        raise LedgerError("payee_match=equals takes one bank text; contains takes a list")
    if len(kept) > PAYEE_MATCH_TEXTS_MAX:
        raise LedgerError(f"a schedule has at most {PAYEE_MATCH_TEXTS_MAX} bank texts")
    return mode, [{"text": t.text, "anywhere": t.anywhere} for t in kept.values()]


BOTH_TEXT_FIELDS = "send payee_match_texts or payee_match_text, not both"


def _sent_texts(
    texts: Sequence[core_matching.BankText] | None, old_text: str | None
) -> Sequence[core_matching.BankText] | None:
    """A new rule's texts: the list, or the one text a client of the previous
    release sends (decision 312)."""
    if texts is not None and old_text is not None:
        raise LedgerError(BOTH_TEXT_FIELDS)
    if texts is None and _clean(old_text) is not None:
        return [core_matching.BankText(str(old_text))]
    return texts


def _stored_texts(stored: StoredTexts | None) -> list[core_matching.BankText]:
    return [core_matching.BankText(t["text"], anywhere=t["anywhere"]) for t in stored or ()]


def _edited_payee_match(
    schedule: Schedule,
    *,
    mode: str | None,
    texts: Sequence[core_matching.BankText] | None,
    old_text: str | None,
) -> tuple[str, StoredTexts | None]:
    """The rule an edit leaves (see ``update_schedule``). ``old_text`` is the
    one text a client of the previous release sends with every save (decision
    312): unchanged, it leaves the rest of the list alone."""
    current = _stored_texts(schedule.payee_match_texts)
    mode = mode or schedule.payee_match
    if texts is None and old_text is not None and _clean(old_text) is not None:
        if mode == schedule.payee_match and current and current[0].text == old_text.strip():
            texts = current
        else:
            texts = [core_matching.BankText(old_text)]
    elif texts is None and old_text is not None:
        texts = []
    if texts is None:
        texts = [] if mode == "automatic" else current
        if mode == "equals":
            texts = [replace(t, anywhere=False) for t in texts]
    return _validate_payee_match(mode, texts)


def schedule_payee(schedule: Schedule) -> str | None:
    """The payee a schedule's occurrences carry: its own, else, on a flat
    schedule with only a memo, its label. None for a transfer without one."""
    if schedule.payee is not None:
        return str(schedule.payee.name)
    return None if schedule.counterparty_account_id is not None else schedule.name


def takes_another_text(schedule: Schedule) -> bool:
    """Whether the schedule's list has room for one more bank text."""
    return len(schedule.payee_match_texts or ()) < PAYEE_MATCH_TEXTS_MAX


def _with_bank_text(
    session: Session, schedule: Schedule, text: str
) -> tuple[str, StoredTexts | None]:
    """The rule once ``text`` agrees too: the list with it added. A schedule
    that compared its payee keeps that as the first text (a transfer with no
    payee, its other account's name), and one that asked for exactly one text
    keeps that text, now contained."""
    texts = _stored_texts(schedule.payee_match_texts)
    if schedule.payee_match == "automatic":
        looked_for = schedule_payee(schedule)
        if looked_for is None:
            other = session.get(Account, schedule.counterparty_account_id)
            looked_for = other.name if other is not None else None
        if looked_for is not None and core.normalize_payee(looked_for):
            texts = [core_matching.BankText(looked_for)]
    if any(core.normalize_payee(t.text) == core.normalize_payee(text) for t in texts):
        return _validate_payee_match("contains", texts)
    return _validate_payee_match("contains", [*texts, core_matching.BankText(text)])


# The payee rule's preview (decision 224): how far back it reads an account's
# bank rows, and how many distinct payee and description pairs it lists.
PAYEE_PREVIEW_DAYS = 180
PAYEE_PREVIEW_GROUPS = 25


def payee_match_preview(
    session: Session, *, account_ref: str, mode: str, text: str | None
) -> dict[str, Any]:
    """Recent bank descriptions on an account and the payee rule's verdict
    on each (decision 224): the account's bank rows of the last
    ``PAYEE_PREVIEW_DAYS`` days (pending or posted heads of import lineages,
    ``matching.bank_line_head_clause``; a row with neither payee nor
    description, such as a merged transfer, has nothing to show), grouped
    by (payee, description), newest first, at most ``PAYEE_PREVIEW_GROUPS``
    groups. ``matches`` is None when the rule gives no verdict: ``automatic``,
    or no text that normalizes to anything. ``scanned`` counts the rows read
    and ``matched`` those the rule takes, listed or not."""
    from purser import matching  # function-local: matching imports this module

    if mode not in core_matching.PAYEE_MATCH_MODES:
        raise LedgerError("mode must be automatic | equals | contains")
    account = ledger_service.resolve_account(session, account_ref)
    rule = (
        core_matching.PayeeRule(mode, (core_matching.BankText(text or ""),))
        if mode != "automatic" and core.normalize_payee(text or "")
        else None
    )
    since = clock.ledger_today() - timedelta(days=PAYEE_PREVIEW_DAYS)
    rows = matching._import_rooted(
        session,
        list(
            session.execute(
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
            ).scalars()
        ),
    )
    groups: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    scanned = matched = 0
    for row in rows:
        payee = row.payee.name if row.payee is not None else None
        description = row.description or None
        if payee is None and description is None:
            continue
        scanned += 1
        verdict = matching.passes_payee_rule(rule, row) if rule is not None else None
        matched += verdict is True
        group = groups.setdefault(
            (payee, description),
            {
                "payee": payee,
                "description": description,
                "last_date": row.date,
                "count": 0,
                "matches": verdict,
            },
        )
        group["count"] += 1
    return {
        "rows": list(groups.values())[:PAYEE_PREVIEW_GROUPS],
        "scanned": scanned,
        "matched": matched,
    }


def create_schedule(
    session: Session,
    *,
    name: str | None = None,
    account_ref: str,
    rrule: str | None,
    amount_type: str,
    amount: Decimal | None,
    token: ApiToken | None,
    payee_name: str | None = None,
    category_path: str | None = None,
    estimate_basis: str | None = None,
    autopost_policy: str = "auto_post",
    source: str = "manual",
    dtstart: date_type | None = None,
    counterparty_account_ref: str | None = None,
    note: str | None = None,
    propose: bool = False,
    date_mode: str = "fixed",
    memo: str | None = None,
    payment_amount: str | None = None,
    later_estimate: str | None = None,
    later_window: int | None = None,
    amount_match: str | None = None,
    within_amount: Decimal | None = None,
    within_percent: Decimal | None = None,
    match_days: int | None = None,
    payee_match: str | None = None,
    payee_match_texts: Sequence[core_matching.BankText] | None = None,
    payee_match_text: str | None = None,
    once: bool = False,
    ends_on: date_type | None = None,
    lines: list[schedule_lines.Line] | None = None,
    on_difference: str | None = None,
    difference_target: str | None = None,
    difference_sent: bool = False,
) -> Schedule | Suggestion:
    """Create an ACTIVE schedule and materialize it. With ``propose`` the
    caller asks instead (#436): a **suggestion** carrying the validated draft
    (#233, decision 57) lands in the inbox for the user to decide. Proposing
    is the caller's choice per call, not a ceiling set by its token: an agent
    carrying out the user's request writes directly, one acting on its own
    initiative proposes.

    A proposal is refused when the account already has a schedule for that
    payee or counterparty, and carries no confidence: nothing scored it.
    ``note`` is its evidence for the person deciding it (#250); a direct
    create has no suggestion, so it keeps no note.

    ``once`` makes a one-time schedule on ``dtstart`` (no rrule then) and
    ``ends_on`` ends the rule on that date, inclusive (decision 211)."""
    from purser import suggestions as suggestions_service

    if date_mode not in ("fixed", "estimated"):
        raise LedgerError("date_type must be fixed | estimated")
    note = suggestions_service.agent_note(note)
    account = ledger_service.resolve_account(session, account_ref)
    if account.is_virtual:
        raise LedgerError("schedules attach to real accounts")
    if account.closed_at is not None:
        raise LedgerError(f"{account.path} is closed; reopen it before scheduling against it")
    if autopost_policy not in AUTOPOST_POLICIES:
        raise LedgerError("autopost_policy must be auto_post | wait_for_match")
    if counterparty_account_ref is not None and category_path is not None:
        raise LedgerError("a schedule is either a transfer (counterparty) or flat (category)")
    counterparty = _resolve_counterparty(session, account, counterparty_account_ref)
    name, payee_name, memo = resolve_labels(
        name=name,
        payee_name=payee_name,
        memo=memo,
        counterparty_name=counterparty.name if counterparty is not None else None,
    )
    estimate_basis = _validate_amount_fields(
        amount_type=amount_type,
        amount=amount,
        estimate_basis=estimate_basis,
        has_counterparty=counterparty is not None,
    )
    cycle = _validate_cycle_fields(
        counterparty=counterparty,
        payment_amount=payment_amount,
        later_estimate=later_estimate,
        later_window=later_window,
        amount=amount,
    )
    if cycle.payment_amount is None:
        cycle = _default_cycle_fields(counterparty, amount_type)
    default_match = default_amount_match(amount_type, cycle.payment_amount)
    rule = _validate_amount_match(
        amount_match or default_match, within_amount, within_percent, match_days
    )
    payee_rule = _validate_payee_match(
        payee_match or "automatic", _sent_texts(payee_match_texts, payee_match_text)
    )
    if category_path is not None:
        category = ledger_service.resolve_account(session, category_path)
        if not category.is_virtual:
            raise LedgerError(f"{category.path} is not a category (virtual account)")
        ledger_service.refuse_system_account(category)
        category_path = category.path
    refuse_out_of_range(dtstart, "dtstart")
    refuse_out_of_range(ends_on, "ends_on")
    if once and dtstart is None:
        raise LedgerError("once=true needs dtstart, the day it happens")
    anchor = dtstart or clock.ledger_today()
    rrule = _cadence_rule(
        rrule, once=once, ends_on=ends_on, ends_on_set=ends_on is not None, dtstart=anchor
    )
    if rrule is None:
        raise LedgerError("send rrule, or once=true for a one-time schedule")
    upcoming = _validate_rule(rrule, anchor)

    if propose:
        if token is None:
            raise LedgerError("a proposal needs a token to attribute it to")
        payee = ledger_service.resolve_payee(session, payee_name) if payee_name else None
        existing = suggestions_service.existing_schedule_for(
            session,
            account_id=account.id,
            counterparty_account_id=counterparty.id if counterparty else None,
            payee_id=payee.id if payee else None,
        )
        if existing is not None:
            who = counterparty.path if counterparty else payee_name
            raise LedgerError(
                f"{account.path} already has a schedule for {who}: '{existing.name}' "
                f"({existing.status}, id {existing.id}), so there is nothing to propose. "
                "Changes to it go through update_schedule or end_schedule."
            )
        draft, _, _ = suggestions_service.draft_from_create_args(
            session,
            name=name,
            account_ref=account_ref,
            rrule=rrule,
            dtstart=anchor,
            date_mode=date_mode,
            amount_type=amount_type,
            amount=amount,
            estimate_basis=estimate_basis,
            payee_name=payee_name,
            memo=memo,
            category_path=category_path,
            autopost_policy=autopost_policy,
            counterparty_account_ref=counterparty_account_ref,
            amount_match=amount_match,
            within_amount=within_amount,
            within_percent=within_percent,
            payee_match=payee_rule[0] if payee_rule[1] is not None else None,
            payee_match_texts=payee_rule[1],
        )
        key = suggestions_service.counterparty_key_for(
            counterparty_account_id=counterparty.id if counterparty else None,
            payee_bidx=payee.name_bidx if payee else None,
            name=name,
        )
        row, _created = suggestions_service.upsert_schedule_suggestion(
            session,
            draft=draft,
            source="agent",
            fingerprint=suggestions_service.schedule_fingerprint(account.id, key),
            subject_account_id=account.id,
            subject_payee_id=payee.id if payee else None,
            counterparty_account_id=counterparty.id if counterparty else None,
            evidence={"note": note} if note else None,
            # NULL, not 1.000: no evidence was scored, so the card claims no
            # certainty and the inbox sorts the row after scored ones (#250).
            confidence=None,
            detector="agent",
            detector_version=1,
            actor_token_id=token.id,
        )
        return row

    status = "active"
    schedule = Schedule(
        name=name,
        memo=memo,
        account_id=account.id,
        payee_id=ledger_service.resolve_payee(session, payee_name).id if payee_name else None,
        category_path=category_path,
        counterparty_account_id=counterparty.id if counterparty is not None else None,
        rrule=rrule,
        dtstart=anchor,
        date_type=date_mode,
        amount_type=amount_type,
        amount=amount,
        estimate_basis=estimate_basis,
        payment_amount=cycle.payment_amount,
        later_estimate=cycle.later_estimate,
        later_window=cycle.later_window,
        currency=account.currency.strip(),
        next_due=upcoming[0] if upcoming else None,
        autopost_policy=autopost_policy,
        amount_match=rule.mode,
        within_amount=rule.amount,
        within_percent=rule.percent,
        match_days=rule.days,
        payee_match=payee_rule[0],
        payee_match_texts=payee_rule[1],
        source=source,
        status=status,
    )
    session.add(schedule)
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="schedule.create",
        entity_type="schedule",
        entity_id=schedule.id,
        after={
            "name": name,
            "payee": payee_name,
            "memo": memo,
            "rrule": rrule,
            "dtstart": anchor.isoformat(),
            "counterparty_account_id": str(counterparty.id) if counterparty else None,
            "payment_amount": cycle.payment_amount,
            "later_estimate": cycle.later_estimate,
            "later_window": cycle.later_window,
            **_amount_match_audit(schedule),
            "source": source,
            "status": status,
        },
    )
    schedule_lines.store(
        session,
        schedule,
        lines=lines,
        on_difference=on_difference,
        difference_target=difference_target,
        difference_sent=difference_sent,
        token=token,
    )
    if status == "active":
        materialize_schedule(session, schedule)
    return schedule


def _require_write(token: ApiToken, what: str) -> None:
    if not security.can_write(token.scopes):
        raise LedgerError(f"{what} requires write scope")


def _amount_match_audit(schedule: Schedule) -> dict[str, Any]:
    return {
        "amount_match": schedule.amount_match,
        "within_amount": (
            str(schedule.within_amount) if schedule.within_amount is not None else None
        ),
        "within_percent": (
            str(schedule.within_percent) if schedule.within_percent is not None else None
        ),
        "match_days": schedule.match_days,
        "payee_match": schedule.payee_match,
        "payee_match_texts": schedule.payee_match_texts,
    }


def _schedule_audit_shape(schedule: Schedule) -> dict[str, Any]:
    return {
        **_amount_match_audit(schedule),
        "name": schedule.name,
        "memo": schedule.memo,
        "rrule": schedule.rrule,
        "dtstart": schedule.dtstart.isoformat(),
        "date_type": schedule.date_type,
        "amount_type": schedule.amount_type,
        "amount": str(schedule.amount) if schedule.amount is not None else None,
        "estimate_basis": schedule.estimate_basis,
        "payment_amount": schedule.payment_amount,
        "later_estimate": schedule.later_estimate,
        "later_window": schedule.later_window,
        "category_path": str(schedule.category_path) if schedule.category_path else None,
        "counterparty_account_id": (
            str(schedule.counterparty_account_id) if schedule.counterparty_account_id else None
        ),
        "payee_id": str(schedule.payee_id) if schedule.payee_id else None,
        "autopost_policy": schedule.autopost_policy,
        "status": schedule.status,
    }


@dataclass(frozen=True)
class UpdatedSchedule:
    """``update_schedule``'s result: the rule, and how many live instances
    the edit relabeled."""

    schedule: Schedule
    relabeled: int
    # Waiting proposals a newly set amount match settled at once (#705).
    auto_confirmed: int = 0


def _rule_payee_name(session: Session, schedule: Schedule) -> str | None:
    """The payee the rule writes on its instances: its own payee, else (a
    flat schedule without one) its name; a transfer's instances have none."""
    if schedule.counterparty_account_id is not None:
        return None
    payee = session.get(Payee, schedule.payee_id) if schedule.payee_id else None
    return payee.name if payee is not None else schedule.name


def _relabel_instances(
    session: Session,
    schedule: Schedule,
    *,
    old_name: str,
    old_payee_name: str | None,
    actor_token_id: uuid.UUID | None,
) -> int:
    """Labels follow the rule (decision 79): every live instance, pinned or
    not, whose description is still the old name takes the new one, and one
    whose payee is still the old rule payee (normalized) takes the new rule
    payee. A label the user changed differs from the old one and is kept.
    Never touches the pin, amounts, dates or slots. One ``schedule.relabel``
    audit row lists the instances; a no-op writes nothing."""
    new_payee_name = _rule_payee_name(session, schedule)
    rename = schedule.name != old_name
    repayee = (
        old_payee_name is not None
        and new_payee_name is not None
        and core.normalize_payee(old_payee_name) != core.normalize_payee(new_payee_name)
    )
    if not rename and not repayee:
        return 0
    old_payee_bidx = (
        crypto.blind_index(core.normalize_payee(old_payee_name)) if old_payee_name else None
    )
    changed: list[str] = []
    for tx in _live_instances(session, schedule, lock=True):
        touched = False
        if rename and tx.description == old_name:
            tx.description = schedule.name
            touched = True
        if (
            repayee
            and new_payee_name is not None
            and tx.payee is not None
            and tx.payee.name_bidx == old_payee_bidx
        ):
            tx.payee = ledger_service.resolve_payee(session, new_payee_name)
            touched = True
        if touched:
            changed.append(str(tx.id))
    if not changed:
        return 0
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="schedule.relabel",
        entity_type="schedule",
        entity_id=schedule.id,
        before={"name": old_name, "payee": old_payee_name},
        after={"name": schedule.name, "payee": new_payee_name, "instances": changed},
    )
    return len(changed)


def update_schedule(
    session: Session,
    *,
    schedule_id: uuid.UUID,
    token: ApiToken,
    name: str | None = None,
    rrule: str | None = None,
    dtstart: date_type | None = None,
    amount_type: str | None = None,
    amount: Decimal | None = None,
    estimate_basis: str | None = None,
    category_path: str | None = None,
    payee_name: str | None = None,
    autopost_policy: str | None = None,
    counterparty_account_ref: str | None = None,
    date_mode: str | None = None,
    memo: str | None = None,
    payment_amount: str | None = None,
    later_estimate: str | None = None,
    later_window: int | None = None,
    cycle_set: bool = False,
    amount_match: str | None = None,
    within_amount: Decimal | None = None,
    within_percent: Decimal | None = None,
    match_days: int | None = None,
    payee_match: str | None = None,
    payee_match_texts: Sequence[core_matching.BankText] | None = None,
    payee_match_text: str | None = None,
    add_payee_match_text: str | None = None,
    once: bool = False,
    ends_on: date_type | None = None,
    ends_on_set: bool = False,
    lines: list[schedule_lines.Line] | None = None,
    on_difference: str | None = None,
    difference_target: str | None = None,
    difference_sent: bool = False,
) -> UpdatedSchedule:
    """Edit the rule (write scope). Live, un-pinned instances are resynced:
    slots the new rule no longer produces are voided-and-released, amounts
    follow the new basis, missing slots materialize. Pinned instances keep
    their amounts, dates and slots. Changing the shape (category <->
    counterparty) releases every un-pinned instance — their legs are wrong.
    A new name or payee relabels live instances, pinned ones included,
    whose label still equals the old one (decision 79).

    The statement-cycle settings (#674) change only when ``cycle_set``: the
    sent ``payment_amount`` / ``later_estimate`` / ``later_window`` replace
    the current ones (an unsent mode keeps its value), and all three None
    turns statement-cycle sizing off. A schedule that stops being a transfer
    to a card loses them.

    The amount match (decisions 142, 186, 197) changes when ``amount_match``
    is sent: the sent mode with the sent tolerance (``within`` needs one;
    the others carry none) and days (default 3). Days alone adjust the
    current rule. An edit that switches the amount kind (fixed or
    estimated, statement sizing on or off) and sends no ``amount_match``
    takes the new kind's default with no tolerance. A fixed amount changed
    to a new price emits ``recurring.price_changed`` (``fixed``).

    The bank-text rule (decision 224) changes when ``payee_match`` or
    ``payee_match_texts`` is sent: ``automatic`` clears the texts, ``equals``
    and ``contains`` take the sent ones, else keep the current ones.
    ``add_payee_match_text`` adds one whole-word text to what the schedule
    already takes (``_with_bank_text``).

    A change of the payee, the amount match or the bank-text rule decides the
    schedule's planned occurrences with a waiting proposal again at once
    (``matching.apply_criteria``): one the criteria no longer support is
    withdrawn, and one that now meets them is matched (``auto_confirmed``),
    unless the household option is "Recommend".

    ``once`` replaces the rule with the one-time rule on the sent
    ``dtstart`` (required); ``ends_on`` (sent when
    ``ends_on_set``) sets, moves or (None) removes the rule's end, on the
    sent rrule or the current one (decision 211). The resync then drops the
    live instances the rule no longer produces, those after the end."""
    _require_write(token, "editing a schedule")
    schedule = get_schedule(session, schedule_id, lock=True)
    if schedule.status == "ended":
        raise LedgerError("an ended schedule is terminal; create a new one")
    refuse_out_of_range(dtstart, "dtstart")
    before = _schedule_audit_shape(schedule)
    old_kind = amount_kind(schedule.amount_type, schedule.payment_amount)
    old_fixed = fixed_amount(schedule)
    old_name = schedule.name
    old_labels = (schedule.payee_id, schedule.name)
    old_memo = schedule.memo
    old_payee_name = _rule_payee_name(session, schedule)
    account = session.get(Account, schedule.account_id)
    assert account is not None

    shape_changed = False
    if counterparty_account_ref is not None and category_path is not None:
        raise LedgerError("a schedule is either a transfer (counterparty) or flat (category)")
    if counterparty_account_ref is not None:
        counterparty = _resolve_counterparty(session, account, counterparty_account_ref)
        assert counterparty is not None
        shape_changed = schedule.counterparty_account_id != counterparty.id
        schedule.counterparty_account_id = counterparty.id
        schedule.category_path = None
    if category_path is not None:
        category = ledger_service.resolve_account(session, category_path)
        if not category.is_virtual:
            raise LedgerError(f"{category.path} is not a category (virtual account)")
        ledger_service.refuse_system_account(category)
        shape_changed = shape_changed or schedule.counterparty_account_id is not None
        shape_changed = shape_changed or str(schedule.category_path) != category.path
        schedule.category_path = category.path
        schedule.counterparty_account_id = None

    if date_mode is not None:
        if date_mode not in ("fixed", "estimated"):
            raise LedgerError("date_type must be fixed | estimated")
        schedule.date_type = date_mode
    new_type = amount_type or schedule.amount_type
    new_amount = amount if amount is not None else schedule.amount
    new_basis = estimate_basis or (
        schedule.estimate_basis if new_type == schedule.amount_type else None
    )
    schedule.estimate_basis = _validate_amount_fields(
        amount_type=new_type,
        amount=new_amount,
        estimate_basis=new_basis,
        has_counterparty=schedule.counterparty_account_id is not None,
    )
    schedule.amount_type = new_type
    schedule.amount = new_amount
    counterparty_now = (
        session.get(Account, schedule.counterparty_account_id)
        if schedule.counterparty_account_id is not None
        else None
    )
    if cycle_set:
        cleared = payment_amount is None and later_estimate is None and later_window is None
        cycle = (
            CycleFields()
            if cleared
            else _validate_cycle_fields(
                counterparty=counterparty_now,
                payment_amount=payment_amount or schedule.payment_amount,
                later_estimate=later_estimate or schedule.later_estimate,
                later_window=later_window if later_window is not None else schedule.later_window,
                amount=new_amount,
            )
        )
    elif schedule.payment_amount is not None:
        # Re-check what is kept against the edited rule: a schedule that is no
        # longer a transfer to a card, or a fixed mode left with no amount, fails.
        if counterparty_now is None or counterparty_now.type != "credit_card":
            cycle = CycleFields()
        else:
            cycle = _validate_cycle_fields(
                counterparty=counterparty_now,
                payment_amount=schedule.payment_amount,
                later_estimate=schedule.later_estimate,
                later_window=schedule.later_window,
                amount=new_amount,
            )
    else:
        cycle = CycleFields()
    schedule.payment_amount = cycle.payment_amount
    schedule.later_estimate = cycle.later_estimate
    schedule.later_window = cycle.later_window
    if autopost_policy is not None:
        if autopost_policy not in AUTOPOST_POLICIES:
            raise LedgerError("autopost_policy must be auto_post | wait_for_match")
        schedule.autopost_policy = autopost_policy
    criteria_changed = False
    if (
        amount_match is None
        and amount_kind(schedule.amount_type, schedule.payment_amount) != old_kind
    ):
        # The kind decides the option's default (decision 197): a schedule
        # made fixed settles only its amount on its own, one made estimated
        # any amount, unless the request says otherwise.
        amount_match = default_amount_match(schedule.amount_type, schedule.payment_amount)
    if any(v is not None for v in (amount_match, within_amount, within_percent, match_days)):
        if amount_match is None and (within_amount is not None or within_percent is not None):
            raise LedgerError("send amount_match=within with its tolerance")
        rule = _validate_amount_match(
            amount_match or schedule.amount_match,
            within_amount if amount_match is not None else schedule.within_amount,
            within_percent if amount_match is not None else schedule.within_percent,
            match_days if match_days is not None else schedule.match_days,
        )
        criteria_changed = (
            rule.mode,
            rule.amount,
            rule.percent,
            rule.days,
        ) != (
            schedule.amount_match,
            schedule.within_amount,
            schedule.within_percent,
            schedule.match_days,
        )
        schedule.amount_match = rule.mode
        schedule.within_amount = rule.amount
        schedule.within_percent = rule.percent
        schedule.match_days = rule.days
    if payee_match_texts is not None and payee_match_text is not None:
        raise LedgerError(BOTH_TEXT_FIELDS)
    if any(v is not None for v in (payee_match, payee_match_texts, payee_match_text)):
        if add_payee_match_text is not None:
            raise LedgerError("add_payee_match_text goes without the other bank-text fields")
        payee_rule = _edited_payee_match(
            schedule, mode=payee_match, texts=payee_match_texts, old_text=payee_match_text
        )
    elif add_payee_match_text is not None:
        payee_rule = _with_bank_text(session, schedule, add_payee_match_text)
    else:
        payee_rule = (schedule.payee_match, schedule.payee_match_texts)
    if payee_rule != (schedule.payee_match, schedule.payee_match_texts):
        criteria_changed = True
        schedule.payee_match, schedule.payee_match_texts = payee_rule
    name = _clean(name)
    if name is not None or payee_name is not None or memo is not None or shape_changed:
        # Fields not sent keep their value; "" clears the payee or the memo.
        current_payee = session.get(Payee, schedule.payee_id) if schedule.payee_id else None
        counterparty_row = (
            session.get(Account, schedule.counterparty_account_id)
            if schedule.counterparty_account_id
            else None
        )
        label, new_payee, new_memo = resolve_labels(
            name=name,
            payee_name=(
                payee_name
                if payee_name is not None
                else (current_payee.name if current_payee is not None else None)
            ),
            memo=memo if memo is not None else (None if name is not None else schedule.memo),
            counterparty_name=counterparty_row.name if counterparty_row is not None else None,
        )
        schedule.payee_id = (
            ledger_service.resolve_payee(session, new_payee).id if new_payee is not None else None
        )
        schedule.memo = new_memo
        schedule.name = label
    new_anchor = dtstart or schedule.dtstart
    if once and dtstart is None:
        raise LedgerError("once=true needs dtstart, the day it happens")
    if once or ends_on_set:
        refuse_out_of_range(ends_on, "ends_on")
        rrule = _cadence_rule(
            rrule if once else (rrule or schedule.rrule),
            once=once,
            ends_on=ends_on,
            ends_on_set=ends_on_set,
            dtstart=new_anchor,
        )
    if rrule is not None or dtstart is not None:
        new_rrule = rrule or schedule.rrule
        _validate_rule(new_rrule, new_anchor)
        schedule.rrule = new_rrule
        schedule.dtstart = new_anchor
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id,
        action="schedule.update",
        entity_type="schedule",
        entity_id=schedule.id,
        before=before,
        after=_schedule_audit_shape(schedule),
    )
    schedule_lines.store(
        session,
        schedule,
        lines=lines,
        on_difference=on_difference,
        difference_target=difference_target,
        difference_sent=difference_sent,
        token=token,
    )
    if schedule.status == "active":
        if shape_changed:
            _release_live_instances(session, schedule, actor_token_id=token.id, reason="reshape")
        else:
            _resync_instances(session, schedule, actor_token_id=token.id)
        materialize_schedule(session, schedule)
    else:
        refresh_next_due(session, schedule)
    # After the resync: what it released is gone, what it materialized
    # already carries the new labels, and a paused rule's pinned survivors
    # are relabeled too.
    relabeled = _relabel_instances(
        session,
        schedule,
        old_name=old_name,
        old_payee_name=old_payee_name,
        actor_token_id=token.id,
    )
    # The occurrences' memos follow the schedule's while unchanged (decision 413).
    memos.relabel(
        session,
        _live_instances(session, schedule, lock=False),
        old=old_memo,
        new=schedule.memo,
    )
    auto_confirmed = 0
    if (schedule.payee_id, schedule.name) != old_labels:
        # What "Looks like the payee" compares (``schedule_payee``).
        session.expire(schedule, ["payee"])
        criteria_changed = True
    if criteria_changed and schedule.status == "active":
        from purser import matching  # function-local: matching imports this module

        auto_confirmed = matching.apply_criteria(session, schedule)
    new_fixed = fixed_amount(schedule)
    if old_fixed is not None and new_fixed is not None and new_fixed != old_fixed:
        # A fixed bill's new price is a fact (decision 197): the accepted
        # offer of a changed charge, or a person's or an agent's edit.
        payee = session.get(Payee, schedule.payee_id) if schedule.payee_id else None
        events.emit(
            session,
            type_="recurring.price_changed",
            entity_type="schedule",
            entity_id=schedule.id,
            payload={
                "schedule_id": str(schedule.id),
                "payee": payee.name if payee is not None else schedule.name,
                "old_estimate": str(old_fixed),
                "new_estimate": str(new_fixed),
                "delta": str(abs(new_fixed) - abs(old_fixed)),
                "fixed": True,
            },
        )
    return UpdatedSchedule(schedule=schedule, relabeled=relabeled, auto_confirmed=auto_confirmed)


def amount_match_offer(session: Session, schedule: Schedule) -> dict[str, Any] | None:
    """What the review card offers after a person confirms one of this
    schedule's occurrences (#705): None unless the schedule matches the exact
    amount only, has at least two confirmed matches and the household option
    matches on its own (a tolerance under "Recommend" settles nothing,
    decision 186); else how many, and the smallest
    offered percentage its last six differences all fit inside (None when one
    was over 25%: then only "any amount" is offered)."""
    if (
        schedule.amount_match != "exact"
        or schedule.status != "active"
        or not appsettings.matches_on_its_own()
    ):
        return None
    rows = session.execute(
        select(Match, Transaction)
        .join(Transaction, Transaction.id == Match.expected_id)
        .options(selectinload(Transaction.postings))
        .where(Transaction.schedule_id == schedule.id, Match.state == "confirmed")
        .order_by(Transaction.date.desc(), Match.id)
    ).all()
    if len(rows) < AMOUNT_MATCH_OFFER_MIN_CONFIRMED:
        return None
    ratios: list[Decimal] = []
    for match, expected in rows[:AMOUNT_MATCH_OFFER_HISTORY]:
        leg = next((p for p in expected.postings if p.account_id == schedule.account_id), None)
        if leg is None or Decimal(leg.amount) == 0:
            continue
        variance = abs(Decimal(match.variance)) if match.variance is not None else Decimal(0)
        ratios.append(variance * 100 / abs(Decimal(leg.amount)))
    worst = max(ratios, default=Decimal(0))
    percent = next((step for step in AMOUNT_MATCH_OFFER_STEPS if worst <= step), None)
    if percent is None and fixed_amount(schedule) is not None:
        # "Any amount" is no answer to a fixed bill's new price (decision
        # 197): the offer of the new amount is (``price_change_offer``).
        return None
    return {"schedule_id": schedule.id, "confirmed": len(rows), "suggested_percent": percent}


def _set_status(
    session: Session, schedule: Schedule, *, status: str, token: ApiToken, action: str
) -> None:
    before = schedule.status
    schedule.status = status
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id,
        action=action,
        entity_type="schedule",
        entity_id=schedule.id,
        before={"status": before},
        after={"status": status},
    )


def pause_schedule(session: Session, *, schedule_id: uuid.UUID, token: ApiToken) -> Schedule:
    """Stop expecting: live un-pinned instances are voided and their slots
    released, so resume re-materializes them. Pinned instances survive."""
    _require_write(token, "pausing a schedule")
    schedule = get_schedule(session, schedule_id, lock=True)
    if schedule.status != "active":
        raise LedgerError(f"only active schedules pause (status is {schedule.status})")
    _set_status(session, schedule, status="paused", token=token, action="schedule.paused")
    _release_live_instances(session, schedule, actor_token_id=token.id, reason="pause")
    refresh_next_due(session, schedule)
    return schedule


def resume_schedule(session: Session, *, schedule_id: uuid.UUID, token: ApiToken) -> Schedule:
    """paused -> active; materializes immediately."""
    _require_write(token, "activating a schedule")
    schedule = get_schedule(session, schedule_id, lock=True)
    if schedule.status == "ended":
        raise LedgerError("an ended schedule is terminal; create a new one")
    if schedule.status == "active":
        return schedule
    account = session.get(Account, schedule.account_id)
    if account is not None and account.closed_at is not None:
        raise LedgerError(f"{account.path} is closed; reopen it before activating schedules")
    _set_status(session, schedule, status="active", token=token, action="schedule.active")
    materialize_schedule(session, schedule)
    return schedule


def end_schedule(session: Session, *, schedule_id: uuid.UUID, token: ApiToken) -> Schedule:
    """Terminal. Live un-pinned instances are voided (slots released, though
    nothing will fill them again); history and matched instances are kept."""
    _require_write(token, "ending a schedule")
    schedule = get_schedule(session, schedule_id, lock=True)
    if schedule.status == "ended":
        return schedule
    _set_status(session, schedule, status="ended", token=token, action="schedule.ended")
    schedule.ended_at = datetime.now(UTC)
    _release_live_instances(session, schedule, actor_token_id=token.id, reason="end")
    schedule.next_due = None
    session.flush()
    return schedule


RECURRING_ITEM_CAP = 8  # keeps the structuredContent inside guardrail 6's budget


def monthly_cost(rrule: str, amount: Decimal) -> Decimal:
    """A per-occurrence amount as a monthly figure, rounded to cents: what
    ``list_recurring`` totals, and what budget suggestions take as the
    scheduled floor (#706). An unknown cadence is assumed monthly."""
    try:
        return core_forecasting.monthly_equivalent(rrule, amount)
    except ValueError:
        return amount.quantize(Decimal("0.01"))


def list_recurring(session: Session) -> dict[str, Any]:
    """The subscription radar (issue #74): every outflow schedule with its
    monthly-normalized cost, plus price-change history derived from
    confirmed-match actuals. Totals are computed server-side over ALL rows
    (guardrail 6); items are the largest monthly costs first, capped with a
    truncated flag. Detected-but-unconfirmed patterns live in the
    suggestions inbox (#233); ``suggestions_open`` says how many wait."""
    today = clock.ledger_today()
    year_ago = today - timedelta(days=365)
    schedules = list(
        session.execute(
            select(Schedule).where(Schedule.status == "active").order_by(Schedule.next_due)
        ).scalars()
    )

    payee_ids = {s.payee_id for s in schedules if s.payee_id is not None}
    payee_names: dict[uuid.UUID, str] = (
        {
            pid: name
            for pid, name in session.execute(
                select(Payee.id, Payee.name).where(Payee.id.in_(payee_ids))
            )
        }
        if payee_ids
        else {}
    )

    items: list[dict[str, Any]] = []
    monthly_total = Decimal(0)
    changes_count = 0
    changes_delta = Decimal(0)
    for schedule in schedules:
        amount = instance_amount(session, schedule)
        if amount >= 0:
            continue  # income schedules stay in list_schedules; this is "what am I paying"
        cost = -amount
        monthly_equiv = monthly_cost(schedule.rrule, cost)

        actuals = matched_actuals(session, schedule)
        last_change: dict[str, str] | None = None
        for (newer_amount, newer_date), (older_amount, _) in itertools.pairwise(actuals):
            step = abs(newer_amount) - abs(older_amount)
            if step != 0:
                if last_change is None:
                    last_change = {
                        "date": newer_date.isoformat(),
                        "delta": str(step.quantize(Decimal("0.01"))),
                    }
                if newer_date >= year_ago:
                    changes_count += 1
                    changes_delta += step
        payee = payee_names.get(schedule.payee_id) if schedule.payee_id is not None else None
        items.append(
            {
                "schedule_id": str(schedule.id),
                "payee": payee or schedule.name,
                "cadence": core_forecasting.cadence_label(schedule.rrule),
                "amount": str(cost.quantize(Decimal("0.01"))),
                "monthly_equiv": str(monthly_equiv),
                "next_due": schedule.next_due.isoformat() if schedule.next_due else None,
                "source": schedule.source,
                "last_change": last_change,
            }
        )
        monthly_total += monthly_equiv

    items.sort(key=lambda i: Decimal(i["monthly_equiv"]), reverse=True)
    truncated = len(items) > RECURRING_ITEM_CAP
    from purser import suggestions as suggestions_service

    return {
        "monthly_total": str(monthly_total.quantize(Decimal("0.01"))),
        "annualized_total": str((monthly_total * 12).quantize(Decimal("0.01"))),
        "count": len(items),
        "changes_12mo": {
            "count": changes_count,
            "delta": str(changes_delta.quantize(Decimal("0.01"))),
        },
        "items": items[:RECURRING_ITEM_CAP],
        "truncated": truncated,
        "suggestions_open": suggestions_service.open_count(
            session, kind=suggestions_service.KIND_SCHEDULE
        ),
    }


# ---------------------------------------------------------------------------
# Materialization: schedule instances -> expected transactions
# ---------------------------------------------------------------------------


CHAIN_MAX_HOPS = 32  # lineage walks are 1-3 hops in practice; this only bounds a cycle


def chain_heads(session: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """Each row's lineage head, walked set-wise (a few queries, not one per
    row): a void row follows ``superseded_by`` to what replaced it — its
    posted successor, the transfer it merged into — and a corrected row
    follows its correction chain (original <- reversal <- replacement, via
    ``reverses_id``), until neither link applies."""
    heads = {row_id: row_id for row_id in ids}
    for _ in range(CHAIN_MAX_HOPS):
        frontier = set(heads.values())
        step: dict[uuid.UUID, uuid.UUID] = {
            row.id: row.superseded_by
            for row in session.execute(
                select(Transaction.id, Transaction.superseded_by).where(
                    Transaction.id.in_(frontier), Transaction.superseded_by.is_not(None)
                )
            )
        }
        unsuperseded = frontier - step.keys()
        if unsuperseded:
            for row in session.execute(
                select(Transaction.reverses_id, Transaction.id).where(
                    Transaction.reverses_id.in_(unsuperseded)
                )
            ):
                step[row.reverses_id] = row.id
        if not step:
            break
        heads = {start: step.get(head, head) for start, head in heads.items()}
    return heads


def matched_actuals(session: Session, schedule: Schedule) -> list[tuple[Decimal, date_type]]:
    """(amount, date) of what settled each of the schedule's matched
    instances, newest first — the estimate basis and the price history (#74).

    Posted amount wins (DESIGN §5, decision 69): each confirmed match is
    followed from the bank row it names to that row's live chain head (a
    pending to its posted successor, a merged row to its transfer, a
    corrected row to its replacement), and only a POSTED head counts — a
    pending amount is provisional, and a void head (the bank dropped the row)
    settled nothing. A head that two matches reach counts once.

    ONE amount per settling row, seen from the schedule's account (#270): its
    leg there, or for a transfer settled from the far side the negated
    counterparty leg. A merged transfer has two real legs, and reading both
    fed the estimate an opposite pair per payment."""
    instance_ids = select(Transaction.id).where(Transaction.schedule_id == schedule.id)
    matched = list(
        session.execute(
            select(Match.posted_id).where(
                Match.state == "confirmed", Match.expected_id.in_(instance_ids)
            )
        ).scalars()
    )
    heads = set(chain_heads(session, matched).values())
    if schedule.counterparty_account_id is not None:
        from purser import lineage, transfers

        entered = select(Transaction.stable_id).where(
            Transaction.schedule_id == schedule.id, Transaction.entry_terms.is_not(None)
        )
        candidates = session.scalars(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(
                Transaction.stable_id.in_(entered),
                Transaction.status == "posted",
                Transaction.superseded_by.is_(None),
                lineage.chain_head_clause(),
            )
        ).all()
        heads.update(row.id for row in candidates if transfers.posted_backed_sides(session, row))
    if not heads:
        return []
    rows = session.execute(
        select(Posting.transaction_id, Posting.account_id, Posting.amount, Transaction.date)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(
            Transaction.id.in_(heads),
            Transaction.status == core.Status.POSTED.value,
            Account.is_virtual.is_(False),
        )
        .order_by(Transaction.date.desc(), Transaction.created_at.desc(), Transaction.id)
    ).all()
    legs: dict[uuid.UUID, list[Any]] = {}
    for row in rows:
        legs.setdefault(row.transaction_id, []).append(row)
    out: list[tuple[Decimal, date_type]] = []
    for group in legs.values():
        own = next((r for r in group if r.account_id == schedule.account_id), None)
        far = next(
            (r for r in group if r.account_id == schedule.counterparty_account_id),
            None,
        )
        if own is not None:
            out.append((Decimal(own.amount), own.date))
        elif far is not None:
            out.append((-Decimal(far.amount), far.date))
        elif len(group) == 1:
            out.append((Decimal(group[0].amount), group[0].date))
    return out


def _matched_actuals(session: Session, schedule: Schedule) -> list[Decimal]:
    return [amount for amount, _ in matched_actuals(session, schedule)]


@dataclass(frozen=True)
class ScheduleEstimate:
    """What a schedule's rule says an occurrence is (#247): the ``amount``
    the next instance materializes with (the schedule account's leg), its
    ``basis`` (``fixed`` or the estimate basis), and the settled ``actuals``
    behind it, newest first — empty for a fixed schedule, which needs none.
    The estimate range band reads ``actuals``."""

    amount: Decimal
    basis: str
    actuals: tuple[Decimal, ...] = ()


def schedule_estimate(session: Session, schedule: Schedule) -> ScheduleEstimate:
    """The schedule's estimate: what its next payment projects. A
    cycle-sized card payment (#674, decision 136) reports its next unpaid
    slot's planned amount and basis, with past statement balances as the
    band's actuals; every other schedule its ``legacy_estimate``."""
    plan = cycles_service.plan_schedule(session, schedule)
    if plan is not None:
        today = clock.ledger_today()
        upcoming = sorted(s for s in plan.figures if s >= today) or sorted(plan.figures)
        for slot in upcoming:
            amount = plan.amount(slot)
            if amount:
                basis = plan.basis(slot)
                assert basis is not None
                return ScheduleEstimate(amount=amount, basis=basis, actuals=plan.band_actuals())
        return ScheduleEstimate(
            amount=Decimal(0),
            basis=core_cycles.BASIS_STATEMENT_CLOSE,
            actuals=plan.band_actuals(),
        )
    return legacy_estimate(session, schedule)


def slot_amount(
    session: Session,
    schedule: Schedule,
    slot: date_type,
    plan: "cycles_service.SchedulePlan | None" = None,
) -> Decimal:
    """The amount the rule writes for one slot (the schedule account's leg):
    a cycle-sized schedule sizes each slot on its own; any other schedule
    writes its one estimate for every slot."""
    if plan is None:
        plan = cycles_service.plan_schedule(session, schedule, extra_slots=(slot,))
    if plan is not None:
        amount = plan.amount(slot)
        if amount is None:
            plan = cycles_service.plan_schedule(session, schedule, extra_slots=(slot,))
            assert plan is not None
            amount = plan.amount(slot)
        return amount or Decimal(0)
    return instance_amount(session, schedule)


def legacy_estimate(session: Session, schedule: Schedule) -> ScheduleEstimate:
    """The schedule's estimate basis at work: fixed, or estimated from
    confirmed-match history per its basis — for ``counterparty_balance`` the
    counterparty's reported balance, with the past payments as its actuals
    (#247). A cycle-sized schedule falls back to it when its card has no
    usable history."""
    fallback = Decimal(schedule.amount) if schedule.amount is not None else Decimal(0)
    if schedule.amount_type == "fixed":
        return ScheduleEstimate(amount=fallback, basis=core_forecasting.BASIS_FIXED)
    basis = core_forecasting.EstimateBasis(schedule.estimate_basis or "rolling_avg_3")
    actuals = tuple(_matched_actuals(session, schedule))
    if (
        basis is core_forecasting.EstimateBasis.COUNTERPARTY_BALANCE
        and schedule.counterparty_account_id is not None
    ):
        # "Pay the balance": the counterparty's reported balance is what the
        # schedule account will send. A card's balance is negative when money
        # is owed, so the checking leg IS that balance; nothing owed (or a
        # credit) means no instance until it goes negative again (#232).
        owed = networth_service.reported_balances(session, [schedule.counterparty_account_id])[
            schedule.counterparty_account_id
        ].balance
        amount = core.quantize(owed) if owed < 0 else Decimal(0)
        return ScheduleEstimate(amount=amount, basis=basis.value, actuals=actuals)
    return ScheduleEstimate(
        amount=core_forecasting.estimate_amount(basis, list(actuals), fallback),
        basis=basis.value,
        actuals=actuals,
    )


def instance_amount(session: Session, schedule: Schedule) -> Decimal:
    """The amount the next instance materializes with (``schedule_estimate``)."""
    return schedule_estimate(session, schedule).amount


_instance_amount = instance_amount  # internal call sites predate the public name


def _live_instances(
    session: Session, schedule: Schedule, *, include_entered: bool = False, lock: bool = False
) -> list[Transaction]:
    """Unmatched expected instances of a schedule (any date — an overdue one
    is still due), postings loaded."""
    stmt = (
        select(Transaction)
        .options(selectinload(Transaction.postings))
        .where(
            Transaction.schedule_id == schedule.id,
            Transaction.superseded_by.is_(None),
            Transaction.status.in_(("expected", "pending") if include_entered else ("expected",)),
        )
        .order_by(Transaction.date, Transaction.id)
    )
    if lock:
        stmt = stmt.with_for_update(key_share=True).execution_options(populate_existing=True)
    return list(session.scalars(stmt))


def _void_and_release(
    session: Session, tx: Transaction, *, actor_token_id: uuid.UUID | None, reason: str
) -> None:
    """Resync void: the instance dies AND its slot is released, unlike a user
    skip (``transition_status`` -> void) which keeps ``occurrence_date`` so
    the bill never comes back on its own."""
    before = {
        "status": tx.status,
        "occurrence_date": (tx.occurrence_date.isoformat() if tx.occurrence_date else None),
    }
    occurrences.release(session, tx, reason=reason, actor=actor_token_id)
    was_counted = tx.status == core.Status.PENDING
    tx.status = core.Status.VOID.value
    tx.occurrence_date = None
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="schedule.resync",
        entity_type="transaction",
        entity_id=tx.id,
        before=before,
        after={"status": tx.status, "occurrence_date": None, "reason": reason},
    )
    if was_counted:
        balances.mark_dirty(session, tx.date)


def _release_live_instances(
    session: Session, schedule: Schedule, *, actor_token_id: uuid.UUID | None, reason: str
) -> int:
    released = 0
    for tx in _live_instances(session, schedule, lock=True):
        if tx.schedule_pinned_at is not None or occurrences.protected(session, tx):
            continue  # the user's row, not the rule's
        _void_and_release(session, tx, actor_token_id=actor_token_id, reason=reason)
        released += 1
    return released


def _set_instance_amount(
    session: Session, tx: Transaction, amount: Decimal, account_id: uuid.UUID
) -> None:
    """Move an instance's amount: the schedule account's leg takes ``amount``
    and the other leg (category, or counterparty in #232) the negation, so the
    zero-sum invariant holds by construction."""
    changed = False
    for posting in tx.postings:
        new = amount if posting.account_id == account_id else -amount
        if posting.amount != new:
            posting.amount = new
            changed = True
    if changed and tx.status == core.Status.PENDING:
        balances.mark_dirty(session, tx.date)


def _rule_slots(schedule: Schedule) -> set[date_type]:
    """Every slot the rule produces around today — far enough back for an
    overdue instance, far enough ahead for the horizon."""
    today = clock.ledger_today()
    return set(
        core_forecasting.expand_rrule(
            schedule.rrule,
            dtstart=schedule.dtstart,
            start=min(schedule.dtstart, today) - timedelta(days=NEXT_DUE_LOOKAHEAD_DAYS),
            end=today + timedelta(days=NEXT_DUE_LOOKAHEAD_DAYS),
        )
    )


def _resync_instances(
    session: Session, schedule: Schedule, *, actor_token_id: uuid.UUID | None
) -> None:
    """After a rule edit: void-and-release live un-pinned instances whose
    slot the rule no longer produces; re-estimate the survivors."""
    slots = _rule_slots(schedule)
    plan = cycles_service.plan_schedule(session, schedule)
    flat_amount = _instance_amount(session, schedule) if plan is None else Decimal(0)
    for tx in _live_instances(session, schedule, lock=True):
        if tx.schedule_pinned_at is not None:
            continue
        if tx.occurrence_date not in slots:
            if occurrences.protected(session, tx):
                continue
            _void_and_release(session, tx, actor_token_id=actor_token_id, reason="rule_edit")
            continue
        assert tx.occurrence_date is not None
        amount = (
            slot_amount(session, schedule, tx.occurrence_date, plan)
            if plan is not None
            else flat_amount
        )
        row = occurrences.ensure(session, tx)
        if amount != 0 and not occurrences.held(row, "amount", occurrences.amount_of(tx, schedule)):
            _set_instance_amount(session, tx, amount, schedule.account_id)
            row.amount_overridden = False
    session.flush()


def _refresh_estimates(
    session: Session, schedule: Schedule, amount: Decimal, *, actor_token_id: uuid.UUID | None
) -> int:
    """Estimated schedules follow their actuals: live, un-pinned instances
    whose amount differs from the current estimate move to it (#231). Fixed
    schedules never refresh — their amount only changes via update_schedule.
    A cycle-sized schedule (#674) refreshes each instance to its own slot's
    plan (``_refresh_cycle``)."""
    plan = cycles_service.plan_schedule(session, schedule)
    if plan is not None:
        return _refresh_cycle(session, schedule, plan, actor_token_id=actor_token_id)
    if schedule.amount_type != "estimated" or amount == 0:
        return 0
    moved: list[dict[str, str]] = []
    for tx in _live_instances(session, schedule, lock=True):
        if tx.schedule_pinned_at is not None:
            continue
        leg = next((p for p in tx.postings if p.account_id == schedule.account_id), None)
        if leg is None or Decimal(leg.amount) == amount:
            continue
        row = occurrences.ensure(session, tx)
        if occurrences.held(row, "amount", Decimal(leg.amount)):
            continue
        moved.append({"transaction_id": str(tx.id), "from": str(leg.amount), "to": str(amount)})
        _set_instance_amount(session, tx, amount, schedule.account_id)
        row.amount_overridden = False
    if moved:
        session.flush()
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="schedule.refresh",
            entity_type="schedule",
            entity_id=schedule.id,
            after={"estimate": str(amount), "instances": moved},
        )
    return len(moved)


def _refresh_cycle(
    session: Session,
    schedule: Schedule,
    plan: cycles_service.SchedulePlan,
    *,
    actor_token_id: uuid.UUID | None,
) -> int:
    """A cycle-sized schedule's nightly refresh (#674, decision 136): each
    live, un-pinned, un-held instance moves to its slot's plan — exactly once
    its statement has closed, otherwise only past
    ``cycles.should_refresh``'s threshold, so a projection that drifts a
    little with each charge does not write an audit row every night. A slot
    the plan now sizes at zero keeps its instance (the user skips it)."""
    moved: list[dict[str, str]] = []
    for tx in _live_instances(session, schedule, lock=True):
        if tx.schedule_pinned_at is not None or tx.occurrence_date is None:
            continue
        new = plan.amount(tx.occurrence_date)
        if not new:
            continue
        leg = next((p for p in tx.postings if p.account_id == schedule.account_id), None)
        if leg is None:
            continue
        old = Decimal(leg.amount)
        closed = plan.basis(tx.occurrence_date) == core_cycles.BASIS_STATEMENT_CLOSE
        if not cycles_service.should_refresh(old, new, closed=closed):
            continue
        row = occurrences.ensure(session, tx)
        if occurrences.held(row, "amount", old):
            continue
        moved.append(
            {
                "transaction_id": str(tx.id),
                "from": str(old),
                "to": str(new),
                "basis": plan.basis(tx.occurrence_date) or "",
            }
        )
        _set_instance_amount(session, tx, new, schedule.account_id)
        row.amount_overridden = False
    if moved:
        session.flush()
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="schedule.refresh",
            entity_type="schedule",
            entity_id=schedule.id,
            after={"statement_cycle": True, "instances": moved},
        )
    return len(moved)


def refresh_next_due(session: Session, schedule: Schedule) -> date_type | None:
    """``next_due`` = the earliest live instance (overdue counts: it is still
    due), else the next rrule occurrence from today; NULL when paused/ended.
    An active schedule with no live instance and no free slot after today
    is finished (``_finish``)."""
    if schedule.status != "active":
        schedule.next_due = None
        session.flush()
        return None
    live = _live_instances(session, schedule)
    if live:
        schedule.next_due = live[0].date
    else:
        today = clock.ledger_today()
        if not _has_occurrence_to_come(session, schedule, today):
            _finish(session, schedule)
            return None
        upcoming = core_forecasting.expand_rrule(
            schedule.rrule,
            dtstart=schedule.dtstart,
            start=today,
            end=today + timedelta(days=NEXT_DUE_LOOKAHEAD_DAYS),
        )
        occupied = set(
            session.scalars(
                select(Transaction.occurrence_date).where(
                    Transaction.schedule_id == schedule.id,
                    Transaction.occurrence_date.in_(upcoming),
                )
            )
        )
        schedule.next_due = next((slot for slot in upcoming if slot not in occupied), None)
    session.flush()
    return schedule.next_due


def _has_occurrence_to_come(session: Session, schedule: Schedule, today: date_type) -> bool:
    """Whether the rule has an occurrence after today whose slot holds no
    instance of any status: a settled or skipped slot is not to come."""
    taken = set(
        session.execute(
            select(Transaction.occurrence_date).where(
                Transaction.schedule_id == schedule.id,
                Transaction.occurrence_date > today,
            )
        ).scalars()
    )
    for slot in core_forecasting.occurrences_after(
        schedule.rrule, dtstart=schedule.dtstart, day=today
    ):
        if slot not in taken:
            return True
    return False


def goes_on_after(session: Session, schedule: Schedule, instance_id: uuid.UUID) -> bool:
    """Whether the schedule still has something to match once this instance is
    settled: another open one, or an occurrence to come. Without either,
    settling it finishes the schedule (``_finish``)."""
    if schedule.status == "ended":
        return False
    return any(tx.id != instance_id for tx in _live_instances(session, schedule)) or (
        _has_occurrence_to_come(session, schedule, clock.ledger_today())
    )


def _finish(session: Session, schedule: Schedule) -> None:
    """A schedule whose rule has nothing left to come (its UNTIL passed, its
    COUNT ran out: a one-time schedule once its occurrence is settled,
    skipped or released) and no open instance is finished (decision 211): it
    takes the status ``end`` gives, history kept, nothing more materialized.
    A late instance still waiting for its bank row keeps it active. Written
    where the status naturally changes: the settle and skip paths
    (``touch_instance``) and the materialize pass; attributed to no token."""
    schedule.status = "ended"
    schedule.ended_at = datetime.now(UTC)
    schedule.next_due = None
    session.flush()
    audit.record(
        session,
        actor_token_id=None,
        action="schedule.ended",
        entity_type="schedule",
        entity_id=schedule.id,
        before={"status": "active"},
        after={"status": "ended", "reason": "finished"},
    )


def touch_instance(session: Session, tx: Transaction, *, pin: bool) -> None:
    """Hook for the ledger/matching write paths (#231): a token-bearing edit
    pins the instance; every instance change re-derives the schedule's
    ``next_due`` so the cache never drifts from the rows."""
    if tx.schedule_id is None or tx.entry_terms is not None:
        return
    if pin and due_entries.is_plan(tx):
        tx.schedule_pinned_at = datetime.now(UTC)
    schedule = session.get(Schedule, tx.schedule_id)
    if schedule is not None:
        refresh_next_due(session, schedule)


def _has_rule_shape(tx: Transaction, schedule: Schedule) -> bool:
    """Whether the instance's legs are the shape the rule writes now: a
    transfer between the schedule's two accounts, or one real leg on the
    schedule account plus one category leg. A pinned instance that survived
    a reshape (decision 56) is not."""
    real = {p.account_id for p in tx.postings if not p.account.is_virtual}
    virtual = [p for p in tx.postings if p.account.is_virtual]
    if schedule.counterparty_account_id is not None:
        return (
            len(tx.postings) == 2
            and not virtual
            and real == {schedule.account_id, schedule.counterparty_account_id}
        )
    return len(tx.postings) == 2 and len(virtual) == 1 and real == {schedule.account_id}


def _instance_audit_shape(tx: Transaction) -> dict[str, Any]:
    return {
        "status": tx.status,
        "date": tx.date.isoformat(),
        "occurrence_date": tx.occurrence_date.isoformat() if tx.occurrence_date else None,
        "description": tx.description,
        "payee": tx.payee.name if tx.payee else None,
        "pinned": tx.schedule_pinned_at is not None,
        "postings": [
            {"account_id": str(p.account_id), "amount": str(p.amount)} for p in tx.postings
        ],
    }


def reset_instance(session: Session, *, tx_id: uuid.UUID, token: ApiToken) -> Transaction:
    """Hand an instance back to the rule (write scope, decision 79): the pin
    is cleared and the date, label, payee, category and amount become what
    the rule writes for its slot today — both legs of a transfer move, so it
    stays zero-sum. When the rule no longer produces the slot, or estimates
    nothing, the instance is voided and its slot released, exactly as a
    resync would; an instance whose legs no longer have the rule's shape is
    released and the slot materialized afresh. Audited ``schedule.instance_reset``."""
    _require_write(token, "resetting a schedule instance")
    candidate = ledger_service.get_transaction(session, tx_id)
    if due_entries.is_plan(candidate) and candidate.schedule_id is not None:
        get_schedule(session, candidate.schedule_id, lock=True)
    tx = ledger_service.lock_transaction(session, tx_id)
    if tx.schedule_id is None or not due_entries.is_plan(tx):
        raise LedgerError("not a live schedule instance")
    schedule = get_schedule(session, tx.schedule_id)
    if schedule.status != "active":
        raise LedgerError(
            f"only an active schedule's instances reset (status is {schedule.status})"
        )
    closed = sorted(str(p.account.path) for p in tx.postings if p.account.closed_at is not None)
    if closed:
        raise LedgerError(f"{closed[0]} is closed; reopen it before resetting its instances")
    row = occurrences.remember(session, tx, reason="reset", actor=token.id)
    occurrences.clear(row, "amount")
    occurrences.clear(row, "date")
    row.amount_overridden = False
    before = _instance_audit_shape(tx)
    amount = (
        slot_amount(session, schedule, tx.occurrence_date)
        if tx.occurrence_date is not None
        else _instance_amount(session, schedule)
    )
    in_rule = tx.occurrence_date is not None and tx.occurrence_date in _rule_slots(schedule)
    reshaped = not _has_rule_shape(tx, schedule)
    tx.schedule_pinned_at = None
    # A recorded statement is an override too (decision 80): handing the
    # instance back to the rule drops it, or the estimate would be reported
    # as a statement the amount no longer is.
    statement = session.get(InstanceStatement, tx.id)
    if statement is not None:
        before["statement"] = _statement_audit_shape(statement)
        session.delete(statement)
    if not in_rule or amount == 0 or reshaped:
        _void_and_release(session, tx, actor_token_id=token.id, reason="reset")
        if in_rule and amount != 0:
            materialize_schedule(session, schedule, actor_token_id=token.id)
    else:
        assert tx.occurrence_date is not None
        old_date, old_status = tx.date, core.Status(tx.status)
        tx.date = tx.occurrence_date
        tx.status = due_entries.dated_status_of(session, tx, old_status, tx.date).value
        if core.Status.PENDING in (old_status, tx.status) and (
            old_date != tx.date or old_status != tx.status
        ):
            balances.mark_dirty(session, min(old_date, tx.date))
        tx.description = schedule.name
        if schedule.counterparty_account_id is None:
            payee_name = _rule_payee_name(session, schedule)
            assert payee_name is not None  # a flat rule always names a payee
            tx.payee = ledger_service.resolve_payee(session, payee_name)
            category_leg = next(p for p in tx.postings if p.account.is_virtual)
            category_leg.account = _rule_category(session, schedule, amount)
        _set_instance_amount(session, tx, amount, schedule.account_id)
        session.flush()
    touch_instance(session, tx, pin=False)
    audit.record(
        session,
        actor_token_id=token.id,
        action="schedule.instance_reset",
        entity_type="transaction",
        entity_id=tx.id,
        before=before,
        after=_instance_audit_shape(tx),
    )
    return tx


def list_instances(
    session: Session, schedule: Schedule, *, matched: bool = False
) -> list[dict[str, Any]]:
    """Live instances for the detail surfaces, oldest first, each with the
    basis of its amount and any recorded card statement (decision 80)."""
    live = (
        list(
            session.scalars(
                select(Transaction)
                .join(Match, Match.expected_id == Transaction.id)
                .where(Transaction.schedule_id == schedule.id, Match.state == "confirmed")
                .order_by(Transaction.date.desc())
                .limit(50)
            )
        )
        if matched
        else _live_instances(session, schedule, include_entered=True)
    )
    statements = statements_for(session, live)
    plan = None if matched else cycles_service.plan_schedule(session, schedule)
    out: list[dict[str, Any]] = []
    for tx in live:
        leg = next((p for p in tx.postings if p.account_id == schedule.account_id), None)
        statement = statements.get(tx.id)
        detail = occurrences.describe(session, tx)
        plan_basis = (
            plan.basis(tx.occurrence_date)
            if plan is not None and tx.occurrence_date is not None
            else None
        )
        out.append(
            {
                "transaction_id": tx.id,
                "status": tx.status,
                "date": tx.date,
                "occurrence_date": tx.occurrence_date,
                "amount": Decimal(leg.amount) if leg is not None else None,
                "certainty": detail,
                "pinned": tx.schedule_pinned_at is not None,
                "overdue": tx.date < clock.ledger_today(),
                "basis": instance_basis(
                    schedule, tx, statement, detail=detail, plan_basis=plan_basis
                ),
                "statement_balance": (
                    Decimal(statement.statement_balance) if statement is not None else None
                ),
                "statement_date": statement.statement_date if statement is not None else None,
                "statement_source": statement.source if statement is not None else None,
                "minimum_due": (
                    Decimal(statement.minimum_due)
                    if statement is not None and statement.minimum_due is not None
                    else None
                ),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Card statement balances (#351, decision 80)
# ---------------------------------------------------------------------------


def statements_for(
    session: Session, rows: Sequence[Transaction]
) -> dict[uuid.UUID, InstanceStatement]:
    """The recorded statements of these occurrences, by transaction id."""
    held_by = {tx.id: occurrences.evidence_id(session, tx) for tx in rows}
    if not held_by:
        return {}
    found = {
        row.transaction_id: row
        for row in session.execute(
            select(InstanceStatement).where(
                InstanceStatement.transaction_id.in_(set(held_by.values()))
            )
        ).scalars()
    }
    return {tx_id: found[held] for tx_id, held in held_by.items() if held in found}


def instance_basis(
    schedule: Schedule | None,
    tx: Transaction | None,
    statement: InstanceStatement | None,
    *,
    detail: dict[str, Any] | None = None,
    plan_basis: str | None = None,
) -> str:
    """Where an expected amount comes from, in the forecast's ``basis``
    vocabulary (``core_forecasting.AMOUNT_BASES``, decision 80):

    - ``statement``: a recorded card statement still sets the amount (one of
      the instance's legs equals the statement balance);
    - ``override``: the instance is pinned, so the amount is the user's — a
      statement overridden to another amount afterwards lands here too;
    - otherwise the rule's: ``fixed``, or the schedule's estimate basis —
      for a cycle-sized card payment (#674) the slot's ``plan_basis``
      (``statement_close``, ``cycle_projection``, ``statement_average``,
      ``same_cycle_last_year``, ``counterparty_balance`` or ``fixed``).

    ``tx=None`` is a projected occurrence (no row yet); ``schedule=None`` an
    expected row no schedule owns, whose typed amount is ``fixed``."""
    if tx is not None:
        if detail is not None and (
            detail["amount"].get("value_overridden") is True
            or (detail["amount"].get("value_overridden") is None and detail["amount"].get("set_at"))
        ):
            # NULL preserves the pre-518 classification; new evidence explicitly
            # distinguishes a supplied value from metadata on the rule's value.
            return (
                core_forecasting.BASIS_STATEMENT
                if detail["amount"]["source"] == "statement"
                else core_forecasting.BASIS_OVERRIDE
            )
        if statement is not None and any(
            abs(Decimal(p.amount)) == statement_payment(schedule, statement) for p in tx.postings
        ):
            return core_forecasting.BASIS_STATEMENT
        if tx.schedule_pinned_at is not None:
            return core_forecasting.BASIS_OVERRIDE
    if plan_basis is not None:
        return plan_basis
    if schedule is None or schedule.amount_type == "fixed":
        return core_forecasting.BASIS_FIXED
    return schedule.estimate_basis or core_forecasting.EstimateBasis.ROLLING_AVG_3.value


def statement_payment(schedule: Schedule | None, statement: InstanceStatement) -> Decimal:
    """What a recorded statement makes the payment (owed, positive; #674):
    its minimum due when the schedule pays the minimum and the statement
    says it, at most the schedule's amount when it pays a fixed sum, else
    the statement balance (decision 80)."""
    balance = Decimal(statement.statement_balance)
    payment = schedule.payment_amount if schedule is not None else None
    if (
        payment == core_cycles.PAYMENT_MINIMUM_DUE
        and statement.minimum_due is not None
        and Decimal(statement.minimum_due) > 0
    ):
        return Decimal(statement.minimum_due)
    if payment == core_cycles.PAYMENT_FIXED and schedule is not None and schedule.amount:
        return min(balance, abs(Decimal(schedule.amount)))
    return balance


def _statement_audit_shape(row: InstanceStatement) -> dict[str, Any]:
    shape = {
        "statement_balance": str(row.statement_balance),
        "statement_date": row.statement_date.isoformat() if row.statement_date else None,
        "source": row.source,
    }
    if row.minimum_due is not None:
        shape["minimum_due"] = str(row.minimum_due)
    return shape


@dataclass(frozen=True)
class RecordedStatement:
    """What ``record_statement_balance`` did: amounts are the schedule
    account's leg (the side the instance is listed and estimated from)."""

    tx: Transaction
    schedule: Schedule
    statement: InstanceStatement
    previous_amount: Decimal
    amount: Decimal
    # When the statement's closing date disagrees with the card's closing day
    # (or the card has none), what to set it to (#674). Never applied here.
    close_day_hint: str | None = None


def _card_leg(tx: Transaction) -> Posting | None:
    """The leg a card payment pays INTO: a credit card's, positive."""
    return next(
        (p for p in tx.postings if p.account.type == "credit_card" and Decimal(p.amount) > 0),
        None,
    )


def _statement_figure(statement_balance: Decimal) -> Decimal:
    """The statement balance as stored, or LedgerError: positive (owed, as
    printed) and at most 4 decimal places — refused, never rounded."""
    try:
        if not statement_balance.is_finite() or abs(statement_balance) >= Decimal(10) ** 16:
            raise LedgerError("statement_balance is out of range")
        if statement_balance != statement_balance.quantize(core.QUANT):
            raise LedgerError("statement_balance has more than 4 decimal places")
    except InvalidOperation as exc:
        raise LedgerError("statement_balance is out of range") from exc
    if statement_balance <= 0:
        raise LedgerError(
            "statement_balance is the amount owed as the statement prints it, so it is "
            "positive; when nothing is owed there is no payment: skip the instance "
            "(skip_instance) instead"
        )
    return core.quantize(statement_balance)


def _statement_instance(session: Session, *, card: Account, due_date: date_type) -> Transaction:
    """The live payment instance to ``card`` due nearest ``due_date``, within
    ``STATEMENT_DUE_WINDOW_DAYS``: an expected transfer of any schedule whose
    card leg is positive. An equally near pair is refused, never guessed."""
    candidates = list(
        session.execute(
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .join(Schedule, Schedule.id == Transaction.schedule_id)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.status == core.Status.EXPECTED.value,
                Transaction.superseded_by.is_(None),
                Schedule.counterparty_account_id.is_not(None),
                Posting.account_id == card.id,
                Posting.amount > 0,
            )
            .order_by(Transaction.date, Transaction.id)
        )
        .scalars()
        .unique()
    )
    if not candidates:
        raise LedgerError(
            f"{card.path} has no live payment instance to record a statement on; a payment "
            "schedule (a transfer to the card) materializes them"
        )
    near = [tx for tx in candidates if abs((tx.date - due_date).days) <= STATEMENT_DUE_WINDOW_DAYS]
    if not near:
        due = ", ".join(tx.date.isoformat() for tx in candidates[:5])
        raise LedgerError(
            f"no live payment to {card.path} is due within {STATEMENT_DUE_WINDOW_DAYS} days "
            f"of {due_date.isoformat()}; its live payments are due {due}"
        )
    best = min(abs((tx.date - due_date).days) for tx in near)
    tied = [tx for tx in near if abs((tx.date - due_date).days) == best]
    if len(tied) > 1:
        due = ", ".join(tx.date.isoformat() for tx in tied)
        raise LedgerError(
            f"{len(tied)} live payments to {card.path} are equally near "
            f"{due_date.isoformat()} ({due}); pass the due date of the one this statement "
            "is for"
        )
    return tied[0]


def record_statement_balance(
    session: Session,
    *,
    token: ApiToken,
    statement_balance: Decimal,
    statement_date: date_type | None = None,
    transaction_id: uuid.UUID | None = None,
    account_ref: str | None = None,
    due_date: date_type | None = None,
    minimum_due: Decimal | None = None,
) -> RecordedStatement:
    """Record a card statement balance against the payment it is due on
    (write scope, decision 80). The instance is addressed by
    ``transaction_id``, or by the card (``account_ref``) plus the statement's
    ``due_date`` — the live payment instance nearest it, within
    ``STATEMENT_DUE_WINDOW_DAYS``. Credit cards only: a loan payment is an
    ordinary override.

    The amount moves through the ordinary transfer edit
    (``ledger.update_transaction`` with the card's leg = the balance, decision
    78), which pins the instance and audits ``transaction.update``; the
    statement row is upserted with its provenance and audited
    ``schedule.statement_balance``.

    ``minimum_due`` (#674) is the statement's minimum payment: a schedule
    that pays the minimum takes it, one that pays a fixed sum takes at most
    that sum (``statement_payment``). A ``statement_date`` whose day differs
    from the card's closing day comes back as ``close_day_hint``; the
    closing day itself is never changed here."""
    _require_write(token, "recording a statement balance")
    if (transaction_id is None) == (account_ref is None):
        raise LedgerError("address the payment by transaction_id, or by account plus due_date")
    if account_ref is not None and due_date is None:
        raise LedgerError("due_date is required with account: the statement's payment due date")
    if transaction_id is not None and due_date is not None:
        raise LedgerError(
            "due_date addresses a payment by account; leave it out with transaction_id"
        )
    figure = _statement_figure(statement_balance)
    minimum = None
    if minimum_due is not None:
        try:
            if not minimum_due.is_finite() or minimum_due != minimum_due.quantize(core.QUANT):
                raise LedgerError("minimum_due has more than 4 decimal places")
        except InvalidOperation as exc:
            raise LedgerError("minimum_due is out of range") from exc
        if minimum_due < 0 or minimum_due > figure:
            raise LedgerError("minimum_due is between 0 and the statement balance")
        minimum = core.quantize(minimum_due)
    refuse_out_of_range(statement_date, "statement_date")
    if statement_date is not None and statement_date > clock.ledger_today():
        raise LedgerError(f"statement_date {statement_date.isoformat()} is in the future")

    if account_ref is not None:
        assert due_date is not None
        card = ledger_service.resolve_account(session, account_ref)
        if card.is_virtual or card.type != "credit_card":
            raise LedgerError(
                f"{card.path} is not a credit card: statement balances are recorded on card "
                "payments; override a loan payment with override_instance"
            )
        tx = _statement_instance(session, card=card, due_date=due_date)
    else:
        assert transaction_id is not None
        tx = ledger_service.get_transaction(session, transaction_id)
    if tx.schedule_id is None or not due_entries.is_plan(tx):
        raise LedgerError("not a live schedule instance")
    schedule = get_schedule(session, tx.schedule_id, lock=True)
    tx = ledger_service.lock_transaction(session, tx.id)
    if not due_entries.is_plan(tx):
        raise LedgerError("not a live schedule instance")
    card_leg = _card_leg(tx) if schedule.counterparty_account_id is not None else None
    if card_leg is None:
        raise LedgerError(
            "a statement balance is recorded only on a payment to a credit card; "
            "override this instance with override_instance"
        )
    if statement_date is not None and statement_date > tx.date:
        raise LedgerError(
            f"statement_date {statement_date.isoformat()} is after the payment's due date "
            f"{tx.date.isoformat()}"
        )

    def schedule_leg() -> Decimal:
        return next(Decimal(p.amount) for p in tx.postings if p.account_id == schedule.account_id)

    certainty_row = occurrences.remember(session, tx, reason="statement", actor=token.id)
    previous_amount = schedule_leg()
    prior = session.get(InstanceStatement, tx.id)
    before = _statement_audit_shape(prior) if prior is not None else None
    payment = statement_payment(
        schedule,
        InstanceStatement(statement_balance=figure, minimum_due=minimum),
    )
    if payment <= 0:
        raise LedgerError(
            "this statement asks for no payment (minimum due 0): skip the instance "
            "(skip_instance) instead"
        )
    ledger_service.update_transaction(
        session, tx_id=tx.id, token=token, amount=payment, account_ref=str(card_leg.account_id)
    )
    row = prior if prior is not None else InstanceStatement(transaction_id=tx.id)
    row.statement_balance = figure
    row.minimum_due = minimum
    row.statement_date = statement_date
    row.source = "human" if token.kind == "session" else "agent"
    row.recorded_by = token.id
    row.recorded_at = datetime.now(UTC)
    session.add(row)
    session.flush()
    amount = schedule_leg()
    occurrences.set_evidence(
        certainty_row,
        "amount",
        occurrences.Evidence(
            state="confirmed",
            source="statement",
            as_of=statement_date or clock.ledger_today(),
            note="Recorded card statement balance",
        ),
        amount,
        token,
    )
    audit.record(
        session,
        actor_token_id=token.id,
        action="schedule.statement_balance",
        entity_type="transaction",
        entity_id=tx.id,
        before=before,
        after={
            **_statement_audit_shape(row),
            "previous_amount": str(previous_amount),
            "amount": str(amount),
        },
    )
    return RecordedStatement(
        tx=tx,
        schedule=schedule,
        statement=row,
        previous_amount=previous_amount,
        amount=amount,
        close_day_hint=_close_day_hint(session, card_leg.account_id, statement_date),
    )


def _close_day_hint(
    session: Session, card_id: uuid.UUID, statement_date: date_type | None
) -> str | None:
    """Whether a recorded statement's closing date agrees with the card's
    closing day (#674): None when it does, when no date was given or when the
    card has no closing day; else what to set (a month shorter than the
    closing day closes on its last day)."""
    if statement_date is None:
        return None
    card = session.get(Account, card_id)
    if card is None:
        return None
    if card.statement_close_day is None:
        # A card without one is not using the statement cycle; the date still
        # feeds the suggestion (cycles.suggest_close_day).
        return None
    expected = core_cycles.close_date(
        statement_date.year, statement_date.month, card.statement_close_day
    )
    if expected == statement_date:
        return None
    return (
        f"this statement closed on {statement_date.isoformat()}, but {card.path}'s "
        f"statement_close_day is {card.statement_close_day}: set it to {statement_date.day} "
        "if the issuer moved the cycle"
    )


def _rule_category(session: Session, schedule: Schedule, amount: Decimal) -> Account:
    """The category leg a flat schedule's instance books to: its template,
    else the uncategorized placeholder for the amount's direction."""
    category_ref = (str(schedule.category_path) if schedule.category_path else None) or (
        "expenses.uncategorized" if amount < 0 else "income.uncategorized"
    )
    try:
        return ledger_service.resolve_account(session, category_ref)
    except NotFoundError:
        from purser.feed.importer import _uncategorized

        return _uncategorized(session, income=amount > 0)


def materialize_schedule(
    session: Session,
    schedule: Schedule,
    *,
    horizon_days: int = MATERIALIZE_HORIZON_DAYS,
    actor_token_id: uuid.UUID | None = None,
    enter_due: bool = True,
) -> int:
    """Create expected instances on the rolling horizon. Idempotent on
    (schedule, occurrence_date) across every status — a matched (voided)
    or skipped slot is never re-created; only a released slot (NULL) is."""
    schedule = get_schedule(session, schedule.id, lock=True)
    if schedule.status != "active":
        return 0
    occurrences.lock_slots(session, schedule.id)
    account = session.get(Account, schedule.account_id)
    assert account is not None
    if account.closed_at is not None:
        return 0  # a closed account accepts no new expected instances (DESIGN §3.4)
    today = clock.ledger_today()
    # A one-time schedule makes its one instance even on a date before today:
    # it waits as a late instance (decision 211). A repeating rule starts today.
    once = core_forecasting.is_once(schedule.rrule)
    due_dates = core_forecasting.expand_rrule(
        schedule.rrule,
        dtstart=schedule.dtstart,
        start=min(schedule.dtstart, today) if once else today,
        end=today + timedelta(days=horizon_days),
    )
    payee_name = _rule_payee_name(session, schedule)
    plan = cycles_service.plan_schedule(session, schedule)
    flat_amount = _instance_amount(session, schedule) if plan is None else Decimal(0)
    _refresh_estimates(session, schedule, flat_amount, actor_token_id=actor_token_id)
    taken = {
        row
        for row in session.execute(
            select(Transaction.occurrence_date).where(
                Transaction.schedule_id == schedule.id,
                Transaction.occurrence_date.is_not(None),
            )
        ).scalars()
    }
    created = 0
    for due in due_dates:
        if due in taken:
            continue
        amount = slot_amount(session, schedule, due, plan) if plan is not None else flat_amount
        if amount == 0:
            continue  # estimated schedule with no history and no fallback yet
        if schedule.counterparty_account_id is not None:
            # Two-leg expected transfer (#232): amount is the schedule
            # account's leg, so a negative amount flows OUT to the counterparty.
            outgoing, incoming = (
                (account.id, schedule.counterparty_account_id)
                if amount < 0
                else (schedule.counterparty_account_id, account.id)
            )
            created_tx = ledger_service.create_transfer(
                session,
                from_account_ref=str(outgoing),
                to_account_ref=str(incoming),
                amount=abs(amount),
                date=due,
                description=schedule.name,
                requested_status=core.Status.EXPECTED,
                origin=core.Origin.RULE,
                token=None,
                schedule_id=schedule.id,
                occurrence_date=due,
            )
            memos.from_schedule(session, created_tx, schedule.memo)
            occurrences.ensure(session, created_tx)
            created += 1
            continue
        category = _rule_category(session, schedule, amount)
        created_tx = ledger_service.create_flat_transaction(
            session,
            account_ref=str(account.id),
            category_ref=str(category.id),
            amount=amount,
            date=due,
            payee_name=payee_name,
            description=schedule.name,
            requested_status=core.Status.EXPECTED,
            origin=core.Origin.RULE,
            token=None,
            schedule_id=schedule.id,
            occurrence_date=due,
        )
        memos.from_schedule(session, created_tx, schedule.memo)
        occurrences.ensure(session, created_tx)
        created += 1
    if enter_due and schedule.autopost_policy == "auto_post":
        due_entries.promote_schedules(session, today=today, schedule_ids=[schedule.id])
    refresh_next_due(session, schedule)
    return created


def refresh_entry_amount(session: Session, schedule: Schedule, tx: Transaction) -> None:
    """Refresh an unpinned estimate before this row leaves the schedule."""
    if tx.schedule_pinned_at is not None or tx.occurrence_date is None:
        return
    if schedule.amount_type != "estimated" and schedule.payment_amount is None:
        return
    leg = next((leg for leg in tx.postings if leg.account_id == schedule.account_id), None)
    if leg is None or session.get(InstanceStatement, tx.id) is not None:
        return
    old = Decimal(leg.amount)
    evidence = occurrences.ensure(session, tx)
    if occurrences.held(evidence, "amount", old):
        return
    new = slot_amount(session, schedule, tx.occurrence_date)
    if new and new != old:
        _set_instance_amount(session, tx, new, schedule.account_id)
        evidence.amount_overridden = False
        audit.record(
            session,
            actor_token_id=None,
            action="schedule.refresh",
            entity_type="schedule",
            entity_id=schedule.id,
            after={"instances": [{"transaction_id": str(tx.id), "from": str(old), "to": str(new)}]},
        )


def resize_card_payments(
    session: Session, card: Account, *, actor_token_id: uuid.UUID | None
) -> int:
    """After a card's closing day changes (#674): every active schedule that
    pays the card and sizes its payments from the statement cycle refreshes
    its live instances and materializes, so the forecast moves at once rather
    than at the next nightly run. Returns the schedules touched."""
    schedules = list(
        session.execute(
            select(Schedule)
            .where(
                Schedule.status == "active",
                Schedule.counterparty_account_id == card.id,
                Schedule.payment_amount.is_not(None),
            )
            .order_by(Schedule.id)
        ).scalars()
    )
    for schedule in schedules:
        materialize_schedule(session, schedule, actor_token_id=actor_token_id, enter_due=False)
    if schedules:
        due_entries.promote_schedules(
            session,
            today=clock.ledger_today(),
            schedule_ids=[schedule.id for schedule in schedules],
        )
    return len(schedules)


def materialize_all(session: Session) -> dict[str, int]:
    schedules = session.scalars(
        select(Schedule).where(Schedule.status == "active").order_by(Schedule.id)
    ).all()
    created = sum(materialize_schedule(session, s, enter_due=False) for s in schedules)
    # Finish taking schedule locks before entry takes the balance watermark.
    due_entries.promote_schedules(session, today=clock.ledger_today())
    return {"instances_created": created}


def materialize_all_job() -> None:
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        materialize_all(session)
        session.commit()


# ---------------------------------------------------------------------------
# Recurrence detection over history (proposes, never activates)
# ---------------------------------------------------------------------------


LIABILITY_TYPES = ("credit_card", "loan")
DETECTOR = "recurrence_v2"
DETECTOR_VERSION = 4  # #1189: latest/basis amounts, month-end day, uncapped figures


@dataclass
class _Group:
    """One (account, counterparty) pattern candidate, seen through the
    account's leg (#234): every occurrence is that leg's amount."""

    account: Account
    counterparty: Account | None
    payee: Payee | None
    occurrences: list[core_recurrence.Occurrence] = field(default_factory=list)
    categories: Counter[str] = field(default_factory=Counter)

    @property
    def key(self) -> str:
        if self.counterparty is not None:
            return f"acct:{self.counterparty.id}"
        assert self.payee is not None
        return f"payee:{self.payee.name_bidx}"

    @property
    def display_name(self) -> str:
        if self.payee is not None:
            return self.payee.name
        assert self.counterparty is not None
        return self.counterparty.name


def _history_rows(session: Session, since: date_type) -> list[Transaction]:
    """Live bank-shaped history: pending/posted rows that are not schedule
    instances. Merged transfers (two real legs, any origin) ride along —
    the perspective-leg view is what makes them detectable (#232/#234).

    A securities trade's cash is not a bill (decision 103): neither the
    trade's own row nor any row of the chain a trade linked as its cash may
    make a recurrence. Corrected originals are left out for every row (#420),
    and so is a void's zero head (decision 174).

    Nor is income a same-day trade spends (#1189): on a brokerage account, a
    one-sided money-in row (a dividend) is left out when a securities-trade
    row on that account and day spends exactly its amount (a reinvestment).
    The pair nets to zero cash, so a schedule for the income alone would
    forecast money that never stays in the account."""
    reversed_ids = select(Transaction.reverses_id).where(Transaction.reverses_id.is_not(None))
    trade_cash = ledger_service.trade_cash_lineage_ids().subquery("trade_cash")
    securities_rows = (
        select(Posting.transaction_id)
        .join(Account, Account.id == Posting.account_id)
        .where(Account.path == ledger_service.SECURITIES_PATH)
    )
    spent = {
        (account_id, day, -Decimal(amount))
        for account_id, day, amount in session.execute(
            select(Posting.account_id, Transaction.date, Posting.amount)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                Account.type == "brokerage",
                Posting.amount < 0,
                Transaction.id.in_(securities_rows),
                Transaction.status.in_(["pending", "posted"]),
                Transaction.superseded_by.is_(None),
                Transaction.id.not_in(reversed_ids),
                Transaction.date >= since,
                ~voids.voided_clause(),
            )
        )
    }

    def spent_by_a_trade(tx: Transaction) -> bool:
        real = [p for p in tx.postings if not p.account.is_virtual]
        return (
            len(real) == 1
            and real[0].account.type == "brokerage"
            and Decimal(real[0].amount) > 0
            and (real[0].account_id, tx.date, Decimal(real[0].amount)) in spent
        )

    rows = session.execute(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            Transaction.status.in_(["pending", "posted"]),
            Transaction.superseded_by.is_(None),
            Transaction.schedule_id.is_(None),
            Transaction.id.not_in(reversed_ids),
            Transaction.date >= since,
            ~exists().where(trade_cash.c.id == Transaction.id),
            # A void's zero head teaches no estimate (decision 174).
            ~voids.voided_clause(),
        )
    ).scalars()
    return [tx for tx in rows if not spent_by_a_trade(tx)]


def _group_history(
    session: Session,
    rows: list[Transaction],
    *,
    only_account_id: uuid.UUID | None,
    only_counterparty: Account | None,
) -> dict[tuple[uuid.UUID, str], _Group]:
    from purser import rules as rules_service

    groups: dict[tuple[uuid.UUID, str], _Group] = {}
    payee_cache: dict[uuid.UUID, Payee] = {}

    def resolved_payee(tx: Transaction) -> Payee | None:
        if tx.payee_id is None:
            return None
        target = rules_service.resolve_payee_id(session, tx.payee_id)
        assert target is not None
        if target not in payee_cache:
            row = session.get(Payee, target)
            assert row is not None
            payee_cache[target] = row
        return payee_cache[target]

    for tx in rows:
        if ledger_service.has_system_leg(tx.postings):
            continue  # a securities trade's cash is not a bill (decision 103)
        real = [p for p in tx.postings if not p.account.is_virtual]
        virtual = [p for p in tx.postings if p.account.is_virtual]
        if len(real) == 2:
            payer = min(real, key=lambda p: Decimal(p.amount))
            other = next(p for p in real if p.id != payer.id)
            account, counterparty, payee = payer.account, other.account, None
            leg = payer
        elif len(real) == 1:
            leg = real[0]
            account = leg.account
            payee = resolved_payee(tx)
            counterparty = None
            if only_counterparty is not None:
                # The liability-added scan (#234): a one-sided OUTFLOW whose
                # payee names the new account is a payment to it that has not
                # been linked yet — treat it as a transfer to that counterparty.
                text = payee.name if payee is not None else (tx.description or "")
                if Decimal(leg.amount) >= 0 or not core_matching.mentions_counterparty(
                    text, only_counterparty.name, loose=True
                ):
                    continue
                counterparty, payee = only_counterparty, None
            elif payee is None:
                continue
        else:
            continue
        if only_account_id is not None and account.id != only_account_id:
            continue
        if only_counterparty is not None and (
            counterparty is None or counterparty.id != only_counterparty.id
        ):
            continue
        if counterparty is not None:
            group_key = (account.id, f"acct:{counterparty.id}")
        else:
            assert payee is not None
            group_key = (account.id, f"payee:{payee.name_bidx}")
        group = groups.get(group_key)
        if group is None:
            group = groups[group_key] = _Group(
                account=account, counterparty=counterparty, payee=payee
            )
        group.occurrences.append(
            core_recurrence.Occurrence(
                date=tx.date, amount=Decimal(leg.amount), transaction_id=tx.id
            )
        )
        if len(virtual) == 1:
            group.categories[str(virtual[0].account.path)] += 1
    return groups


def _draft_and_evidence(
    group: _Group, detected: core_recurrence.Detected
) -> tuple[Any, dict[str, Any]]:
    """The draft and evidence of one detected pattern, every figure read from
    the detector's per-day ``series`` (#1189). A fixed draft is the latest
    charge (the median of 120.00 and 126.00 was never charged); an estimated
    one is what its basis gives on the day the schedule is created: with no
    matched history yet, ``legacy_estimate`` falls back to the draft amount,
    so a ``rolling_avg_3`` draft is the average of the last three
    occurrences. A ``counterparty_balance`` draft keeps the median: the
    card's reported balance, not the draft, sizes that schedule."""
    from purser import suggestions as suggestions_service

    series = detected.series
    amount_type = "fixed" if detected.price_changed else detected.amount_type
    if amount_type == "estimated":
        basis = (
            core_forecasting.EstimateBasis.COUNTERPARTY_BALANCE
            if group.counterparty is not None and group.counterparty.type == "credit_card"
            else core_forecasting.EstimateBasis.ROLLING_AVG_3
        )
        amount = (
            detected.typical_amount
            if basis is core_forecasting.EstimateBasis.COUNTERPARTY_BALANCE
            else core_forecasting.estimate_amount(
                basis, [o.amount for o in reversed(series)], detected.typical_amount
            )
        )
        estimate_basis: str | None = basis.value
    else:
        amount, estimate_basis = detected.latest_amount, None
    category = group.categories.most_common(1)[0][0] if group.categories else None
    draft = suggestions_service.ScheduleDraft(
        name=group.display_name,
        account=group.account.path,
        counterparty_account=group.counterparty.path if group.counterparty else None,
        rrule=detected.rrule,
        dtstart=detected.dtstart,
        amount_type=amount_type,
        amount=amount,
        estimate_basis=estimate_basis,
        payee=group.payee.name if group.payee else None,
        category=category if group.counterparty is None else None,
    )
    earlier = [o.amount for o in series[:-1]]
    evidence: dict[str, Any] = {
        # The latest occurrences listed (the response budget); the count,
        # the first and the last describe the whole series.
        "occurrences": [
            {
                "date": o.date.isoformat(),
                "amount": str(o.amount),
                "transaction_id": str(o.transaction_id) if o.transaction_id else None,
            }
            for o in series[-suggestions_service.EVIDENCE_OCCURRENCES_CAP :]
        ],
        "count": len(series),
        "first": series[0].date.isoformat(),
        "last": series[-1].date.isoformat(),
        "cadence": detected.cadence,
        "period_days": detected.period_days,
        "gaps": {
            "median_days": detected.gaps.median_days,
            "in_bucket": detected.gaps.in_bucket,
            "misses": detected.gaps.misses,
            "out_of_bucket": detected.gaps.out_of_bucket,
        },
        "amount": {
            "typical": str(detected.typical_amount),
            "latest": str(detected.latest_amount),
            "price_changed": detected.price_changed,
            "low": str(detected.amount_low),
            "high": str(detected.amount_high),
            "earlier_low": str(min(earlier)) if earlier else None,
            "earlier_high": str(max(earlier)) if earlier else None,
            "cv": str(detected.amount_cv),
        },
    }
    if group.counterparty is None and group.account.type in ("loan", "brokerage"):
        evidence["warning"] = (
            "This pattern is on a loan or investment account. Verify it is a cash movement, "
            "not an internal allocation, and check the other account before creating a schedule."
        )
    return draft, evidence


def _settled_by_schedules(session: Session, since: date_type) -> set[uuid.UUID]:
    """The history rows a schedule's occurrence settled (#1458, decision
    400): the bank row of each confirmed match to a schedule occurrence dated
    ``since`` or later, followed to the row that carries it now. Settling a
    split-line occurrence corrects the bank row into the schedule's split, so
    the row detection reads is the correction's head."""
    expected = aliased(Transaction)
    posted = aliased(Transaction)
    settled = list(
        session.execute(
            select(Match.posted_id)
            .join(expected, expected.id == Match.expected_id)
            .join(posted, posted.id == Match.posted_id)
            .where(
                Match.state == "confirmed",
                expected.schedule_id.is_not(None),
                posted.date >= since,
            )
        ).scalars()
    )
    return set(chain_heads(session, settled).values()) if settled else set()


def detect_schedules(
    session: Session,
    *,
    actor_token_id: uuid.UUID | None,
    account_ref: str | None = None,
    counterparty: Account | None = None,
    source: str = "detected",
) -> list[Suggestion]:
    """Recurring (account, counterparty) patterns in history become schedule
    SUGGESTIONS (#233/#234) — never schedules. One-sided rows group by
    alias-resolved payee, merged transfers by the other real account (proposed
    once, on the payer's side). Re-running refreshes open rows; rejected
    patterns and covered pairs are skipped by the fingerprint memory, and so
    is a pattern one of whose rows a schedule's occurrence settled.
    ``counterparty`` narrows the scan to payments to that account (the
    liability-added hook), ``account_ref`` to one account."""
    from purser import suggestions as suggestions_service

    today = clock.ledger_today()
    only_account = (
        ledger_service.resolve_account(session, account_ref) if account_ref is not None else None
    )
    since = today - timedelta(days=DETECTION_LOOKBACK_DAYS)
    rows = _history_rows(session, since)
    # A pattern a schedule already settles is that schedule's, whoever the
    # rows name: a split-line schedule has no counterparty, and the bank's
    # payee need not be the schedule's (#1458, decision 400).
    settled = _settled_by_schedules(session, since)
    groups = _group_history(
        session,
        rows,
        only_account_id=only_account.id if only_account is not None else None,
        only_counterparty=counterparty,
    )
    touched: list[Suggestion] = []
    for (account_id, key), group in groups.items():
        if any(o.transaction_id in settled for o in group.occurrences):
            continue
        fingerprint = suggestions_service.schedule_fingerprint(account_id, key)
        if suggestions_service.is_suppressed(
            session,
            fingerprint=fingerprint,
            account_id=account_id,
            counterparty_account_id=group.counterparty.id if group.counterparty else None,
            payee_id=group.payee.id if group.payee else None,
        ):
            continue
        detected = core_recurrence.detect(group.occurrences, today=today)
        if detected is None:
            continue
        draft, evidence = _draft_and_evidence(group, detected)
        row, _created = suggestions_service.upsert_schedule_suggestion(
            session,
            draft=draft,
            source=source,
            fingerprint=fingerprint,
            subject_account_id=account_id,
            subject_payee_id=group.payee.id if group.payee else None,
            counterparty_account_id=group.counterparty.id if group.counterparty else None,
            evidence=evidence,
            confidence=detected.confidence,
            detector=DETECTOR,
            detector_version=DETECTOR_VERSION,
            actor_token_id=actor_token_id,
        )
        touched.append(row)
    suggestions_service.withdraw_missing_schedules(
        session,
        fingerprints={row.fingerprint for row in touched},
        account_id=only_account.id if only_account is not None else None,
        counterparty_id=counterparty.id if counterparty is not None else None,
        actor_token_id=actor_token_id,
    )
    return touched


def detect_for_new_liability(
    session: Session, account: Account, *, actor_token_id: uuid.UUID | None
) -> list[Suggestion]:
    """The liability-added hook (#234): a new card or loan is a strong signal
    that payments to it already sit in the other accounts' history — merged
    transfers to it, or one-sided rows whose payee names it. Emits
    ``source='account_added'`` suggestions; never activates anything; quiet
    when the history is thin (the nightly detector catches it later)."""
    if account.is_virtual or account.type not in LIABILITY_TYPES:
        return []
    return detect_schedules(
        session, actor_token_id=actor_token_id, counterparty=account, source="account_added"
    )


def detect_job() -> None:
    """Nightly: after matching/auto-link (06:45) and materialize (07:00).
    The same pass withdraws rule cards whose evidence is gone (decision 234)."""
    from purser import suggestions as suggestions_service
    from purser.db import get_sessionmaker

    with get_sessionmaker()() as session:
        detect_schedules(session, actor_token_id=None)
        suggestions_service.withdraw_rule_cards_without_evidence(session, actor_token_id=None)
        session.commit()


# ---------------------------------------------------------------------------
# Forecast
# ---------------------------------------------------------------------------


# The bases whose amount the rule estimates from history (#247): only these
# carry a range band. fixed, override and statement amounts are known.
_ESTIMATED_BASES = frozenset(
    [
        *(b.value for b in core_forecasting.EstimateBasis),
        core_cycles.BASIS_STATEMENT_AVERAGE,
        core_cycles.BASIS_SAME_CYCLE_LAST_YEAR,
    ]
)


def _cached_estimate(
    session: Session, schedule: Schedule, cache: dict[uuid.UUID, ScheduleEstimate]
) -> ScheduleEstimate:
    if schedule.id not in cache:
        cache[schedule.id] = schedule_estimate(session, schedule)
    return cache[schedule.id]


def _cached_plan(
    session: Session,
    schedule: Schedule,
    cache: dict[uuid.UUID, "cycles_service.SchedulePlan | None"],
) -> "cycles_service.SchedulePlan | None":
    if schedule.id not in cache:
        cache[schedule.id] = cycles_service.plan_schedule(session, schedule)
    return cache[schedule.id]


def _estimate_band(
    estimate: ScheduleEstimate, amount: Decimal, *, counterparty_side: bool
) -> tuple[Decimal, Decimal] | None:
    """The band of an estimated occurrence (#247, decision 85): its settled
    history plus ``amount`` (the schedule account's leg), seen from the
    forecast account — the counterparty of a transfer receives the negation,
    so its band is negated and its ends swapped."""
    band = core_forecasting.estimate_range(estimate.actuals, amount)
    if band is None or not counterparty_side:
        return band
    return -band[1], -band[0]


def _line_schedules(account: Account) -> Any:
    """SQL: the schedules with a split line on ``account`` (decision 308)."""
    return select(ScheduleLine.schedule_id).where(ScheduleLine.account_id == account.id)


def _line_items(
    schedule: Schedule,
    account: Account,
    on: date_type,
    *,
    projected: bool,
    transaction_id: uuid.UUID | None = None,
    label: str | None = None,
    occurrence_date: date_type | None = None,
    payee: str | None = None,
) -> list[core_forecasting.ExpectedItem]:
    """What a planned occurrence of ``schedule`` books on ``account``
    through its ``[Account]`` lines (decision 308): each line's amount
    negated (the flat form's sign is the schedule account's), from the
    current template, dated on the occurrence."""
    return [
        core_forecasting.ExpectedItem(
            date=on,
            amount=-core.quantize(line.amount),
            label=label or schedule.name,
            transaction_id=transaction_id,
            projected=projected,
            basis=core_forecasting.BASIS_FIXED,
            schedule_id=schedule.id,
            occurrence_date=occurrence_date,
            payee=payee,
        )
        for line in schedule.lines
        if line.account_id == account.id and line.amount != 0
    ]


def _projected_items(
    session: Session,
    account: Account,
    *,
    start: date_type,
    end: date_type,
    estimates: dict[uuid.UUID, ScheduleEstimate] | None = None,
) -> tuple[list[core_forecasting.ExpectedItem], int]:
    """Rule occurrences beyond what is materialized (#235): every active
    schedule touching the account (either side of a transfer), expanded on the
    fly for slots in [start, end] that hold no instance of ANY status — a
    matched or skipped slot stays silent, a released one comes back. Returns
    the items and the count of active schedules touching the account. An
    estimated schedule's occurrences carry its range band (#247);
    ``estimates`` caches one estimate per schedule across the forecast."""
    cache: dict[uuid.UUID, ScheduleEstimate] = {} if estimates is None else estimates
    schedules = list(
        session.execute(
            select(Schedule).where(
                Schedule.status == "active",
                or_(
                    Schedule.account_id == account.id,
                    Schedule.counterparty_account_id == account.id,
                    Schedule.id.in_(_line_schedules(account)),
                ),
            )
        ).scalars()
    )
    items: list[core_forecasting.ExpectedItem] = []
    for schedule in schedules:
        own_side = account.id in (schedule.account_id, schedule.counterparty_account_id)
        taken = {
            row
            for row in session.execute(
                select(Transaction.occurrence_date).where(
                    Transaction.schedule_id == schedule.id,
                    Transaction.occurrence_date.is_not(None),
                )
            ).scalars()
        }
        estimate = _cached_estimate(session, schedule, cache)
        plan = cycles_service.plan_schedule(session, schedule, through=end)
        if plan is None and estimate.amount == 0:
            continue
        # The forecast sees the schedule through THIS account's leg: the
        # counterparty of a transfer schedule receives what the payer sends.
        counterparty_side = schedule.counterparty_account_id == account.id
        # Slot evidence (#518) annotates certainty only; amount and basis stay the rule's.
        evidence = occurrences.live_slots(session, schedule.id)
        for slot in core_forecasting.expand_rrule(
            schedule.rrule, dtstart=schedule.dtstart, start=start, end=end
        ):
            if slot in taken:
                continue
            # A cycle-sized card payment sizes each slot on its own (#674).
            rule_amount = (
                slot_amount(session, schedule, slot, plan) if plan is not None else estimate.amount
            )
            if rule_amount == 0:
                continue
            if not own_side:
                items.extend(
                    _line_items(
                        schedule,
                        account,
                        slot,
                        projected=True,
                        occurrence_date=slot,
                        payee=schedule.payee.name if schedule.payee else None,
                    )
                )
                continue
            amount = -rule_amount if counterparty_side else rule_amount
            basis = instance_basis(
                schedule, None, None, plan_basis=plan.basis(slot) if plan is not None else None
            )
            band = (
                _estimate_band(estimate, rule_amount, counterparty_side=counterparty_side)
                if basis in _ESTIMATED_BASES
                else None
            )
            detail = occurrences.projected(schedule, slot, rule_amount, evidence.get(slot))
            items.append(
                core_forecasting.ExpectedItem(
                    date=slot,
                    amount=amount,
                    label=schedule.name,
                    projected=True,
                    certainty={
                        **occurrences.perspective(detail, reverse=counterparty_side),
                        "slot": occurrences.slot_ref(schedule, slot, None),
                    },
                    basis=basis,
                    range=band,
                    schedule_id=schedule.id,
                    occurrence_date=slot,
                    payee=schedule.payee.name if schedule.payee else None,
                )
            )
    return items, len(schedules)


FORECAST_MAX_DAYS = 365


def validate_horizon(days: int) -> int:
    """The ONE forecast-horizon check (#354, decision 77): 1..365 days.

    ``forecast_balance``, the ``purser://forecast`` resource and
    ``forecast_account`` itself run it, and REST bounds ``days`` by the same
    constant, so every horizon the tool accepts is one the resource serves —
    a ``daily_uri`` it hands out always resolves (the #289 rule)."""
    if isinstance(days, bool) or not 1 <= days <= FORECAST_MAX_DAYS:
        raise LedgerError(f"days must be 1..{FORECAST_MAX_DAYS}, got {days}")
    return days


@dataclass
class ForecastItems:
    """What a forecast counts for one account from ``today`` through ``end``
    (#706: budgets read the same enumeration, so budget and forecast agree)."""

    items: list[core_forecasting.ExpectedItem]
    instances: int
    projected: int
    schedules_active: int
    matches_pending: int
    matches_pending_net: Decimal


def forecast_items(
    session: Session, account: Account, *, today: date_type, end: date_type
) -> ForecastItems:
    """The forecast's occurrence enumeration for ``account``: its live
    expected rows dated on or before ``end`` (an overdue one included, landing
    today), less those settled pending confirmation, plus the rules' projected
    slots in [today, end] that hold no instance of any status (a matched or
    skipped slot stays silent). ``forecast_account`` folds these into the
    balance line; budgets sum them per category (#706)."""
    rows = list(
        session.execute(
            select(Transaction)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .options(selectinload(Transaction.postings), selectinload(Transaction.payee))
            .where(
                Transaction.status == "expected",
                Transaction.superseded_by.is_(None),
                Posting.account_id == account.id,
                Transaction.date <= end,
            )
            .distinct()
        ).scalars()
    )
    from purser import matching as matching_service

    # Settled pending confirmation (decision 76): an instance whose open
    # proposal names a live bank row on this account is already in the
    # opening balance through that row, so it stays out of the line — what
    # confirming the match would do — and is counted in coverage instead.
    settled = matching_service.proposed_settlements(
        session, account_id=account.id, expected_ids=[tx.id for tx in rows]
    )
    matches_pending = 0
    matches_pending_net = Decimal(0)
    # Each event says where its amount came from (decision 80).
    schedule_ids = {tx.schedule_id for tx in rows if tx.schedule_id is not None}
    owners = (
        {
            s.id: s
            for s in session.execute(
                select(Schedule).where(Schedule.id.in_(schedule_ids))
            ).scalars()
        }
        if schedule_ids
        else {}
    )
    statements = statements_for(session, rows)
    # One estimate per schedule, shared with the projected occurrences (#247),
    # and one statement-cycle plan per cycle-sized schedule (#674).
    estimates: dict[uuid.UUID, ScheduleEstimate] = {}
    plans: dict[uuid.UUID, cycles_service.SchedulePlan | None] = {}
    items = []
    for tx in rows:
        leg = next((p for p in tx.postings if p.account_id == account.id), None)
        if leg is None:
            continue
        if tx.id in settled:
            matches_pending += 1
            matches_pending_net += Decimal(leg.amount)
            continue
        owner = owners.get(tx.schedule_id) if tx.schedule_id and tx.entry_terms is None else None
        detail = occurrences.describe(session, tx) if owner is not None else None
        plan = _cached_plan(session, owner, plans) if owner is not None else None
        basis = instance_basis(
            owner,
            tx,
            statements.get(tx.id),
            detail=detail,
            plan_basis=(
                plan.basis(tx.occurrence_date)
                if plan is not None and tx.occurrence_date is not None
                else None
            ),
        )
        band = None
        if (
            owner is not None
            and basis in _ESTIMATED_BASES
            and detail is not None
            and detail["amount_estimated"]
        ):
            own_leg = next((p for p in tx.postings if p.account_id == owner.account_id), None)
            if own_leg is not None:
                band = _estimate_band(
                    _cached_estimate(session, owner, estimates),
                    Decimal(own_leg.amount),
                    counterparty_side=owner.account_id != account.id,
                )
        items.append(
            core_forecasting.ExpectedItem(
                date=tx.date,
                amount=Decimal(leg.amount),
                label=tx.description or (tx.payee.name if tx.payee else "expected"),
                transaction_id=tx.id,
                certainty=(
                    occurrences.perspective(detail, reverse=owner.account_id != account.id)
                    if owner is not None and detail is not None
                    else None
                ),
                basis=basis,
                range=band,
                schedule_id=tx.schedule_id,
                occurrence_date=tx.occurrence_date,
                payee=tx.payee.name if tx.payee else None,
            )
        )
    # A planned occurrence on another account books its [Account] lines
    # here (decision 308); entered, it is a split counted in the balance.
    planned = session.execute(
        select(Transaction)
        .options(selectinload(Transaction.payee))
        .where(
            Transaction.schedule_id.in_(_line_schedules(account)),
            Transaction.status == "expected",
            Transaction.entry_terms.is_(None),
            Transaction.superseded_by.is_(None),
            Transaction.date <= end,
        )
        .order_by(Transaction.date, Transaction.id)
    ).scalars()
    line_owners: dict[uuid.UUID, Schedule] = {}
    for tx in planned:
        assert tx.schedule_id is not None
        if tx.schedule_id not in line_owners:
            line_owners[tx.schedule_id] = session.get_one(Schedule, tx.schedule_id)
        items.extend(
            _line_items(
                line_owners[tx.schedule_id],
                account,
                tx.date,
                projected=False,
                transaction_id=tx.id,
                label=tx.description or (tx.payee.name if tx.payee else None),
                occurrence_date=tx.occurrence_date,
                payee=tx.payee.name if tx.payee else None,
            )
        )
    instances = len(items)
    # Honour the horizon (#235): slots past MATERIALIZE_HORIZON_DAYS have no
    # rows yet, so the rules are expanded on the fly for them.
    projected, schedules_active = _projected_items(
        session, account, start=today, end=end, estimates=estimates
    )
    items.extend(projected)
    return ForecastItems(
        items=items,
        instances=instances,
        projected=len(projected),
        schedules_active=schedules_active,
        matches_pending=matches_pending,
        matches_pending_net=matches_pending_net,
    )


def forecast_account(
    session: Session, *, account_ref: str, horizon_days: int = 30, today: date_type | None = None
) -> dict[str, Any]:
    """``today``: the ledger day a caller already read (a chart read reads
    it once for history and forecast); the ledger day otherwise."""
    validate_horizon(horizon_days)
    account = ledger_service.resolve_account(session, account_ref)
    today = today or clock.ledger_today()
    # Start where the register headline says the account is (decision 50):
    # the LIVE postings basis plus the holdings overlay. The basis
    # stays live rather than balance_asof(today) on purpose — a future-dated
    # pending row is not an `expected` row, so it never appears in the event
    # loop below; dropping it from the opening balance too would erase it
    # from the projection entirely.
    balance = networth_service.reported_balances(session, [account.id])[account.id].balance
    from purser import matching

    pending_adjustments = [
        posting.amount
        for _, tx, eligible in matching.pending_transfer_proposals(session, account_id=account.id)
        if eligible
        for posting in tx.postings
        if posting.account_id == account.id
    ]
    # Both rows already count in the live basis. Project what accepting
    # the proposal would do by removing the pending transfer's own leg.
    pending_net = sum(pending_adjustments, Decimal(0))
    balance -= pending_net
    end = today + timedelta(days=horizon_days)
    counted = forecast_items(session, account, today=today, end=end)
    result = core_forecasting.forecast_balance(
        start_balance=balance,
        start=today,
        horizon_days=horizon_days,
        items=counted.items,
        min_balance=account.min_balance,
        check_floor=account.type != "credit_card",
    )
    from purser import suggestions as suggestions_service

    coverage: dict[str, Any] = {
        "schedules_active": counted.schedules_active,
        "instances": counted.instances,
        "projected": counted.projected,
        "suggestions_open": suggestions_service.open_count(
            session, account_id=account.id, kind=suggestions_service.KIND_SCHEDULE
        ),
        "matches_pending": counted.matches_pending + len(pending_adjustments),
    }
    # A Decimal, present only when nonzero: each surface serializes it the
    # way it serializes money (guardrail 1) and omits it otherwise.
    matches_pending_net = counted.matches_pending_net + pending_net
    if matches_pending_net != 0:
        coverage["matches_pending_net"] = matches_pending_net
    return {
        "account_path": account.path,
        "account_id": account.id,
        "account_type": account.type,
        "forecast": result,
        "coverage": coverage,
    }


def shortfall_scan_job() -> None:
    """Scan the 30-day point forecast for cash floors and card limits."""
    from purser.db import get_sessionmaker
    from purser.feed.sync_window import start_forecast_snapshot
    from purser.ledger.accounts import FLOOR_TYPES

    violations: list[tuple[uuid.UUID, dict[str, str]]] = []
    with get_sessionmaker()() as session:
        start_forecast_snapshot(session, wait=True)
        accounts = session.scalars(
            select(Account)
            .where(
                or_(
                    Account.type.in_(FLOOR_TYPES) & Account.min_balance.is_not(None),
                    (Account.type == "credit_card") & Account.credit_limit.is_not(None),
                ),
                Account.is_virtual.is_(False),
                Account.closed_at.is_(None),
            )
            .order_by(Account.id)
        )
        for account in accounts:
            result = forecast_account(session, account_ref=str(account.id), horizon_days=30)
            forecast: core_forecasting.Forecast = result["forecast"]
            limit = account.credit_limit
            threshold: Decimal | None
            if limit is not None:
                threshold_kind = "credit_limit"
                threshold = limit
                first = core_forecasting.first_below(forecast.days, -limit)
                key_prefix = "credit_limit:"
            else:
                threshold_kind = "minimum_balance"
                threshold = account.min_balance
                first = forecast.first_shortfall
                key_prefix = ""
            if first is None or threshold is None:
                continue
            violations.append(
                (
                    account.id,
                    {
                        "key": f"{key_prefix}{account.id}:{first.isoformat()}",
                        "account": account.path,
                        "date": first.isoformat(),
                        "low": str(min(d.balance for d in forecast.days)),
                        "min_balance": str(threshold),
                        "threshold_kind": threshold_kind,
                    },
                )
            )

    # emit_once takes a lock and then checks deduplication. This transaction
    # must see an event another scan committed while we waited for the lock.
    with get_sessionmaker().begin() as session:
        for account_id, payload in violations:
            events.emit_once(
                session,
                type_="forecast.shortfall",
                entity_type="account",
                entity_id=account_id,
                dedup_key=payload["key"],
                payload=payload,
            )
