"""Suggestions — the inbox of things Purser thinks the user should do
(issue #233, DESIGN §6, decisions 57 and 67).

A suggestion is a *typed draft* of a target object plus the state the target
must not carry: evidence, confidence, a stable fingerprint, snooze, a scoped
rejection, and what accepting it produced. The kinds (``KINDS``), each with its
own draft type and its own apply:

- ``schedule`` — a :class:`ScheduleDraft`; accept creates the schedule
  (active, materialized).
- ``transfer_link`` (#271, decision 67) — retired by decision 241: a link
  now creates its rule itself (``link_rules``). Not in ``KINDS``: nothing
  files one and no filter names it; its decided rows stay as history.
- ``match`` (#246, decision 86) — a :class:`MatchDraft` MIRRORING an open
  match proposal (``matches.state = 'proposed'``). The ``matches`` row stays
  the source of truth: the ledger relies on a proposal holding its rows. The
  card adds snooze and rejection memory; accept confirms the proposal and
  reject rejects it. A card the system closes (the proposal was rescinded,
  carried, purged or auto-confirmed) is ``withdrawn``, never deleted.
- ``transfer_pair`` (#386, decision 102) — a :class:`TransferPairDraft` for a
  transfer CANDIDATE: two one-sided bank rows of exactly opposite amounts,
  close in date, that no signal links on their own. The candidate list stays
  the source of truth (it is recomputed from the ledger); the card adds
  snooze and rejection memory. Accept confirms the pair (``confirm_transfer``)
  and reject is remembered as "not a transfer", which the automatic link
  paths honour too. A card whose pair stops being a candidate, or that the
  auto-linker links, is ``withdrawn``.
- ``split`` (#590, decision 118) — a :class:`SplitDraft`: "split like last
  time?" for a new bank row from a payee whose most recent split a person or
  an agent made. Accept applies the copied lines through
  ``splits.split_transaction`` (``edit_then_accept`` with edited ``lines``);
  reject is remembered. A card whose row stopped being a plain bank row (split,
  linked, voided) is ``withdrawn``.
- ``trade_rule`` (#591, decision 119) — a :class:`TradeRuleDraft`: after a row
  is marked as a securities trade, a categorize rule that would mark the rows
  like it on that account. Accept creates the rule as a draft; activating it is
  a separate act.
- ``sign_change`` (#638, decision 165) — a notice, not a draft: the bank sent
  rows again with the opposite sign. Accept and reject both only acknowledge
  it, and each original is reported once.
- ``split_backing`` (#627, decision 180; #1042, decision 185) — a
  :class:`SplitBackingDraft`: a bank row (or one day's rows from one fetch)
  that may settle a split entry (a split's waiting ``[Account]`` line).
  Accept merges them (``merges.merge``); reject is remembered, and so is an
  unmerge. A certain one-to-one match is made at import without asking,
  and its card is written already accepted (source ``automatic``). The
  kind keeps decision 180's name (a persisted value, #1042 A11).

Three rules keep the inbox from becoming noise:

- **One row per fingerprint, ever.** Re-detection (or a repeat confirm)
  upserts the open row (evidence/draft refreshed, ``seen_count`` bumped); a
  rejected row is durable suppression; an accepted row is skipped because
  what it produced now covers the pattern itself.
- **Accept is a deterministic apply, never a re-derivation.** The draft is
  validated by its kind's schema and handed to the target's create path
  unchanged (or with the caller's edits, validated by the same schema).
- **Nothing auto-accepts.** Snooze is a date; expiry brings the row back to
  the inbox, nothing more.

Scope mapping (guardrail 4): ``write`` creates suggestions when the caller
chooses to propose (``create_schedule(propose=True)``; a transfer confirm
also lands one, because a confirm only proposes the rule) and ``write``
decides them (#436). The UI card and the MCP tool are two renderings of
one row.
"""

import hashlib
import re
import uuid
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from datetime import date as date_value_type
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased, selectinload

from purser import amount_choice, appsettings, audit, clock, events
from purser import ledger as ledger_service
from purser import lineage as bank_lineage
from purser import rules as rules_service
from purser import tags as tags_service
from purser.admin import security
from purser.core import forecasting as core_forecasting
from purser.core import ledger as core_ledger
from purser.core import matching as core_matching
from purser.core import rules as core_rules
from purser.ledger import LedgerError, NotFoundError
from purser.models import (
    Account,
    ApiToken,
    Match,
    Payee,
    Posting,
    Rule,
    Schedule,
    Suggestion,
    Tag,
    Transaction,
)
from purser.privacy import MINUS_SIGN

KIND_SCHEDULE = "schedule"
KIND_SCHEDULE_UPDATE = "schedule_update"
KIND_TRANSFER_LINK = "transfer_link"  # decided rows only (decision 241)
KIND_MATCH = "match"
KIND_TRANSFER_PAIR = "transfer_pair"
KIND_SPLIT = "split"
KIND_TRADE_RULE = "trade_rule"
KIND_SIGN_CHANGE = "sign_change"
KIND_SPLIT_BACKING = "split_backing"
KINDS = (
    KIND_SCHEDULE,
    KIND_SCHEDULE_UPDATE,
    KIND_MATCH,
    KIND_TRANSFER_PAIR,
    KIND_SPLIT,
    KIND_TRADE_RULE,
    KIND_SIGN_CHANGE,
    KIND_SPLIT_BACKING,
)
SOURCE_MARK = "mark"
TRADE_RULE_DETECTOR = "securities_trade_mark"
# The words of a marked row's payee (or description) a trade rule's draft
# starts with: brokers word a buy "YOU BOUGHT <fund>", "Buy <fund>",
# "Reinvestment <fund>", so the first words name the kind of row and the
# rest the security. The person edits the draft before accepting it.
TRADE_RULE_PREFIX_WORDS = 2
SOURCE_CONFIRM = "confirm"
SOURCE_DETECTED = "detected"
# An automatic match at import, recorded as a split_backing card written
# already accepted (#627, #1042): the memory an unmerge rejects, and the
# Done for you list's source.
SOURCE_AUTOMATIC = "automatic"
SPLIT_BACKING_PREFIX = "split_backing:"
SPLIT_BACKING_DETECTOR = "split_backing"
STATUS_OPEN = "open"
STATUS_ACCEPTED = "accepted"
STATUS_REJECTED = "rejected"
STATUS_WITHDRAWN = "withdrawn"
STATUSES = (STATUS_OPEN, STATUS_ACCEPTED, STATUS_REJECTED, STATUS_WITHDRAWN)
MATCH_DETECTOR = "matcher"
TRANSFER_PAIR_DETECTOR = "transfer_pairing"
# A transfer candidate earns a card only while its newer leg is this recent
# (#386): older pairs stay in the register's whole-history candidate list.
# Without a bound, the first pass over an imported history floods the inbox.
TRANSFER_PAIR_LOOKBACK_DAYS = 60
TRANSFER_PAIR_PREFIX = "transfer_pair:"
SPLIT_PREFIX = "split:"
SPLIT_DETECTOR = "split_like_last_time"
DECISIONS = ("accept", "reject", "snooze", "edit_then_accept")
REJECT_SCOPES = ("exact", "counterparty")
DEFAULT_SNOOZE_DAYS = 30
LIST_MAX_ROWS = 25
EVIDENCE_OCCURRENCES_CAP = 12
# An agent's note on its proposal (#250): the evidence a person deciding it
# reads, such as the statement line the schedule came from.
AGENT_NOTE_MAX_CHARS = 200
CONFIRM_DETECTOR = "confirm_transfer"

if TYPE_CHECKING:
    from purser.link_rules import LinkOutcome


class SuggestionError(LedgerError):
    pass


class SuggestionWithdrawn(SuggestionError):
    """Deciding a match card whose proposal is already gone: the card was
    marked ``withdrawn`` on the way out, and the caller commits that before
    answering 422 — the card must not stay in the inbox for another try."""


class DraftBankText(BaseModel):
    """One bank text of a proposed schedule (#1622), as ``payee_match_texts``
    takes it."""

    model_config = ConfigDict(extra="forbid")

    text: str
    anywhere: bool = False


_CHOICE_FIELDS = ("amount_from", "estimate_from", "estimate_count")


def draft_amount(
    choice: amount_choice.Choice, amount: Decimal | None, kind: amount_choice.Kind
) -> dict[str, Any]:
    """The amount fields of a draft that proposes ``choice``."""
    settings = amount_choice.stored(choice, amount, kind)
    return {
        "amount_type": settings.amount_type,
        "amount": amount,
        "estimate_basis": settings.estimate_basis,
        **asdict(choice),
    }


class ScheduleDraft(BaseModel):
    """The typed draft a schedule suggestion carries — exactly the arguments
    ``create_schedule`` takes, so accepting is a pure apply. Versioned so a
    future shape can migrate stored drafts instead of guessing at them."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    name: str = Field(min_length=1, max_length=200)
    account: str
    counterparty_account: str | None = None
    rrule: str
    dtstart: date_value_type
    date_type: Literal["fixed", "estimated"] = "fixed"
    amount_type: Literal["fixed", "estimated"] = "fixed"
    amount: Decimal | None = None
    estimate_basis: core_forecasting.EstimateBasis | None = None
    # The amount as a person chooses it (``amount_choice``). When set it is what
    # accepting applies, and ``amount_type`` and ``estimate_basis`` repeat it
    # for a client that reads only those.
    amount_from: str | None = None
    estimate_from: str | None = None
    estimate_count: int | None = None
    payee: str | None = None
    # #534: drafts stored before it carry none; the label rules (name split)
    # then apply when the draft is accepted.
    memo: str | None = Field(default=None, max_length=200)
    category: str | None = None
    autopost_policy: Literal["auto_post", "wait_for_match"] = "auto_post"
    timing_varies: bool = False
    # Decision 197: the option a proposal was sent with; none means the kind's
    # default when the draft is accepted.
    amount_match: Literal["exact", "within", "any"] | None = None
    within_amount: Decimal | None = None
    within_percent: Decimal | None = None
    # Decision 224: the bank-text rule a proposal was sent with; none means
    # automatic.
    payee_match: Literal["equals", "contains"] | None = None
    payee_match_texts: list[DraftBankText] | None = None
    # The schedule's tags (#1728), by name and by id; absent when it has none.
    # Accepting puts on those the ids name, unless the names were edited.
    tags: list[str] | None = None
    tag_ids: list[uuid.UUID] | None = None

    def stored(self) -> dict[str, Any]:
        """JSON-safe form for the encrypted column (money as strings)."""
        data = self.model_dump()
        if not self.timing_varies:
            data.pop("timing_varies")
        if self.tag_ids is not None:
            data["tag_ids"] = [str(tag_id) for tag_id in self.tag_ids]
        for key in (*_CHOICE_FIELDS, "tags", "tag_ids"):
            if data[key] is None:
                data.pop(key)
        data["dtstart"] = self.dtstart.isoformat()
        for key in ("amount", "within_amount", "within_percent"):
            value = getattr(self, key)
            data[key] = str(value) if value is not None else None
        return data


# A strict whole number of days: 5.5, "5" and true are refused, not coerced —
# the same contract the rules API holds window_days to (decision 66).
WindowDays = Annotated[int, Field(strict=True, ge=0, le=core_matching.TRANSFER_WINDOW_MAX_DAYS)]


class TradeRuleDraft(BaseModel):
    """The typed draft a trade_rule suggestion carries (#591, decision 119):
    exactly the categorize rule accepting it creates, as a DRAFT, that marks
    rows like one a person marked as a securities trade. Scoped to the
    marked row's account (a feed-holdings brokerage account, the only kind a
    securities-trade rule may name) and drafted from its payee or
    description; the text predicate and the direction are editable, the
    account is the suggestion's identity."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    account: str
    account_id: uuid.UUID
    match_field: Literal["payee", "description", "payee_or_description"] = "payee_or_description"
    match_mode: Literal["equals", "prefix", "contains"] = "prefix"
    match_text: str = Field(min_length=1, max_length=200)
    direction: Literal["debit", "credit"] | None = None

    @field_validator("match_text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("match_text must not be blank")
        return value.strip()

    def stored(self) -> dict[str, Any]:
        data = self.model_dump()
        data["account_id"] = str(self.account_id)
        return data


TRADE_RULE_EDITABLE = frozenset({"match_field", "match_mode", "match_text", "direction"})


class MatchDraft(BaseModel):
    """The typed draft a match card carries (decision 86): the proposal's
    two rows as the card shows them, money as decimal strings when stored.
    ``account`` is the account both rows were scored on (the expected's
    perspective leg), ``label`` the bill's payee or description, and the
    amounts are each row's leg there; ``variance`` is posted - expected.

    Nothing is editable: the pair IS the suggestion — picking another bank
    transaction is ``match``, not an edit. Versioned like :class:`ScheduleDraft`."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    expected_id: uuid.UUID
    posted_id: uuid.UUID
    account: str
    account_name: str | None = None
    label: str
    expected_date: date_value_type
    expected_amount: Decimal
    posted_date: date_value_type
    posted_amount: Decimal
    variance: Decimal
    # What the card shows beside the two rows (#705), absent from older
    # drafts: the schedule the occurrence belongs to, the bank's own text for
    # its row, the expected's description when it says more than the label,
    # whether the scheduled amount is an estimate and where it comes from, and
    # why the matcher asked
    # (matches.review_reason).
    schedule_id: uuid.UUID | None = None
    posted_description: str | None = None
    note: str | None = None
    amount_estimated: bool = False
    amount_source: str | None = None
    reason: str | None = None
    # Which of the schedule's criteria the bank row does not meet now
    # (decision 491), None on a draft stored before the field; and whether
    # accepting offers the amount as a fixed bill's new price.
    failed: list[core_matching.Criterion] | None = None
    price_changed: bool = False

    def stored(self) -> dict[str, Any]:
        """JSON-safe form for the encrypted column (money as strings)."""
        return {
            "version": self.version,
            "expected_id": str(self.expected_id),
            "posted_id": str(self.posted_id),
            "account": self.account,
            "account_name": self.account_name,
            "label": self.label,
            "expected_date": self.expected_date.isoformat(),
            "expected_amount": str(self.expected_amount),
            "posted_date": self.posted_date.isoformat(),
            "posted_amount": str(self.posted_amount),
            "variance": str(self.variance),
            "schedule_id": str(self.schedule_id) if self.schedule_id else None,
            "posted_description": self.posted_description,
            "note": self.note,
            "amount_estimated": self.amount_estimated,
            "amount_source": self.amount_source,
            "reason": self.reason,
            "failed": self.failed,
            "price_changed": self.price_changed,
        }


class TransferPairDraft(BaseModel):
    """The typed draft a transfer_pair card carries (#386, decision 102): the
    candidate as the card shows it — the two bank rows, the accounts the
    money left and arrived in, the amount moved (positive), both dates and
    both bank texts. Money as a decimal string when stored.

    Nothing is editable: the pair IS the suggestion — linking other rows is
    ``confirm_transfer``, not an edit. Versioned like :class:`ScheduleDraft`."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    outgoing_id: uuid.UUID
    incoming_id: uuid.UUID
    from_account: str
    to_account: str
    amount: Decimal
    outgoing_date: date_value_type
    incoming_date: date_value_type
    date_gap_days: int
    outgoing_description: str | None = None
    incoming_description: str | None = None

    def stored(self) -> dict[str, Any]:
        """JSON-safe form for the encrypted column (money as strings)."""
        return {
            "version": self.version,
            "outgoing_id": str(self.outgoing_id),
            "incoming_id": str(self.incoming_id),
            "from_account": self.from_account,
            "to_account": self.to_account,
            "amount": str(self.amount),
            "outgoing_date": self.outgoing_date.isoformat(),
            "incoming_date": self.incoming_date.isoformat(),
            "date_gap_days": self.date_gap_days,
            "outgoing_description": self.outgoing_description,
            "incoming_description": self.incoming_description,
        }


class SplitDraftLine(BaseModel):
    """One copied line of a :class:`SplitDraft`: the target (a category path
    or ``[account path]``), its amount in the flat form's sign, its memo, and
    for an account line the one exact backing row found, if any."""

    model_config = ConfigDict(extra="forbid")

    target: str
    amount: Decimal
    memo: str | None = None
    backing_ids: list[uuid.UUID] = Field(default_factory=list)


class SplitDraft(BaseModel):
    """The typed draft a split card carries (#590, decision 118): the new
    bank row (``transaction_id``, its account, date and amount), the split it
    copies (``template_id``) and the lines to apply — the template's lines,
    with the amount difference on its largest category line. Or, for a row
    that settled an occurrence of a schedule with lines that were not applied
    on their own (decision 189), the schedule (``schedule_id``, its name in
    ``schedule``) instead of a template, its lines with the ``difference``
    placed as its "When the amount differs" line rule would place it. Only
    ``lines`` is editable (the row is the suggestion's identity)."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    transaction_id: uuid.UUID
    template_id: uuid.UUID | None = None
    schedule_id: uuid.UUID | None = None
    schedule: str | None = None
    account: str
    date: date_value_type
    amount: Decimal
    template_amount: Decimal | None = None
    difference: Decimal | None = None
    payee: str | None = None
    lines: list[SplitDraftLine]

    def stored(self) -> dict[str, Any]:
        """JSON-safe form for the encrypted column (money as strings)."""
        return {
            "version": self.version,
            "transaction_id": str(self.transaction_id),
            "template_id": str(self.template_id) if self.template_id else None,
            "schedule_id": str(self.schedule_id) if self.schedule_id else None,
            "schedule": self.schedule,
            "account": self.account,
            "date": self.date.isoformat(),
            "amount": str(self.amount),
            "template_amount": (
                str(self.template_amount) if self.template_amount is not None else None
            ),
            "difference": str(self.difference) if self.difference is not None else None,
            "payee": self.payee,
            "lines": [
                {
                    "target": line.target,
                    "amount": str(line.amount),
                    "memo": line.memo,
                    "backing_ids": [str(i) for i in line.backing_ids],
                }
                for line in self.lines
            ],
        }


SPLIT_EDITABLE = frozenset({"lines"})


class SplitBackingRow(BaseModel):
    """One bank row a :class:`SplitBackingDraft` offers: its id, date, leg
    on the line's account and status when the card was written."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    date: date_value_type
    amount: Decimal
    status: str


class SplitBackingDraft(BaseModel):
    """The typed draft a split_backing card carries (#627, decision 180): the
    split (``split_transaction_id``, its own account and date), the unbacked
    ``[Account]`` line (target and amount in the flat form's sign; the leg
    it books on ``account`` is its negation) and the bank rows that would
    back it, summing exactly to that leg. ``automatic`` marks the record of
    an automatic attach. Nothing is editable: another row is chosen by
    re-splitting with ``backing_ids``."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    split_transaction_id: uuid.UUID
    split_account: str
    split_date: date_value_type
    payee: str | None = None
    line_target: str
    line_amount: Decimal
    account: str
    rows: list[SplitBackingRow]
    automatic: bool = False
    # The automatic step attached it and its re-check took it back (the row
    # turned out to be one side of a transfer): never attached on its own
    # again, only by the person.
    taken_back: bool = False
    # The merge that settled the line (#1042, decision 185): set on an
    # accepted card, the record its Undo unmerges.
    merge_id: uuid.UUID | None = None

    def stored(self) -> dict[str, Any]:
        """JSON-safe form for the encrypted column (money as strings)."""
        return {
            "version": self.version,
            "split_transaction_id": str(self.split_transaction_id),
            "split_account": self.split_account,
            "split_date": self.split_date.isoformat(),
            "payee": self.payee,
            "line_target": self.line_target,
            "line_amount": str(self.line_amount),
            "account": self.account,
            "rows": [
                {
                    "id": str(r.id),
                    "date": r.date.isoformat(),
                    "amount": str(r.amount),
                    "status": r.status,
                }
                for r in self.rows
            ],
            "automatic": self.automatic,
            "taken_back": self.taken_back,
            **({"merge_id": str(self.merge_id)} if self.merge_id else {}),
        }


# More rows than this in one backing set are named by a digest in the
# fingerprint, so it stays well inside the unique index's key size.
SPLIT_BACKING_FINGERPRINT_ROOTS = 8


def split_backing_fingerprint(
    split_root: uuid.UUID, account_id: uuid.UUID, line_amount: Decimal, row_keys: list[str]
) -> str:
    """``split_backing:<split's correction root>:<account>:<line amount>:
    <sorted bank identities of the rows>`` in plain text: a re-split keeps
    the split's correction root, and a row's bank identity (its content
    hash, ``split_backing.bank_keys``) moves with a detached row's clone and
    comes back after a purge and replay, so a rejection (or a detach)
    outlives them. A set of more than ``SPLIT_BACKING_FINGERPRINT_ROOTS``
    rows is named by its sha256."""
    roots = ",".join(sorted(row_keys))
    if len(row_keys) > SPLIT_BACKING_FINGERPRINT_ROOTS:
        roots = "h:" + hashlib.sha256(roots.encode()).hexdigest()
    amount = Decimal(line_amount).quantize(Decimal("0.0001"))
    return f"{SPLIT_BACKING_PREFIX}{split_root}:{account_id}:{amount}:{roots}"


def split_fingerprint(root_id: uuid.UUID) -> str:
    """A split card names its bank row by the first row of the row's
    correction chain, in plain text: the categorize pass correcting the row
    keeps the card, and a rejection outlives it."""
    return f"{SPLIT_PREFIX}{root_id}"


@dataclass(frozen=True)
class TransferPairConfirmed:
    """What accepting a transfer_pair card produced: the merged transfer,
    and what the link answers about its rule (decision 241)."""

    merged: Transaction
    outcome: "LinkOutcome"


@dataclass(frozen=True)
class SplitBackingAccepted:
    """What accepting a split_backing card answers about its rule (decision
    241)."""

    outcome: "LinkOutcome"


def schedule_fingerprint(account_id: uuid.UUID, counterparty_key: str) -> str:
    """Stable identity of a schedule suggestion: the account it lives on plus
    who it is with — ``acct:<id>`` for a transfer, ``payee:<blind index>``
    for a one-sided pattern. The same pattern found tomorrow lands on the
    same row; the same pattern rejected last week stays rejected."""
    return hashlib.sha256(f"schedule:{account_id}:{counterparty_key}".encode()).hexdigest()


def counterparty_key_for(
    *, counterparty_account_id: uuid.UUID | None, payee_bidx: str | None, name: str
) -> str:
    if counterparty_account_id is not None:
        return f"acct:{counterparty_account_id}"
    if payee_bidx is not None:
        return f"payee:{payee_bidx}"
    return f"name:{hashlib.sha256(name.lower().encode()).hexdigest()}"


def get_suggestion(session: Session, suggestion_id: uuid.UUID) -> Suggestion:
    row = session.get(Suggestion, suggestion_id)
    if row is None:
        raise NotFoundError(f"suggestion {suggestion_id} not found")
    return row


def existing_schedule_for(
    session: Session,
    *,
    account_id: uuid.UUID,
    counterparty_account_id: uuid.UUID | None,
    payee_id: uuid.UUID | None,
) -> Schedule | None:
    """The schedule already covering (account, counterparty) — any status but
    the ones that were never real — preferring a live one: active, then
    paused, then the newest ended."""
    stmt = select(Schedule).where(
        Schedule.account_id == account_id, Schedule.status.in_(["active", "paused", "ended"])
    )
    if counterparty_account_id is not None:
        stmt = stmt.where(Schedule.counterparty_account_id == counterparty_account_id)
    elif payee_id is not None:
        stmt = stmt.where(Schedule.payee_id == payee_id)
    else:
        return None
    live_first = case((Schedule.status == "active", 0), (Schedule.status == "paused", 1), else_=2)
    return session.execute(
        stmt.order_by(live_first, Schedule.created_at.desc()).limit(1)
    ).scalar_one_or_none()


def schedule_exists_for(
    session: Session,
    *,
    account_id: uuid.UUID,
    counterparty_account_id: uuid.UUID | None,
    payee_id: uuid.UUID | None,
) -> bool:
    """A schedule already covering (account, counterparty) suppresses the
    suggestion: the user has already decided this pattern, one way or
    another."""
    return (
        existing_schedule_for(
            session,
            account_id=account_id,
            counterparty_account_id=counterparty_account_id,
            payee_id=payee_id,
        )
        is not None
    )


def agent_note(note: str | None) -> str | None:
    """An agent's proposal note, trimmed (blank means none), or
    SuggestionError past ``AGENT_NOTE_MAX_CHARS``."""
    if note is None or not note.strip():
        return None
    note = note.strip()
    if len(note) > AGENT_NOTE_MAX_CHARS:
        raise SuggestionError(f"note must be {AGENT_NOTE_MAX_CHARS} characters or fewer")
    return note


def is_suppressed(
    session: Session,
    *,
    fingerprint: str,
    account_id: uuid.UUID,
    counterparty_account_id: uuid.UUID | None,
    payee_id: uuid.UUID | None,
) -> bool:
    """Durable memory: a rejected/accepted row for this fingerprint, a
    counterparty-scoped rejection on the same (account, counterparty), or an
    existing schedule for the pair."""
    existing = session.execute(
        select(Suggestion.status).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()
    if existing in (STATUS_REJECTED, STATUS_ACCEPTED):
        return True
    scoped = select(Suggestion.id).where(
        Suggestion.kind == KIND_SCHEDULE,
        Suggestion.status == STATUS_REJECTED,
        Suggestion.reject_scope == "counterparty",
        Suggestion.subject_account_id == account_id,
    )
    if counterparty_account_id is not None:
        scoped = scoped.where(Suggestion.counterparty_account_id == counterparty_account_id)
    elif payee_id is not None:
        scoped = scoped.where(Suggestion.subject_payee_id == payee_id)
    else:
        scoped = scoped.where(Suggestion.id.is_(None))  # nothing to scope on
    if session.execute(scoped.limit(1)).first() is not None:
        return True
    return schedule_exists_for(
        session,
        account_id=account_id,
        counterparty_account_id=counterparty_account_id,
        payee_id=payee_id,
    )


def _refresh(
    session: Session,
    row: Suggestion,
    *,
    draft: dict[str, Any],
    evidence: dict[str, Any] | None,
    confidence: Decimal | None,
    detector: str,
    detector_version: int,
    actor_token_id: uuid.UUID | None,
) -> None:
    """Re-detection of an OPEN row: new draft/evidence, one more sighting."""
    now = datetime.now(UTC)
    row.draft = draft
    row.evidence = evidence
    row.confidence = confidence
    row.detector = detector
    row.detector_version = detector_version
    row.seen_count = (row.seen_count or 1) + 1
    row.last_seen_at = now
    row.updated_at = now
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="suggestion.refresh",
        entity_type="suggestion",
        entity_id=row.id,
        after={"fingerprint": row.fingerprint, "seen_count": row.seen_count},
    )


def _create(
    session: Session,
    *,
    kind: str,
    draft: dict[str, Any],
    source: str,
    fingerprint: str,
    subject_account_id: uuid.UUID,
    subject_payee_id: uuid.UUID | None,
    counterparty_account_id: uuid.UUID | None,
    evidence: dict[str, Any] | None,
    confidence: Decimal | None,
    detector: str | None,
    detector_version: int | None,
    actor_token_id: uuid.UUID | None,
    event_payload: dict[str, Any],
    announce: bool = True,
    subject_schedule_id: uuid.UUID | None = None,
) -> Suggestion:
    """A new open row, its audit row and its ``suggestion.created`` event —
    or, when another session created the fingerprint first, that row
    (``_create_once``)."""
    row, _ = _create_once(
        session,
        kind=kind,
        draft=draft,
        source=source,
        fingerprint=fingerprint,
        subject_account_id=subject_account_id,
        subject_payee_id=subject_payee_id,
        counterparty_account_id=counterparty_account_id,
        evidence=evidence,
        confidence=confidence,
        detector=detector,
        detector_version=detector_version,
        actor_token_id=actor_token_id,
        event_payload=event_payload,
        announce=announce,
        subject_schedule_id=subject_schedule_id,
    )
    return row


def _create_once(
    session: Session,
    *,
    kind: str,
    draft: dict[str, Any],
    source: str,
    fingerprint: str,
    subject_account_id: uuid.UUID,
    subject_payee_id: uuid.UUID | None,
    counterparty_account_id: uuid.UUID | None,
    evidence: dict[str, Any] | None,
    confidence: Decimal | None,
    detector: str | None,
    detector_version: int | None,
    actor_token_id: uuid.UUID | None,
    event_payload: dict[str, Any],
    announce: bool = True,
    subject_schedule_id: uuid.UUID | None = None,
) -> tuple[Suggestion, bool]:
    """``(row, True)`` for a new open row, with its audit row and its
    ``suggestion.created`` event; ``(existing, False)`` when another session
    inserted the fingerprint first (#386 review). Two passes — an import and
    the matching job — can both look, find nothing, and insert: the insert
    is ``INSERT … ON CONFLICT (fingerprint) DO NOTHING``, which waits for the
    other session's insert and then does nothing, so the caller's import or
    job goes on and the winner's row is read back instead. No SAVEPOINT: its
    release would run the session's commit hook (a balance recompute) at
    each new row, and past 64 of them overflow the backend's subtransaction
    cache."""
    now = datetime.now(UTC)
    new_id = session.execute(
        pg_insert(Suggestion)
        .values(
            kind=kind,
            status=STATUS_OPEN,
            fingerprint=fingerprint,
            source=source,
            detector=detector,
            detector_version=detector_version,
            confidence=confidence,
            subject_account_id=subject_account_id,
            subject_schedule_id=subject_schedule_id,
            subject_payee_id=subject_payee_id,
            counterparty_account_id=counterparty_account_id,
            draft=draft,
            evidence=evidence,
            seen_count=1,
            last_seen_at=now,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Suggestion.fingerprint])
        .returning(Suggestion.id)
    ).scalar_one_or_none()
    if new_id is None:
        existing = session.execute(
            select(Suggestion).where(Suggestion.fingerprint == fingerprint)
        ).scalar_one()
        return existing, False
    row = session.get(Suggestion, new_id)
    assert row is not None  # inserted just now, in this transaction
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="suggestion.create",
        entity_type="suggestion",
        entity_id=row.id,
        after={
            "kind": kind,
            "source": source,
            "fingerprint": fingerprint,
            "draft": draft,
            **(
                {"note": evidence["note"]}
                if kind == KIND_SCHEDULE_UPDATE and evidence and "note" in evidence
                else {}
            ),
            "confidence": str(confidence) if confidence is not None else None,
        },
    )
    if not announce:
        return row, True
    events.emit(
        session,
        type_="suggestion.created",
        entity_type="suggestion",
        entity_id=row.id,
        payload={
            "kind": kind,
            "source": source,
            **event_payload,
            "confidence": str(confidence) if confidence is not None else None,
        },
        dedup_key=fingerprint,
    )
    return row, True


def upsert_schedule_suggestion(
    session: Session,
    *,
    draft: ScheduleDraft,
    source: str,
    fingerprint: str,
    subject_account_id: uuid.UUID,
    subject_payee_id: uuid.UUID | None,
    counterparty_account_id: uuid.UUID | None,
    evidence: dict[str, Any] | None,
    confidence: Decimal | None,
    detector: str,
    detector_version: int,
    actor_token_id: uuid.UUID | None,
) -> tuple[Suggestion, bool]:
    """Create the suggestion, or refresh the open row that already carries
    this fingerprint. Returns (row, created). Rejected/accepted rows are
    returned untouched — callers check :func:`is_suppressed` first when they
    want to skip the work entirely. A row another session created first
    (the nightly detector and an agent's proposal racing) is refreshed like
    any open row, so this caller's draft and evidence — an agent's note —
    are stored, not dropped (#386 review)."""
    row = session.execute(
        select(Suggestion).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()
    if row is None:
        row, created = _create_once(
            session,
            kind=KIND_SCHEDULE,
            draft=draft.stored(),
            source=source,
            fingerprint=fingerprint,
            subject_account_id=subject_account_id,
            subject_payee_id=subject_payee_id,
            counterparty_account_id=counterparty_account_id,
            evidence=evidence,
            confidence=confidence,
            detector=detector,
            detector_version=detector_version,
            actor_token_id=actor_token_id,
            event_payload={"name": draft.name, "account": draft.account},
        )
        if created:
            return row, True
    if row.status == STATUS_WITHDRAWN:
        session.refresh(row, with_for_update=True)
    if row.status == STATUS_WITHDRAWN and row.detector == "recurrence_v2":
        row.status = STATUS_OPEN
        row.decided_at = None
        row.decided_by = None
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="suggestion.reopen",
            entity_type="suggestion",
            entity_id=row.id,
            before={"status": STATUS_WITHDRAWN},
            after={"status": STATUS_OPEN},
        )
    if row.status != STATUS_OPEN:
        return row, False
    _refresh(
        session,
        row,
        draft=draft.stored(),
        evidence=evidence,
        confidence=confidence,
        detector=detector,
        detector_version=detector_version,
        actor_token_id=actor_token_id,
    )
    return row, False


# --------------------------------------------------------------------------
# Rule-card helpers (the trade_rule card; the transfer_link card is retired,
# decision 241) and the transfer sides a transfer_pair card reads
# --------------------------------------------------------------------------


def _real_leg(tx: Transaction) -> Posting | None:
    return next((p for p in tx.postings if not p.account.is_virtual), None)


def _side_leg(tx: Transaction, *, outgoing: bool) -> Posting | None:
    """The leg ``tx`` shows as one side of a transfer pair: a bank row's one
    real leg, or, for a transfer waiting for its other side (decision 196),
    its paying leg as the outgoing side and its receiving leg as the
    incoming one."""
    legs = [p for p in tx.postings if not p.account.is_virtual]
    if len(legs) == 1:
        return legs[0]
    return next((p for p in legs if (Decimal(p.amount) < 0) == outgoing), None)


def _lookback_start() -> date_value_type:
    """The first day a rule card's repeat must fall on (decision 234): the
    schedule detector's lookback, so "seen recently" means the same thing
    for a schedule suggestion and a rule card."""
    from purser.schedules import DETECTION_LOOKBACK_DAYS

    return clock.ledger_today() - timedelta(days=DETECTION_LOOKBACK_DAYS)


def _leg_on(account_id: uuid.UUID) -> Any:
    """SQL: the enclosing query's transaction has a posting on ``account_id``."""
    leg = aliased(Posting)
    return (
        select(leg.id)
        .where(leg.transaction_id == Transaction.id, leg.account_id == account_id)
        .exists()
    )


def _merged_occurrences(
    existing: list[dict[str, Any]], new: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """A rule card's evidence: the rows it had and the new ones, once per
    transaction, in date order (an older row found later still reads as the
    first), capped to the most recent like detection evidence."""
    by_id: dict[str, dict[str, Any]] = {}
    for o in [*existing, *new]:
        if o.get("transaction_id"):
            by_id.setdefault(str(o["transaction_id"]), o)
    occurrences = sorted(by_id.values(), key=lambda o: (o["date"], o["transaction_id"]))
    return occurrences[-EVIDENCE_OCCURRENCES_CAP:]


def _reopen_withdrawn(
    session: Session,
    row: Suggestion,
    *,
    draft: dict[str, Any],
    evidence: dict[str, Any],
    subject_account_id: uuid.UUID,
    subject_payee_id: uuid.UUID | None,
    counterparty_account_id: uuid.UUID | None,
    token: ApiToken,
) -> bool:
    """A rule card withdrawn because its evidence went away (decision 234)
    opens again when a confirm or mark files it anew: its fingerprint is
    its identity, so the same row comes back. False when a person decided it
    meanwhile."""
    session.refresh(row, with_for_update=True)
    if row.status != STATUS_WITHDRAWN:
        return False
    _reopen(
        session,
        row,
        draft=draft,
        evidence=evidence,
        confidence=None,
        subject_account_id=subject_account_id,
        subject_payee_id=subject_payee_id,
        counterparty_account_id=counterparty_account_id,
        actor_token_id=token.id,
    )
    return True


# --------------------------------------------------------------------------
# trade_rule — proposed by marking a row a securities trade (#591, decision 119)
# --------------------------------------------------------------------------


def trade_rule_fingerprint(account_id: uuid.UUID, match_text: str, direction: str | None) -> str:
    """Stable identity of a trade_rule suggestion: the account, the text
    (by its blind index, so no narrative reaches the plaintext column) and
    the direction."""
    text_key = rules_service.blind_index_for(match_text)
    return hashlib.sha256(
        f"trade_rule:{account_id}:{text_key}:{direction or 'any'}".encode()
    ).hexdigest()


def draft_trade_rule(tx: Transaction) -> TradeRuleDraft | None:
    """The rule a mark suggests: the row's account, the first words of its
    payee (else its description) as a prefix over payee or description, and
    its direction. None for a row with no text to match on."""
    real = _real_leg(tx)
    if real is None:
        return None
    text = (tx.payee.name if tx.payee else None) or tx.description
    words = (text or "").split()
    if not words:
        return None
    return TradeRuleDraft(
        account=real.account.path,
        account_id=real.account_id,
        match_text=" ".join(words[:TRADE_RULE_PREFIX_WORDS])[:200],
        direction="debit" if Decimal(real.amount) < 0 else "credit",
    )


def _trade_rule_covers(session: Session, tx: Transaction, account_id: uuid.UUID) -> bool:
    """A securities-trade rule on this account (draft, active or disabled;
    archived is deleted) already matches the marked row."""

    securities = ledger_service.securities_account(session)
    real = _real_leg(tx)
    assert real is not None
    candidate = core_rules.Candidate(
        account_id=str(account_id),
        amount=Decimal(real.amount),
        date=tx.date,
        payee=tx.payee.name if tx.payee else None,
        description=tx.description,
    )
    rows = session.execute(
        select(Rule).where(
            Rule.type == rules_service.TYPE_CATEGORIZE,
            Rule.state != rules_service.STATE_ARCHIVED,
            Rule.category_id == securities.id,
        )
    ).scalars()
    return any(
        row.account_ids
        and account_id in row.account_ids
        and core_rules.matches(rules_service._predicate_of(row), candidate)
        for row in rows
    )


def trade_rule_fields(session: Session, draft: TradeRuleDraft) -> dict[str, object]:
    """The categorize rule a trade_rule draft describes, targeting
    "Securities trade" (``equity.securities``): what accepting creates and
    what the card counts before that (decision 234)."""
    fields: dict[str, object] = {
        "type": rules_service.TYPE_CATEGORIZE,
        "account_ids": [draft.account_id],
        "match_field": draft.match_field,
        "match_mode": draft.match_mode,
        "match_text": draft.match_text,
        "category_id": ledger_service.securities_account(session).id,
    }
    if draft.direction is not None:
        fields["direction"] = draft.direction
    return fields


def _marked_rows(
    session: Session,
    rule: Rule,
    account_id: uuid.UUID,
    *,
    since: date_value_type,
    exclude: uuid.UUID,
) -> list[dict[str, str]]:
    """The other live rows on the account, dated ``since`` or later, that
    are marked a securities trade and that ``rule`` (unsaved, the card's
    draft) selects, as evidence occurrences (decision 234). A marked row is
    no candidate of the rule's own run (its cash leg is on a system
    account), so this reads them separately."""

    predicate = rules_service._predicate_of(rule)
    securities = ledger_service.securities_account(session)
    found: list[dict[str, str]] = []
    for tx in session.scalars(
        select(Transaction)
        .options(
            selectinload(Transaction.postings).selectinload(Posting.account),
            selectinload(Transaction.payee),
        )
        .where(
            *rules_service._live_conditions(),
            Transaction.id != exclude,
            Transaction.date >= since,
            _leg_on(account_id),
            _leg_on(securities.id),
        )
        .order_by(Transaction.date, Transaction.id)
    ):
        real = _real_leg(tx)
        if real is None:
            continue
        candidate = core_rules.Candidate(
            account_id=str(account_id),
            amount=Decimal(real.amount),
            date=tx.date,
            payee=tx.payee.name if tx.payee else None,
            description=tx.description,
        )
        if core_rules.matches(predicate, candidate):
            found.append(
                {
                    "date": tx.date.isoformat(),
                    "amount": str(abs(Decimal(real.amount))),
                    "transaction_id": str(tx.id),
                }
            )
    return found


def propose_trade_rule(session: Session, *, tx: Transaction, token: ApiToken) -> Suggestion | None:
    """After a person or an agent marked ``tx`` a securities trade: upsert
    the trade_rule suggestion for a rule that marks rows like it, or return
    None when there is nothing to propose (decision 67's shape). It writes
    no rule: accepting creates one as a DRAFT, which marks nothing until it
    is activated; its projected count comes back with the accept.

    Nothing is proposed when the row has no payee or description, a
    securities-trade rule on the account already matches it, the account's
    trade rules were rejected with ``reject_scope='counterparty'``, this
    draft was rejected or accepted before, or the rule would have nothing to
    do (decision 234): it would mark no other row now, and it selects no
    other marked row on the account dated within the schedule detector's
    lookback. A repeat mark of a row the same draft covers refreshes the
    open card (``seen_count``, its evidence, ``projected_matches``); a card
    withdrawn because its evidence went away opens again."""
    draft = draft_trade_rule(tx)
    if draft is None:
        return None
    account_id = draft.account_id
    if _trade_rule_covers(session, tx, account_id):
        return None
    rows = list(
        session.execute(
            select(Suggestion).where(
                Suggestion.kind == KIND_TRADE_RULE, Suggestion.subject_account_id == account_id
            )
        ).scalars()
    )
    if any(r.status == STATUS_REJECTED and r.reject_scope == "counterparty" for r in rows):
        return None
    fingerprint = trade_rule_fingerprint(account_id, draft.match_text, draft.direction)
    same = next((r for r in rows if r.fingerprint == fingerprint), None)
    if same is not None and same.status in (STATUS_REJECTED, STATUS_ACCEPTED):
        return None  # rejected (remembered) or accepted (its rule covers it)

    # The draft as a rule that is never saved: the same fields accepting
    # creates, so the count is the one the accept answers with.
    rule = Rule(**trade_rule_fields(session, draft))
    others = _marked_rows(session, rule, account_id, since=_lookback_start(), exclude=tx.id)
    projected = rules_service.project_matches(session, rule)
    if projected == 0 and not others:
        return None

    real = _real_leg(tx)
    assert real is not None
    occurrence = {
        "date": tx.date.isoformat(),
        "amount": str(abs(Decimal(real.amount))),
        "transaction_id": str(tx.id),
    }
    found = [*others, occurrence]
    if same is not None and same.status == STATUS_OPEN:
        _add_marked_rows(session, same, found, projected, token)
        return same
    evidence = {"occurrences": _merged_occurrences([], found), "projected_matches": projected}
    if same is not None:
        reopened = _reopen_withdrawn(
            session,
            same,
            draft=draft.stored(),
            evidence=evidence,
            subject_account_id=account_id,
            subject_payee_id=tx.payee_id,
            counterparty_account_id=None,
            token=token,
        )
        return same if reopened else None
    row, created = _create_once(
        session,
        kind=KIND_TRADE_RULE,
        draft=draft.stored(),
        source=SOURCE_MARK,
        fingerprint=fingerprint,
        subject_account_id=account_id,
        subject_payee_id=tx.payee_id,
        counterparty_account_id=None,
        evidence=evidence,
        confidence=None,
        detector=TRADE_RULE_DETECTOR,
        detector_version=1,
        actor_token_id=token.id,
        event_payload={"account": draft.account},
    )
    if not created:
        if row.status != STATUS_OPEN:
            return None
        _add_marked_rows(session, row, found, projected, token)
    return row


def _add_marked_rows(
    session: Session,
    row: Suggestion,
    occurrences: list[dict[str, str]],
    projected: int,
    token: ApiToken,
) -> None:
    """More marked rows on an open trade_rule card: its evidence, capped,
    and this mark's count."""
    _refresh(
        session,
        row,
        draft=row.draft,
        evidence={
            **(row.evidence or {}),
            "occurrences": _merged_occurrences(
                (row.evidence or {}).get("occurrences") or [], occurrences
            ),
            "projected_matches": projected,
        },
        confidence=None,
        detector=TRADE_RULE_DETECTOR,
        detector_version=1,
        actor_token_id=token.id,
    )


def _evidence_stands(session: Session, row: Suggestion, ids: list[uuid.UUID]) -> bool:
    """Whether any of a trade_rule card's evidence rows is still what it
    was: a live row marked a securities trade. Each row is followed to the
    row that carries its bank line now (a correction's replacement), so an
    edit is not a removal; an unlink, a void or a change back is."""
    heads = set(bank_lineage.current_rows(session, ids).values())
    stmt = select(Transaction.id).where(
        Transaction.id.in_(heads), *rules_service._live_conditions()
    )
    stmt = stmt.where(_leg_on(ledger_service.securities_account(session).id))
    return session.execute(stmt.limit(1)).first() is not None


def withdraw_rule_cards_without_evidence(
    session: Session, *, actor_token_id: uuid.UUID | None
) -> int:
    """Withdraw every open ``trade_rule`` card whose evidence is all gone
    (decision 234): each row it names no longer a marked trade. Evidence
    that is merely old stays evidence. Run by the nightly detection pass;
    audited ``suggestion.withdraw``. Returns how many were withdrawn."""
    withdrawn = 0
    rows = session.scalars(
        select(Suggestion).where(
            Suggestion.kind == KIND_TRADE_RULE,
            Suggestion.status == STATUS_OPEN,
        )
    ).all()
    for row in rows:
        ids = [
            uuid.UUID(str(o["transaction_id"]))
            for o in (row.evidence or {}).get("occurrences") or []
            if o.get("transaction_id")
        ]
        if not ids or _evidence_stands(session, row, ids):
            continue
        if _withdraw_orphan(session, row, actor_token_id=actor_token_id, reason="evidence_gone"):
            withdrawn += 1
    return withdrawn


def draft_from_create_args(
    session: Session,
    *,
    name: str,
    account_ref: str,
    rrule: str,
    dtstart: date_value_type | None,
    settings: amount_choice.Settings,
    payee_name: str | None,
    category_path: str | None,
    autopost_policy: str,
    counterparty_account_ref: str | None,
    date_mode: str = "fixed",
    timing_varies: bool = False,
    memo: str | None = None,
    amount_match: str | None = None,
    within_amount: Decimal | None = None,
    within_percent: Decimal | None = None,
    payee_match: str | None = None,
    payee_match_texts: list[dict[str, Any]] | None = None,
    tags: Sequence[Tag] = (),
) -> tuple[ScheduleDraft, Account, Account | None]:
    """The ``propose=True`` path of ``create_schedule``: the same validation
    the direct path runs, captured as a draft instead of a row."""
    account = ledger_service.resolve_account(session, account_ref)
    counterparty = (
        ledger_service.resolve_account(session, counterparty_account_ref)
        if counterparty_account_ref
        else None
    )
    category = ledger_service.resolve_account(session, category_path) if category_path else None
    kind = amount_choice.kind_of(counterparty)
    choice = amount_choice.shown(settings, kind)
    # A payment to a card estimated from its own past payments is not offered
    # for a new schedule, so it keeps only the older names.
    named = asdict(choice) if amount_choice.is_offered(choice, kind) else {}
    try:
        draft = ScheduleDraft(
            name=name,
            account=account.path,
            counterparty_account=counterparty.path if counterparty else None,
            rrule=rrule,
            dtstart=dtstart or clock.ledger_today(),
            date_type=date_mode,
            amount_type=settings.amount_type,
            amount=settings.amount,
            estimate_basis=settings.estimate_basis,
            **named,
            payee=payee_name,
            memo=memo,
            category=category.path if category else None,
            autopost_policy=autopost_policy,
            timing_varies=timing_varies,
            amount_match=amount_match,
            within_amount=within_amount,
            within_percent=within_percent,
            payee_match=payee_match,
            payee_match_texts=payee_match_texts,
            tags=[tag.name for tag in tags] or None,
            tag_ids=[tag.id for tag in tags] or None,
        )
    except ValidationError as exc:
        raise SuggestionError(f"invalid schedule draft: {exc.errors()[0]['msg']}") from exc
    return draft, account, counterparty


# --------------------------------------------------------------------------
# match — the inbox mirror of a match proposal (#246, decision 86)
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# sign_change — a bank re-sent rows with the opposite sign (#638, decision 165)
# --------------------------------------------------------------------------

SIGN_CHANGE_PREFIX = "sign_change:"
SIGN_CHANGE_DETECTOR = "mirror_identity"
# The mirrored pairs a card shows; ``count`` says how many there are in all.
SIGN_CHANGE_PAIRS_CAP = 20


def sign_change_reported(session: Session, account_id: uuid.UUID) -> set[str]:
    """The identities of every original a ``sign_change`` card on the account
    has reported, whatever the card's status: the memory that tells the
    person of each original once. A handful of cards per account at most."""
    reported: set[str] = set()
    for evidence in session.execute(
        select(Suggestion.evidence).where(
            Suggestion.kind == KIND_SIGN_CHANGE, Suggestion.subject_account_id == account_id
        )
    ).scalars():
        reported.update((evidence or {}).get("original_hashes") or [])
    return reported


def record_sign_change(
    session: Session,
    *,
    account: Account,
    pairs: list[dict[str, Any]],
    original_hashes: list[str],
) -> Suggestion:
    """The account's episode card with ``pairs`` added (originals no card
    reported yet, oldest first): the open card extended and shown again (a
    snooze ends: a new original is news), or a new card when none is open.
    The fingerprint names one of the new originals' identities, which no card
    has reported (each card's evidence lists every identity it reported), so
    a new episode never meets an old card's fingerprint; an original's id
    would not do, since two bank lines merged into one transfer share it."""
    open_card = session.execute(
        select(Suggestion)
        .where(
            Suggestion.kind == KIND_SIGN_CHANGE,
            Suggestion.subject_account_id == account.id,
            Suggestion.status == STATUS_OPEN,
        )
        .order_by(Suggestion.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    skipped = sum(1 for pair in pairs if pair["outcome"] == "skipped")
    if open_card is None:
        draft = {
            "version": 1,
            "account": account.path,
            "account_id": str(account.id),
            "feed_invert": bool(account.feed_invert),
            "count": len(pairs),
            "skipped": skipped,
            "imported": len(pairs) - skipped,
            "first_date": pairs[0]["date"],
            "last_date": pairs[-1]["date"],
            "pairs": pairs[:SIGN_CHANGE_PAIRS_CAP],
        }
        return _create(
            session,
            kind=KIND_SIGN_CHANGE,
            draft=draft,
            source=SOURCE_DETECTED,
            fingerprint=f"{SIGN_CHANGE_PREFIX}{account.id}:{min(original_hashes)}",
            subject_account_id=account.id,
            subject_payee_id=None,
            counterparty_account_id=None,
            evidence={"original_hashes": original_hashes},
            confidence=None,
            detector=SIGN_CHANGE_DETECTOR,
            detector_version=1,
            actor_token_id=None,
            event_payload={"account": account.path, "count": len(pairs)},
        )
    draft = dict(open_card.draft)
    shown = sorted(
        [*(draft.get("pairs") or []), *pairs], key=lambda p: (p["date"], p["original_id"])
    )
    draft.update(
        feed_invert=bool(account.feed_invert),
        count=int(draft.get("count") or 0) + len(pairs),
        skipped=int(draft.get("skipped") or 0) + skipped,
        imported=int(draft.get("imported") or 0) + len(pairs) - skipped,
        first_date=min(str(draft.get("first_date") or pairs[0]["date"]), pairs[0]["date"]),
        last_date=max(str(draft.get("last_date") or pairs[-1]["date"]), pairs[-1]["date"]),
        pairs=shown[:SIGN_CHANGE_PAIRS_CAP],
    )
    evidence = dict(open_card.evidence or {})
    evidence["original_hashes"] = [*(evidence.get("original_hashes") or []), *original_hashes]
    open_card.snooze_until = None
    _refresh(
        session,
        open_card,
        draft=draft,
        evidence=evidence,
        confidence=None,
        detector=SIGN_CHANGE_DETECTOR,
        detector_version=1,
        actor_token_id=None,
    )
    return open_card


def _match_slot_prefix(expected: Transaction) -> str:
    """Everything in a match fingerprint but the bank row, in terms the copy
    of a released match keeps, so a rejection outlives the copy: a schedule
    instance is named by its SLOT — schedule and occurrence — and any other
    expected by its public id (``stable_id``, decision 472)."""
    if expected.schedule_id is not None and expected.occurrence_date is not None:
        return f"match:slot:{expected.schedule_id}:{expected.occurrence_date.isoformat()}:"
    return f"match:tx:{expected.stable_id}:"


def match_fingerprint(expected: Transaction, posted_id: uuid.UUID) -> str:
    """Stable identity of a match card, in plain text (ids and a date): the
    expected's slot (or public id) plus the bank row. The same pair proposed again
    lands on the same row; the same pair rejected stays rejected."""
    return f"{_match_slot_prefix(expected)}{posted_id}"


def rejected_bank_rows(session: Session, expected: Transaction) -> set[uuid.UUID]:
    """The bank rows a person rejected for this expected's slot (or public id): the
    rejection memory the matcher's tiers honour (``matching._best_for_expected``)."""
    prefix = _match_slot_prefix(expected)
    fingerprints = session.execute(
        select(Suggestion.fingerprint).where(
            Suggestion.kind == KIND_MATCH,
            Suggestion.status == STATUS_REJECTED,
            Suggestion.fingerprint.startswith(prefix, autoescape=True),
        )
    ).scalars()
    return {uuid.UUID(fp[len(prefix) :]) for fp in fingerprints}


def forget_rejections(
    session: Session,
    expected: Transaction,
    bank_rows: Collection[uuid.UUID],
    *,
    actor_token_id: uuid.UUID,
) -> None:
    """Drop the rejection of ``expected`` with each of ``bank_rows``: a
    person decided the pair otherwise since. A forgotten card is
    ``withdrawn``, so the pair can have an open card again."""
    prefix = _match_slot_prefix(expected)
    for row in session.scalars(
        select(Suggestion).where(
            Suggestion.kind == KIND_MATCH,
            Suggestion.status == STATUS_REJECTED,
            Suggestion.fingerprint.in_(f"{prefix}{row_id}" for row_id in bank_rows),
        )
    ).all():
        row.status = STATUS_WITHDRAWN
        row.updated_at = datetime.now(UTC)
        session.flush()
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="suggestion.forget_rejection",
            entity_type="suggestion",
            entity_id=row.id,
            before={"status": STATUS_REJECTED},
            after={"status": STATUS_WITHDRAWN},
        )


def _match_rows(session: Session, match: Match) -> tuple[Transaction, Transaction] | None:
    from sqlalchemy.orm import selectinload

    rows = {
        t.id: t
        for t in session.execute(
            select(Transaction)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.payee),
            )
            .where(Transaction.id.in_([match.expected_id, match.posted_id]))
        ).scalars()
    }
    expected, posted = rows.get(match.expected_id), rows.get(match.posted_id)
    if expected is None or posted is None:
        return None
    return expected, posted


def _actionable(session: Session, match: Match, expected: Transaction, posted: Transaction) -> bool:
    """A proposal confirming would act on: still proposed, its expected still
    open, its bank row still live."""
    from purser import matching

    return (
        match.state == "proposed"
        and matching.proposal_is_actionable(session, match, expected, posted)
        and (
            match.restore_expected_status == "pending"
            or (posted.status in matching.MATCHABLE_STATUSES and posted.superseded_by is None)
        )
    )


def _card_worthy(
    session: Session, match: Match, expected: Transaction, posted: Transaction
) -> bool:
    """An actionable proposal earns a card — except a bank row held for an
    expected TRANSFER (decision 65) while its other leg can still arrive: the
    merge usually settles it on its own, and the card would vanish a day
    later. The sweep surfaces it once that window has passed. A fed
    account's row held for an account with no bank feed is the transfer's
    only receipt (``replacement.receipt_target``, #1299): no other leg can
    come, so its card shows at once (decision 396). A row from an account
    with no feed (a file import) still waits."""
    from purser import matching, replacement

    if not _actionable(session, match, expected, posted):
        return False
    held = (
        matching._hold_target(posted, expected) is not None
        and replacement.receipt_target(expected, posted) is None
    )
    return match.review_reason == "ambiguous" or not (
        held and posted.date >= clock.ledger_today() - held_card_wait()
    )


def held_card_wait() -> timedelta:
    """How long a held bank row's card waits for the other leg: the
    household's transfer window, inside which the merge settles it on its
    own (decision 195)."""
    return timedelta(days=appsettings.transfer_window_days())


def _match_card(
    session: Session, match: Match, expected: Transaction, posted: Transaction
) -> tuple[MatchDraft, dict[str, Any], Decimal, uuid.UUID, uuid.UUID | None] | None:
    """(draft, evidence, confidence, subject account, counterparty account)."""
    from purser import matching, occurrences  # function-local: both import this module

    real = [p for p in expected.postings if not p.account.is_virtual]
    on_posted = {p.account_id: p for p in posted.postings if not p.account.is_virtual}
    shared = [p for p in real if p.account_id in on_posted]
    if not shared:
        return None
    leg = min(shared, key=lambda p: Decimal(p.amount))  # the payer's view first
    posted_leg = on_posted[leg.account_id]
    other = next((p for p in real if p.id != leg.id), None) if len(real) == 2 else None
    expected_amount = Decimal(leg.amount)
    posted_amount = Decimal(posted_leg.amount)
    # A proposal's persisted variance can predate an edited expectation.
    # The card must describe the two amounts it is actually showing.
    variance = posted_amount - expected_amount
    # Who the occurrence is for (#705): the payee, else a transfer's other
    # account — the bill's description is shown beside it only when it says more.
    label = matching.match_label(expected, other.account if other is not None else None)
    if match.review_reason == "payee" and expected.payee is None:
        # The question is about the payee: ask it by the payee the matcher
        # compared (decision 405), a transfer schedule's, not its account.
        label = matching._occurrence_payee(session, expected) or label
    description = (expected.description or "").strip() or None
    amount_estimated, amount_source = False, None
    if expected.schedule_id is not None:
        detail = occurrences.describe(session, expected)
        amount_estimated, amount_source = detail["amount_estimated"], detail["amount_source"]
    failed, price_changed = matching.failed_criteria(session, expected, posted)
    draft = MatchDraft(
        expected_id=expected.id,
        posted_id=posted.id,
        account=leg.account.path,
        account_name=leg.account.name,
        label=label or leg.account.name,
        expected_date=expected.date,
        expected_amount=expected_amount,
        posted_date=posted.date,
        posted_amount=posted_amount,
        variance=variance,
        schedule_id=expected.schedule_id,
        # The bank's own text: its description, else its payee name.
        posted_description=(posted.description or "").strip()
        or (posted.payee.name.strip() if posted.payee else "")
        or None,
        note=description if description is not None and description != label else None,
        amount_estimated=amount_estimated,
        amount_source=amount_source,
        reason=match.review_reason,
        failed=failed,
        price_changed=price_changed,
    )
    evidence = {
        "occurrences": [
            {
                "date": posted.date.isoformat(),
                "amount": str(posted_amount),
                "transaction_id": str(posted.id),
                "description": posted.description,
            }
        ]
    }
    confidence = min(Decimal(1), max(Decimal(0), Decimal(str(match.score)))).quantize(
        Decimal("0.001")
    )
    return (
        draft,
        evidence,
        confidence,
        leg.account_id,
        other.account_id if other is not None else None,
    )


def upsert_match_suggestion(
    session: Session, match: Match, *, actor_token_id: uuid.UUID | None = None
) -> Suggestion | None:
    """The card for an open proposal: created, re-opened (a withdrawn or
    accepted card whose pair is proposed again), or quietly refreshed when
    what it shows changed. None when the proposal earns no card, or the pair
    was rejected (the memory stands; the matcher should not have proposed
    it)."""
    loaded = _match_rows(session, match)
    if loaded is None:
        return None
    expected, posted = loaded
    if not _card_worthy(session, match, expected, posted):
        return None
    parts = _match_card(session, match, expected, posted)
    if parts is None:
        return None
    draft, evidence, confidence, subject_account_id, counterparty_account_id = parts
    fingerprint = match_fingerprint(expected, posted.id)
    stored = draft.stored()
    row = session.execute(
        select(Suggestion).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()
    if row is None:
        return _create(
            session,
            kind=KIND_MATCH,
            draft=stored,
            source=SOURCE_DETECTED,
            fingerprint=fingerprint,
            subject_account_id=subject_account_id,
            subject_payee_id=expected.payee_id,
            counterparty_account_id=counterparty_account_id,
            evidence=evidence,
            confidence=confidence,
            detector=MATCH_DETECTOR,
            detector_version=1,
            actor_token_id=actor_token_id,
            event_payload={
                "account": draft.account,
                "label": draft.label,
                "expected_date": draft.expected_date.isoformat(),
                "posted_amount": str(draft.posted_amount),
            },
        )
    if row.status == STATUS_REJECTED:
        return None
    if row.status == STATUS_OPEN:
        if row.draft != stored or row.confidence != confidence:
            row.draft = stored
            row.evidence = evidence
            row.confidence = confidence
            row.updated_at = datetime.now(UTC)
            session.flush()
            audit.record(
                session,
                actor_token_id=actor_token_id,
                action="suggestion.refresh",
                entity_type="suggestion",
                entity_id=row.id,
                after={"fingerprint": fingerprint, "seen_count": row.seen_count},
            )
        return row
    _reopen(
        session,
        row,
        draft=stored,
        evidence=evidence,
        confidence=confidence,
        subject_account_id=subject_account_id,
        subject_payee_id=expected.payee_id,
        counterparty_account_id=counterparty_account_id,
        actor_token_id=actor_token_id,
    )
    return row


def _close_match_card(
    session: Session,
    row: Suggestion,
    *,
    status: str,
    match: Match,
    actor_token_id: uuid.UUID | None,
    reason: str,
    announce: bool = True,
) -> None:
    """Close a match card because its proposal closed outside the card: a
    token's confirm or reject in the register (or ``match``), or a system
    action — which withdraws it."""
    _close_card(
        session,
        row,
        status=status,
        actor_token_id=actor_token_id,
        reason=reason,
        result=("match", match.id),
        withdraw_context={"match_id": str(match.id)},
        announce=announce,
    )


def _still_open(session: Session, row: Suggestion) -> bool:
    """Lock ``row`` and re-read it: whether it is still open (#497 review).
    A sync or merge picks the cards it closes from a plain read; a person
    may have rejected one since, and a system close must not overwrite that."""
    session.refresh(row, with_for_update=True)
    return row.status == STATUS_OPEN


def _close_card(
    session: Session,
    row: Suggestion,
    *,
    status: str,
    actor_token_id: uuid.UUID | None,
    reason: str,
    result: tuple[str, uuid.UUID] | None = None,
    withdraw_context: dict[str, str] | None = None,
    announce: bool = True,
) -> bool:
    """Close a mirror card (match, transfer_pair) because what it mirrors
    was decided outside the card or went away: ``accepted`` records
    ``result`` (entity type, id) as what accepting produced, ``rejected``
    rejects exactly, ``withdrawn`` is a system action and audits
    ``suggestion.withdraw`` with ``withdraw_context``.

    A system close (``withdrawn``, or ``accepted`` because what the card
    mirrors was decided elsewhere) applies only to a card still open under
    its row lock (``_still_open``): a person's decision committed meanwhile
    stands. Returns whether the card was closed. ``announce`` is off for a
    card that never was open: no event says it was."""
    if status in (STATUS_WITHDRAWN, STATUS_ACCEPTED) and not _still_open(session, row):
        return False
    before = {"status": row.status}
    now = datetime.now(UTC)
    row.status = status
    row.decided_at = now
    row.decided_by = actor_token_id if status != STATUS_WITHDRAWN else None
    if status == STATUS_REJECTED:
        row.reject_scope = "exact"
    if status == STATUS_ACCEPTED and result is not None:
        row.result_entity_type, row.result_entity_id = result
    row.updated_at = now
    session.flush()
    if status == STATUS_WITHDRAWN:
        audit.record(
            session,
            actor_token_id=actor_token_id,
            action="suggestion.withdraw",
            entity_type="suggestion",
            entity_id=row.id,
            before=before,
            after={"fingerprint": row.fingerprint, **(withdraw_context or {}), "reason": reason},
        )
        return True
    decision = "accept" if status == STATUS_ACCEPTED else "reject"
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="suggestion.decide",
        entity_type="suggestion",
        entity_id=row.id,
        before=before,
        after={
            "decision": decision,
            "status": row.status,
            "reject_scope": row.reject_scope,
            "via": reason,
            "result_entity_id": str(row.result_entity_id) if row.result_entity_id else None,
        },
    )
    if not announce:
        return True
    events.emit(
        session,
        type_="suggestion.decided",
        entity_type="suggestion",
        entity_id=row.id,
        payload={
            "kind": row.kind,
            "decision": decision,
            "status": row.status,
            "result_entity_type": row.result_entity_type,
            "result_entity_id": str(row.result_entity_id) if row.result_entity_id else None,
        },
    )
    return True


def on_proposal_closed(
    session: Session,
    match: Match,
    *,
    outcome: str,
    actor_token_id: uuid.UUID | None,
    reason: str,
    via_suggestion: uuid.UUID | None = None,
) -> None:
    """The hook every path that moves a match off ``proposed`` calls
    (decision 86): a token's confirm makes its card ``accepted``, a token's
    reject ``rejected`` (exact — the memory that stops the nightly pass
    proposing the pair again), and any system action ``withdrawn``.
    ``via_suggestion`` is the card being decided right now, which
    ``decide`` closes itself.

    A rejection is remembered even when the proposal never had a card (a
    held transfer leg, or a proposal made before the sweep ran): the card is
    written straight to ``rejected``, with no event, since nothing was open."""
    if outcome not in (STATUS_ACCEPTED, STATUS_REJECTED, STATUS_WITHDRAWN):
        raise ValueError(f"unknown proposal outcome {outcome}")
    loaded = _match_rows(session, match)
    if loaded is None:
        return
    expected, posted = loaded
    fingerprint = match_fingerprint(expected, posted.id)
    row = session.execute(
        select(Suggestion).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()
    if row is not None and row.id == via_suggestion:
        return
    had_card = row is not None
    if outcome == STATUS_REJECTED:
        if row is None:
            parts = _match_card(session, match, expected, posted)
            if parts is None:
                return
            draft, evidence, confidence, subject_account_id, counterparty_account_id = parts
            row = _create(
                session,
                kind=KIND_MATCH,
                draft=draft.stored(),
                source=SOURCE_DETECTED,
                fingerprint=fingerprint,
                subject_account_id=subject_account_id,
                subject_payee_id=expected.payee_id,
                counterparty_account_id=counterparty_account_id,
                evidence=evidence,
                confidence=confidence,
                detector=MATCH_DETECTOR,
                detector_version=1,
                actor_token_id=actor_token_id,
                event_payload={
                    "account": draft.account,
                    "label": draft.label,
                    "expected_date": draft.expected_date.isoformat(),
                    "posted_amount": str(draft.posted_amount),
                },
                announce=False,
            )
        if row.status == STATUS_REJECTED:
            return
    elif row is None or row.status != STATUS_OPEN:
        return
    _close_match_card(
        session,
        row,
        status=outcome,
        match=match,
        actor_token_id=actor_token_id,
        reason=reason,
        announce=had_card,
    )


def sync_match_suggestions(
    session: Session, *, actor_token_id: uuid.UUID | None = None
) -> dict[str, int]:
    """The sweep at the end of every matching pass (decision 86): a card for
    every live, card-worthy proposal — which backfills the proposals made
    before cards existed, and surfaces a held transfer leg once its window
    passes — and ``withdrawn`` for every open card whose proposal is gone or
    no longer actionable (its expected was skipped, its bank row voided)."""
    stats = {"created": 0, "withdrawn": 0}
    live: set[str] = set()
    for match in session.execute(
        select(Match).where(Match.state == "proposed").order_by(Match.created_at, Match.id)
    ).scalars():
        loaded = _match_rows(session, match)
        if loaded is None or not _card_worthy(session, match, *loaded):
            continue
        fingerprint = match_fingerprint(loaded[0], match.posted_id)
        existing = session.execute(
            select(Suggestion.status).where(Suggestion.fingerprint == fingerprint)
        ).scalar_one_or_none()
        row = upsert_match_suggestion(session, match, actor_token_id=actor_token_id)
        if row is not None and row.status == STATUS_OPEN:
            live.add(fingerprint)
            if existing != STATUS_OPEN:
                stats["created"] += 1
    stale = session.execute(
        select(Suggestion).where(
            Suggestion.kind == KIND_MATCH,
            Suggestion.status == STATUS_OPEN,
            Suggestion.fingerprint.not_in(live) if live else Suggestion.id.is_not(None),
        )
    ).scalars()
    for row in list(stale):
        if _withdraw_orphan(session, row, actor_token_id=actor_token_id):
            stats["withdrawn"] += 1
    return stats


def _withdraw_orphan(
    session: Session, row: Suggestion, *, actor_token_id: uuid.UUID | None, reason: str = "sweep"
) -> bool:
    """Withdraw a mirror card whose subject is gone — a match card whose
    proposal is gone, a transfer_pair card whose pair is no longer a
    candidate — from a sweep or a stale decide. Only a card still open
    under its lock (``_still_open``); returns whether it was withdrawn."""
    if not _still_open(session, row):
        return False
    before = {"status": row.status}
    now = datetime.now(UTC)
    row.status = STATUS_WITHDRAWN
    row.decided_at = now
    row.decided_by = None
    row.updated_at = now
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="suggestion.withdraw",
        entity_type="suggestion",
        entity_id=row.id,
        before=before,
        after={"fingerprint": row.fingerprint, "reason": reason},
    )
    return True


def _live_proposal_for(session: Session, row: Suggestion) -> Match | None:
    """The open proposal a match card mirrors, while confirming it would
    still act on something."""
    draft = MatchDraft.model_validate(row.draft)
    match = session.execute(
        select(Match).where(
            Match.expected_id == draft.expected_id,
            Match.posted_id == draft.posted_id,
            Match.state == "proposed",
        )
    ).scalar_one_or_none()
    if match is None:
        return None
    loaded = _match_rows(session, match)
    return match if loaded is not None and _actionable(session, match, *loaded) else None


def _reopen(
    session: Session,
    row: Suggestion,
    *,
    draft: dict[str, Any],
    evidence: dict[str, Any] | None,
    confidence: Decimal | None,
    subject_account_id: uuid.UUID,
    subject_payee_id: uuid.UUID | None,
    counterparty_account_id: uuid.UUID | None,
    actor_token_id: uuid.UUID | None,
    keep_snooze: bool = False,
) -> None:
    """A withdrawn or accepted mirror card whose subject is live again (a
    match proposed again, a pair a candidate again) opens once more: its
    decision fields are cleared, and it counts one more sighting.
    ``keep_snooze`` keeps a snooze the card carried when it was withdrawn
    (a transfer_pair card: "ask me later" outlives the withdrawal, #386
    review); a match card re-opens unsnoozed, as since decision 86."""
    reopened_from = row.status
    now = datetime.now(UTC)
    row.status = STATUS_OPEN
    row.draft = draft
    row.evidence = evidence
    row.confidence = confidence
    row.subject_account_id = subject_account_id
    row.subject_payee_id = subject_payee_id
    row.counterparty_account_id = counterparty_account_id
    if not keep_snooze:
        row.snooze_until = None
    row.decided_at = None
    row.decided_by = None
    row.decision_note = None
    row.reject_scope = None
    row.result_entity_type = None
    row.result_entity_id = None
    row.seen_count = (row.seen_count or 1) + 1
    row.last_seen_at = now
    row.updated_at = now
    session.flush()
    audit.record(
        session,
        actor_token_id=actor_token_id,
        action="suggestion.refresh",
        entity_type="suggestion",
        entity_id=row.id,
        after={
            "fingerprint": row.fingerprint,
            "seen_count": row.seen_count,
            "reopened_from": reopened_from,
        },
    )


# --------------------------------------------------------------------------
# transfer_pair — a transfer candidate as a card (#386, decision 102)
# --------------------------------------------------------------------------


def transfer_pair_fingerprint(pair_key: str) -> str:
    """Stable identity of a transfer_pair card, in plain text: the card key
    of its candidate (``<low id>:<high id>``, ``matching.card_keys`` — the
    first rows of the two correction chains, so a correction never gives a
    pair a new card; for rows never corrected it is the plain pair key, the
    ``dedup_key`` that ``transfer.candidate`` has always carried). Unordered,
    like the pair."""
    return f"{TRANSFER_PAIR_PREFIX}{pair_key}"


def _pair_ids(fingerprint: str) -> tuple[uuid.UUID, uuid.UUID]:
    low, high = fingerprint[len(TRANSFER_PAIR_PREFIX) :].split(":")
    return uuid.UUID(low), uuid.UUID(high)


def rejected_transfer_pair_rows(
    session: Session,
) -> dict[tuple[uuid.UUID, uuid.UUID], uuid.UUID]:
    """The rows of each rejected transfer_pair suggestion -> its id: the
    "not a transfer" memory (#386) that ``transfers._suppressed_pairs`` hands
    every AUTO link path, the candidate list and the inbox. The pair is
    remembered by bank line (``matching.lineage_pairs``): a row the bank
    posted since (a pending's posted successor) or a correction carried on
    (its replacement) is the same bank line, so the pair it forms with the
    other side stays rejected (#386 review). Without that, rejecting a
    pending pair would last only until its rows posted, and a rejected pair
    only until the categorize pass corrected a row — when a name signal
    could link it at once."""
    return {
        _pair_ids(fingerprint): row_id
        for row_id, fingerprint in session.execute(
            select(Suggestion.id, Suggestion.fingerprint).where(
                Suggestion.kind == KIND_TRANSFER_PAIR, Suggestion.status == STATUS_REJECTED
            )
        ).all()
    }


def open_transfer_pair_cards(session: Session) -> dict[str, uuid.UUID]:
    """Fingerprint -> id of every OPEN transfer_pair card, snoozed ones
    included: what the candidate list names as each pair's
    ``suggestion_id``."""
    return {
        fingerprint: row_id
        for row_id, fingerprint in session.execute(
            select(Suggestion.id, Suggestion.fingerprint).where(
                Suggestion.kind == KIND_TRANSFER_PAIR, Suggestion.status == STATUS_OPEN
            )
        ).all()
    }


def _transfer_pair_card(
    outgoing: Transaction, incoming: Transaction, *, amount: Decimal, gap_days: int
) -> tuple[TransferPairDraft, dict[str, Any], uuid.UUID, uuid.UUID] | None:
    """(draft, evidence, subject account, counterparty account): the money
    left the subject account and arrived in the counterparty one. The
    evidence is the pair itself, in the shape a transfer_link's confirmed
    pairs take (left, arrived, amount). One side may be a transfer waiting
    for the other (decision 196)."""
    out_leg, in_leg = _side_leg(outgoing, outgoing=True), _side_leg(incoming, outgoing=False)
    if out_leg is None or in_leg is None:
        return None
    moved = abs(Decimal(amount))
    draft = TransferPairDraft(
        outgoing_id=outgoing.id,
        incoming_id=incoming.id,
        from_account=out_leg.account.path,
        to_account=in_leg.account.path,
        amount=moved,
        outgoing_date=outgoing.date,
        incoming_date=incoming.date,
        date_gap_days=gap_days,
        outgoing_description=outgoing.description,
        incoming_description=incoming.description,
    )
    evidence: dict[str, Any] = {
        "occurrences": [
            {
                "date": outgoing.date.isoformat(),
                "incoming_date": incoming.date.isoformat(),
                "amount": str(moved),
                "outgoing_id": str(outgoing.id),
                "incoming_id": str(incoming.id),
            }
        ]
    }
    if any(
        len([p for p in tx.postings if not p.account.is_virtual]) > 1 for tx in (outgoing, incoming)
    ):
        # One side is a transfer waiting for this bank row (decision 196).
        evidence["joins_transfer"] = True
    return draft, evidence, out_leg.account_id, in_leg.account_id


def _create_transfer_pair(
    session: Session,
    *,
    fingerprint: str,
    draft: TransferPairDraft,
    evidence: dict[str, Any],
    subject_account_id: uuid.UUID,
    counterparty_account_id: uuid.UUID,
    actor_token_id: uuid.UUID | None,
) -> tuple[Suggestion, bool]:
    """``_create_once`` for a transfer_pair card: ``(row, created)``."""
    return _create_once(
        session,
        kind=KIND_TRANSFER_PAIR,
        draft=draft.stored(),
        source=SOURCE_DETECTED,
        fingerprint=fingerprint,
        subject_account_id=subject_account_id,
        subject_payee_id=None,
        counterparty_account_id=counterparty_account_id,
        evidence=evidence,
        confidence=None,  # nothing scores a candidate: amount and date are all it has
        detector=TRANSFER_PAIR_DETECTOR,
        detector_version=1,
        actor_token_id=actor_token_id,
        event_payload={
            "account": draft.from_account,
            "counterparty_account": draft.to_account,
            "amount": str(draft.amount),
        },
    )


def upsert_transfer_pair_suggestion(
    session: Session,
    *,
    outgoing: Transaction,
    incoming: Transaction,
    amount: Decimal,
    gap_days: int,
    actor_token_id: uuid.UUID | None = None,
) -> tuple[Suggestion | None, bool]:
    """The card for a transfer candidate (``transfers.sync_candidate_suggestions``):
    created, or re-opened when a withdrawn card's pair is a candidate again —
    ``(row, True)`` — or quietly refreshed when what it shows changed —
    ``(row, False)``. ``(None, False)`` when the pair was rejected: the
    memory stands (the sync should not have offered it)."""
    from purser import matching  # function-local: matching imports this module

    parts = _transfer_pair_card(outgoing, incoming, amount=amount, gap_days=gap_days)
    if parts is None:
        return None, False
    draft, evidence, subject_account_id, counterparty_account_id = parts
    fingerprint = transfer_pair_fingerprint(
        matching.card_keys(session, [(outgoing.id, incoming.id)])[(outgoing.id, incoming.id)]
    )
    stored = draft.stored()
    row = session.execute(
        select(Suggestion).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()
    if row is None:
        row, created = _create_transfer_pair(
            session,
            fingerprint=fingerprint,
            draft=draft,
            evidence=evidence,
            subject_account_id=subject_account_id,
            counterparty_account_id=counterparty_account_id,
            actor_token_id=actor_token_id,
        )
        if created:
            return row, True
        # Another session created it first: go on as with any existing row.
    if row.status == STATUS_REJECTED:
        return None, False
    if row.status == STATUS_OPEN:
        if row.draft != stored:
            # A moved account's path, an edited pending description: the card
            # shows the pair as it is now.
            row.draft = stored
            row.evidence = evidence
            row.subject_account_id = subject_account_id
            row.counterparty_account_id = counterparty_account_id
            row.updated_at = datetime.now(UTC)
            session.flush()
            audit.record(
                session,
                actor_token_id=actor_token_id,
                action="suggestion.refresh",
                entity_type="suggestion",
                entity_id=row.id,
                after={"fingerprint": fingerprint, "seen_count": row.seen_count},
            )
        return row, False
    _reopen(
        session,
        row,
        draft=stored,
        evidence=evidence,
        confidence=None,
        subject_account_id=subject_account_id,
        subject_payee_id=None,
        counterparty_account_id=counterparty_account_id,
        actor_token_id=actor_token_id,
        keep_snooze=True,
    )
    return row, True


def withdraw_transfer_pair(
    session: Session, row: Suggestion, *, actor_token_id: uuid.UUID | None, reason: str
) -> bool:
    """The sync's withdrawal of an open card whose pair stopped being a
    candidate (a row merged, absorbed, matched to a bill or voided; the pair
    unlinked; a closer row paired instead). False when it was no longer
    open: a person decided it meanwhile."""
    return _withdraw_orphan(session, row, actor_token_id=actor_token_id, reason=reason)


def on_transfer_pair_merged(
    session: Session,
    *,
    outgoing_id: uuid.UUID,
    incoming_id: uuid.UUID,
    merged_id: uuid.UUID,
    token_id: uuid.UUID | None,
    accepted: bool,
    reason: str,
    via_suggestion: uuid.UUID | None = None,
) -> None:
    """``matching._confirm_transfer_pair`` merged these two rows (#386). The
    open card for exactly this pair becomes ``accepted`` — the merged
    transfer is what it produced — only when ``accepted``: a person's (or
    agent's) explicit confirm of the pair, ``confirm_transfer``. Any other
    merge withdraws it, whoever ran it: the auto-linker, a conversion on the
    machine path (the categorize pass, a rule's apply-history) even under a
    token, an '[account]' edit that picked the counterpart itself — nobody
    decided the pair the card showed (#386 review). Any other open card
    naming either row is withdrawn: that row is gone. ``via_suggestion`` is
    the card being decided right now, which ``decide`` closes itself."""
    from purser import matching  # function-local: matching imports this module

    # Cards name the first row of each correction chain (``matching.card_keys``).
    roots = bank_lineage.correction_roots(session, (outgoing_id, incoming_id))
    fingerprint = transfer_pair_fingerprint(
        matching._pair_key(roots[outgoing_id], roots[incoming_id])
    )
    rows = session.execute(
        select(Suggestion)
        .where(
            Suggestion.kind == KIND_TRANSFER_PAIR,
            Suggestion.status == STATUS_OPEN,
            or_(
                Suggestion.fingerprint.contains(str(roots[outgoing_id]), autoescape=True),
                Suggestion.fingerprint.contains(str(roots[incoming_id]), autoescape=True),
            ),
        )
        .order_by(Suggestion.created_at, Suggestion.id)
    ).scalars()
    for row in list(rows):
        if row.id == via_suggestion:
            continue
        _close_card(
            session,
            row,
            status=STATUS_ACCEPTED
            if accepted and row.fingerprint == fingerprint
            else STATUS_WITHDRAWN,
            actor_token_id=token_id,
            reason=reason,
            result=("transaction", merged_id),
            withdraw_context={"merged_id": str(merged_id)},
        )


def reject_transfer_pair(
    session: Session,
    *,
    outgoing_id: uuid.UUID,
    incoming_id: uuid.UUID,
    token: ApiToken,
    note: str | None = None,
) -> tuple[Suggestion, bool]:
    """ "Not a transfer" for any candidate pair, with a card or without one
    and whatever its age (#386): the pair's transfer_pair row becomes
    ``rejected`` — written rejected when the pair has no card (its newer leg
    is older than the card window, or no pass has run since it appeared),
    the open or withdrawn card rejected otherwise — and from then on every
    AUTO link path, the candidate list and the inbox leave the pair alone.
    An explicit ``confirm_transfer`` can still link it, as after an unlink.

    Returns ``(row, changed)``; a pair already rejected comes back unchanged.
    Write scope, like rejecting the card. The ids may name rows that were
    corrected or posted since: each is followed to the row that carries its
    bank line now (#386 review), and those rows must still pair: both live
    in the transfer pool, exactly opposite amounts on two accounts, at most
    TRANSFER_WINDOW_MAX_DAYS apart (decision 195)."""
    if not security.can_write(token.scopes):
        raise SuggestionError("rejecting a transfer candidate requires write scope")
    from purser import matching  # function-local: matching imports this module

    heads = bank_lineage.current_rows(session, (outgoing_id, incoming_id))
    outgoing_id, incoming_id = heads[outgoing_id], heads[incoming_id]
    rejected = matching.lineage_pairs(session, rejected_transfer_pair_rows(session))
    already = rejected.get(outgoing_id, incoming_id)
    if already is not None:
        return get_suggestion(session, already), False
    live = matching.live_transfer_pair(session, outgoing_id, incoming_id)
    if live is None:
        raise SuggestionError(
            "these rows are not a transfer candidate: both must be live one-sided bank "
            "transactions of exactly opposite amounts on two accounts, at most "
            f"{core_matching.TRANSFER_WINDOW_MAX_DAYS} days apart"
        )
    pair, outgoing, incoming = live
    fingerprint = transfer_pair_fingerprint(
        matching.card_keys(session, [(outgoing.id, incoming.id)])[(outgoing.id, incoming.id)]
    )
    row = session.execute(
        select(Suggestion).where(Suggestion.fingerprint == fingerprint)
    ).scalar_one_or_none()
    if row is None:
        parts = _transfer_pair_card(
            outgoing, incoming, amount=pair.amount, gap_days=pair.date_gap_days
        )
        assert parts is not None  # live_transfer_pair returned one-sided rows
        draft, evidence, subject_account_id, counterparty_account_id = parts
        row, _ = _create_transfer_pair(
            session,
            fingerprint=fingerprint,
            draft=draft,
            evidence=evidence,
            subject_account_id=subject_account_id,
            counterparty_account_id=counterparty_account_id,
            actor_token_id=token.id,
        )
    if row.status == STATUS_REJECTED:
        return row, False  # rejected meanwhile by another session
    if note:
        row.decision_note = note
    _close_card(
        session,
        row,
        status=STATUS_REJECTED,
        actor_token_id=token.id,
        reason="transfer_candidates.reject",
    )
    return row, True


# --------------------------------------------------------------------------
# Deciding — dispatched on kind, a typed draft per kind
# --------------------------------------------------------------------------


def _apply_draft(
    session: Session, draft: ScheduleDraft, *, token: ApiToken, source: str
) -> Schedule:
    from purser import schedules as schedules_service

    created = schedules_service.create_schedule(
        session,
        name=draft.name,
        account_ref=draft.account,
        rrule=draft.rrule,
        amount_type=draft.amount_type,
        date_mode=draft.date_type,
        amount=draft.amount,
        choice=amount_choice.Request(
            amount_from=draft.amount_from,
            estimate_from=draft.estimate_from,
            estimate_count=draft.estimate_count,
            amount=draft.amount,
            amount_set=True,
        )
        if draft.amount_from is not None
        else None,
        token=token,
        payee_name=draft.payee,
        memo=draft.memo,
        category_path=draft.category,
        estimate_basis=draft.estimate_basis,
        autopost_policy=draft.autopost_policy,
        timing_varies=draft.timing_varies,
        source=source,
        dtstart=draft.dtstart,
        counterparty_account_ref=draft.counterparty_account,
        amount_match=draft.amount_match,
        within_amount=draft.within_amount,
        within_percent=draft.within_percent,
        payee_match=draft.payee_match,
        payee_match_texts=(
            [core_matching.BankText(t.text, anywhere=t.anywhere) for t in draft.payee_match_texts]
            if draft.payee_match_texts is not None
            else None
        ),
        tag_list=(
            tags_service.resolve(session, draft.tags or [])
            if draft.tag_ids is None
            else tags_service.by_ids(session, draft.tag_ids, hold=True)
        ),
    )
    assert isinstance(created, Schedule)  # a commit token never yields a suggestion
    return created


def _accept_trade_rule(
    session: Session,
    row: Suggestion,
    *,
    decision: str,
    edits: dict[str, Any] | None,
    token: ApiToken,
) -> tuple[Rule, dict[str, Any]]:
    """The categorize rule the draft describes, targeting "Securities trade"
    (``equity.securities``), created as a DRAFT: it marks nothing until it
    is activated, and history only through apply-history's dry run first
    (decision 46), exactly like any categorize rule."""
    stored = _edited_draft(row, decision, edits, TRADE_RULE_EDITABLE)
    try:
        draft = TradeRuleDraft.model_validate(stored)
    except ValidationError as exc:
        error = exc.errors()[0]
        where = ".".join(str(part) for part in error["loc"])
        raise SuggestionError(f"invalid trade_rule draft: {where}: {error['msg']}") from exc
    fields = {
        **trade_rule_fields(session, draft),
        "note": f"Accepted from trade-rule suggestion {row.id}",
    }
    try:
        created = rules_service.create(session, fields=fields, token=token, activate=False)
    except rules_service.RuleError as exc:
        raise SuggestionError(f"invalid trade_rule draft: {exc}") from exc
    return created, draft.stored()


def _edited_draft(
    row: Suggestion, decision: str, edits: dict[str, Any] | None, editable: frozenset[str]
) -> dict[str, Any]:
    stored = dict(row.draft)
    if decision != "edit_then_accept":
        return stored
    if not edits:
        raise SuggestionError("edit_then_accept needs edits")
    unknown = set(edits) - editable
    if unknown:
        hint = (
            f" (a trade_rule suggestion edits only {', '.join(sorted(editable))};"
            " its account is what it proposes)"
            if row.kind == KIND_TRADE_RULE
            else ""
        )
        raise SuggestionError(f"unknown draft fields: {', '.join(sorted(unknown))}{hint}")
    stored.update(edits)
    return stored


def follow_tag(session: Session, tag_id: uuid.UUID, now: Tag | None) -> None:
    """A tag was renamed (``now`` is the same one), is merged into ``now`` or
    is deleted (None): the proposed schedules nobody has decided follow it. A
    merge or a delete calls this before it takes the tag (see
    ``_accept_schedule``)."""
    for row in session.scalars(
        select(Suggestion)
        .where(Suggestion.kind == KIND_SCHEDULE, Suggestion.status == STATUS_OPEN)
        .order_by(Suggestion.id)
        .with_for_update()
    ):
        ids = [uuid.UUID(stored) for stored in row.draft.get("tag_ids") or ()]
        if tag_id not in ids:
            continue
        kept = {i for i in ids if i != tag_id} | ({now.id} if now is not None else set())
        draft = {k: v for k, v in row.draft.items() if k not in ("tags", "tag_ids")}
        if tags := tags_service.ordered(tags_service.by_ids(session, kept)):
            draft |= {"tags": [t.name for t in tags], "tag_ids": [str(t.id) for t in tags]}
        row.draft = draft


def _accept_schedule(
    session: Session,
    row: Suggestion,
    *,
    decision: str,
    edits: dict[str, Any] | None,
    token: ApiToken,
) -> tuple[Schedule, dict[str, Any]]:
    # The card before its tags, as ``follow_tag`` takes them.
    session.refresh(row, with_for_update=True)
    if row.status != STATUS_OPEN:
        raise SuggestionError(f"suggestion is already {row.status}")
    if not detector_evidence_current(row):
        raise SuggestionError(
            "This recurring pattern is stale. Run schedule detection again before creating it."
        )
    stored = _edited_draft(row, decision, edits, frozenset(ScheduleDraft.model_fields))
    if "tags" in (edits or {}):
        stored.pop("tag_ids", None)
    if not any((edits or {}).get(key) for key in _CHOICE_FIELDS) and any(
        stored.get(key) != row.draft.get(key) for key in ("amount_type", "estimate_basis")
    ):
        # Edited by the older names, which then say what the amount is.
        stored = {key: value for key, value in stored.items() if key not in _CHOICE_FIELDS}
    try:
        draft = ScheduleDraft.model_validate(stored)
    except ValidationError as exc:
        raise SuggestionError(f"invalid schedule draft: {exc.errors()[0]['msg']}") from exc
    created = _apply_draft(
        session, draft, token=token, source="detected" if row.source != "agent" else "agent"
    )
    return created, draft.stored()


def decide(
    session: Session,
    *,
    suggestion_id: uuid.UUID,
    decision: str,
    token: ApiToken,
    edits: dict[str, Any] | None = None,
    note: str | None = None,
    reject_scope: str = "exact",
    snooze_until: date_value_type | None = None,
    create_rule: bool = False,
    link_earlier: bool = False,
    confirm_links: int | None = None,
    difference_category: str | None = None,
    keep_for_schedule: bool = False,
) -> tuple[
    Suggestion,
    Schedule | Rule | Match | TransferPairConfirmed | SplitBackingAccepted | None,
]:
    """accept | edit_then_accept -> what the draft produces: an active
    schedule (``schedule``), a DRAFT categorize rule (``trade_rule``), the
    confirmed match (``match``), the merged transfer and its rule's outcome
    (``transfer_pair``), or the settled entry's rule outcome
    (``split_backing``); reject -> durable, scoped (a match card
    rejects exactly, and rejects its proposal; a transfer_pair card rejects
    exactly, and the auto paths remember it); snooze -> back in the inbox on
    the date (a match card's proposal stays live and keeps holding its bank
    row). Write scope for every decision: each one changes what Purser
    expects or links. ``create_rule`` (with ``link_earlier`` and
    ``confirm_links``) is a link's (decision 241): accepting a transfer_pair
    or a split_backing card only. ``difference_category`` (with
    ``keep_for_schedule``) is a match card's (decision 493)."""
    if not security.can_write(token.scopes):
        raise SuggestionError("deciding a suggestion requires write scope")
    if decision not in DECISIONS:
        raise SuggestionError(f"decision must be one of {', '.join(DECISIONS)}")
    from purser import schedule_changes, schedules

    row = get_suggestion(session, suggestion_id)
    target_schedule = None
    if row.kind == KIND_SCHEDULE_UPDATE:
        assert row.subject_schedule_id is not None
        target_schedule = schedules.get_schedule(session, row.subject_schedule_id, lock=True)
        session.refresh(row, with_for_update=True)
        if row.status == STATUS_WITHDRAWN:
            raise schedule_changes.withdrew(row)
        if decision == "edit_then_accept" or edits:
            raise SuggestionError("Accept the proposed values as shown.")
        if decision == "reject" and reject_scope != "exact":
            raise SuggestionError("Reject this schedule change with reject_scope=exact.")
    if (create_rule or link_earlier or confirm_links is not None) and not (
        decision == "accept" and row.kind in (KIND_TRANSFER_PAIR, KIND_SPLIT_BACKING)
    ):
        raise SuggestionError(
            "create_rule, link_earlier and confirm_links go with accepting a transfer_pair or a "
            "split_backing card: the link they automate"
        )
    if (difference_category is not None or keep_for_schedule) and not (
        decision == "accept" and row.kind == KIND_MATCH
    ):
        raise SuggestionError(
            "difference_category and keep_for_schedule go with accepting a match card"
        )
    if row.status != STATUS_OPEN:
        raise SuggestionError(f"suggestion is already {row.status}")
    before = {
        "status": row.status,
        "snooze_until": (row.snooze_until.isoformat() if row.snooze_until else None),
    }
    now = datetime.now(UTC)
    created: Schedule | Rule | Match | TransferPairConfirmed | SplitBackingAccepted | None = None

    if row.kind == KIND_SPLIT and decision in ("accept", "edit_then_accept"):
        from purser import (  # function-local: these import this module
            matching as matching_service,
        )
        from purser import schedule_lines, splits

        draft = SplitDraft.model_validate(row.draft)
        single_schedule_line = draft.schedule_id is not None and len(draft.lines) == 1
        if decision == "edit_then_accept":
            unknown = set(edits or {}) - SPLIT_EDITABLE
            if unknown or not edits:
                raise SuggestionError("a split suggestion takes edits to lines only")
            try:
                draft = SplitDraft.model_validate({**draft.stored(), "lines": edits["lines"]})
            except ValidationError as exc:
                raise SuggestionError(f"invalid lines: {exc.errors()[0]['msg']}") from exc
        head = bank_lineage.current_rows(session, [draft.transaction_id])[draft.transaction_id]
        tx = ledger_service.get_transaction(session, head)
        # The schedule's line tags; lines of a row split before keep theirs.
        line_tags = schedule_lines.card_tags(
            session,
            draft.schedule_id,
            [(line.target, line.amount, line.memo) for line in draft.lines],
            tx,
        )
        if (
            single_schedule_line
            and len(draft.lines) == 1
            and core_ledger.parse_transfer_target(draft.lines[0].target) is None
        ):
            line = draft.lines[0]
            own = splits.own_leg(tx)
            if (
                own is None
                or tx.split_account_id is not None
                or line.amount != own.amount
                or line.backing_ids
            ):
                raise SuggestionError("give one category for the whole transaction amount")
            # Accepting the category is a person's decision even when the
            # match already assigned the same category.
            on_line = matching_service._live_matches_on_lineage(session, [tx]).get(tx.id, [])
            match_id = next((m.id for m in on_line if m.state == "confirmed"), None)
            booked = ledger_service.update_transaction(
                session, tx_id=head, category_ref=line.target, token=token, via_suggestion=row.id
            )
            result_id = booked.id
            assert draft.schedule_id is not None  # a card with one line is a schedule's
            tags_service.from_only_line(
                session,
                booked,
                line_tags[0],
                by=match_id or draft.schedule_id,
                why=tags_service.of_schedule(draft.schedule_id),
                token_id=token.id,
            )
        else:
            result = splits.split_transaction(
                session,
                tx_id=head,
                lines=[
                    splits.LineInput(
                        target=line.target,
                        amount=line.amount,
                        memo=line.memo,
                        backing_ids=tuple(line.backing_ids),
                        tags=own or None,
                    )
                    for line, own in zip(draft.lines, line_tags, strict=True)
                ],
                token=token,
                via_suggestion=row.id,
                allow_sole_account=single_schedule_line,
            )
            result_id = uuid.UUID(result["transaction_id"])
        row.status = STATUS_ACCEPTED
        row.result_entity_type = "transaction"
        row.result_entity_id = result_id
        row.draft = draft.stored()
    elif row.kind == KIND_SPLIT_BACKING and decision != "snooze":
        if decision == "edit_then_accept":
            raise SuggestionError(
                "a split_backing suggestion has nothing to edit — to match the line to"
                " other bank transactions, re-split with backing_ids (split_transaction)"
            )
        if decision == "reject" and reject_scope != "exact":
            raise SuggestionError(
                "a split_backing suggestion is rejected exactly (reject_scope=exact): it names"
                " one line and its bank transactions"
            )
        if decision == "accept":
            from purser import (
                link_rules,
                split_backing,  # function-local: it imports this module
            )

            link_rules.check_flags(create_rule=create_rule, link_earlier=link_earlier)
            backing = SplitBackingDraft.model_validate(row.draft)
            # Drafted before the merge: the rows' categories move with it.
            link_draft = link_rules.draft(
                session, [backing.split_transaction_id, *(r.id for r in backing.rows)]
            )
            # Locks the split, its rows, then this card, and re-reads the
            # card's status under that lock (#627 release review L1).
            backed = split_backing.accept_card(session, row, token=token)
            row.status = STATUS_ACCEPTED
            row.result_entity_type = "transaction"
            row.result_entity_id = backed.id
            created = SplitBackingAccepted(
                outcome=link_rules.apply(
                    session,
                    link_draft,
                    linked={"merge_id": str(row.draft.get("merge_id"))},
                    token=token,
                    create_rule=create_rule,
                    link_earlier=link_earlier,
                    confirm_links=confirm_links,
                )
            )
        else:
            # Read under the card's lock: an attach or an accept that holds
            # it is waited for, and a decision made meanwhile stands.
            if not _still_open(session, row):
                raise SuggestionError(f"suggestion is already {row.status}")
            row.status = STATUS_REJECTED
            row.reject_scope = "exact"
    elif row.kind == KIND_TRANSFER_PAIR and decision != "snooze":
        if decision == "edit_then_accept":
            raise SuggestionError(
                "a transfer_pair suggestion has nothing to edit — use confirm_transfer to link"
                " other rows"
            )
        if decision == "reject" and reject_scope != "exact":
            raise SuggestionError(
                "a transfer_pair suggestion is rejected exactly (reject_scope=exact): it names"
                " one pair"
            )
        from purser import matching  # function-local: matching imports this module

        # The card names the rows of its last refresh; a correction since
        # (the categorize pass) moved a bank line onto a replacement, which
        # is what a decision acts on (#386 review).
        pair = TransferPairDraft.model_validate(row.draft)
        heads = bank_lineage.current_rows(session, (pair.outgoing_id, pair.incoming_id))
        live = matching.live_transfer_pair(
            session, heads[pair.outgoing_id], heads[pair.incoming_id]
        )
        if live is None:
            _withdraw_orphan(session, row, actor_token_id=token.id, reason="no_longer_candidate")
            raise SuggestionWithdrawn(
                "this pair is no longer a transfer candidate — a row was linked, matched,"
                " corrected or voided; the suggestion is withdrawn"
            )
        if decision == "accept":
            merged, outcome = matching.confirm_transfer_linked(
                session,
                outgoing_id=live[1].id,
                incoming_id=live[2].id,
                token=token,
                via_suggestion=row.id,
                create_rule=create_rule,
                link_earlier=link_earlier,
                confirm_links=confirm_links,
            )
            created = TransferPairConfirmed(merged=merged, outcome=outcome)
            row.status = STATUS_ACCEPTED
            row.result_entity_type = "transaction"
            row.result_entity_id = merged.id
        else:
            row.status = STATUS_REJECTED
            row.reject_scope = "exact"
    elif row.kind == KIND_SIGN_CHANGE and decision != "snooze":
        # Acknowledging is all there is (#638): accept or reject closes the
        # episode; only an original no card has reported opens a new one.
        if decision == "edit_then_accept":
            raise SuggestionError(
                "a sign change has nothing to edit — acknowledge it (accept), or change the"
                " account's feed_invert"
            )
        if decision == "reject" and reject_scope != "exact":
            raise SuggestionError("a sign change is acknowledged exactly (reject_scope=exact)")
        if decision == "accept":
            row.status = STATUS_ACCEPTED
        else:
            row.status = STATUS_REJECTED
            row.reject_scope = "exact"
    elif row.kind == KIND_MATCH and decision != "snooze":
        if decision == "edit_then_accept":
            raise SuggestionError(
                "a match suggestion has nothing to edit — use match to pick another bank "
                "transaction"
            )
        if decision == "reject" and reject_scope != "exact":
            raise SuggestionError(
                "a match suggestion is rejected exactly (reject_scope=exact): it names one pair"
            )
        proposal = _live_proposal_for(session, row)
        if proposal is None:
            _withdraw_orphan(session, row, actor_token_id=token.id, reason="no_longer_proposed")
            raise SuggestionWithdrawn(
                "this match is no longer proposed — it was decided, or its rows moved on;"
                " the suggestion is withdrawn"
            )
        from purser import matching  # function-local: matching imports this module

        if decision == "accept":
            created = matching.confirm_match(
                session,
                match_id=proposal.id,
                token=token,
                via_suggestion=row.id,
                difference=matching.difference_choice(difference_category, keep_for_schedule),
            )
            row.status = STATUS_ACCEPTED
            row.result_entity_type = "match"
            row.result_entity_id = created.id
        else:
            created = matching.reject_match(
                session, match_id=proposal.id, token=token, via_suggestion=row.id
            )
            row.status = STATUS_REJECTED
            row.reject_scope = "exact"
    elif target_schedule is not None and decision == "accept":
        created = schedule_changes.accept(session, row, target_schedule, token)
        row.result_entity_type = "schedule"
        row.result_entity_id = created.id
    elif decision in ("accept", "edit_then_accept"):
        if row.kind == KIND_TRADE_RULE:
            created, applied = _accept_trade_rule(
                session, row, decision=decision, edits=edits, token=token
            )
            row.result_entity_type = "rule"
        else:
            created, applied = _accept_schedule(
                session, row, decision=decision, edits=edits, token=token
            )
            row.result_entity_type = "schedule"
        row.status = STATUS_ACCEPTED
        row.result_entity_id = created.id
        row.draft = applied
    elif decision == "reject":
        if reject_scope not in REJECT_SCOPES:
            raise SuggestionError("reject_scope must be exact | counterparty")
        row.status = STATUS_REJECTED
        row.reject_scope = reject_scope
    else:  # snooze
        row.snooze_until = snooze_until or (
            clock.ledger_today() + timedelta(days=DEFAULT_SNOOZE_DAYS)
        )
        if row.snooze_until <= clock.ledger_today():
            raise SuggestionError("snooze_until must be in the future")

    if decision != "snooze":
        row.decided_at = now
        row.decided_by = token.id
    if note:
        row.decision_note = note
    row.updated_at = now
    session.flush()
    _record_decision(session, row, decision=decision, before=before, token=token)
    return row, created


def _record_decision(
    session: Session, row: Suggestion, *, decision: str, before: dict[str, Any], token: ApiToken
) -> None:
    """A decision's audit row and its ``suggestion.decided`` event: what
    ``decide`` records for one card and ``reject_all`` for each."""
    audit.record(
        session,
        actor_token_id=token.id,
        action="suggestion.decide",
        entity_type="suggestion",
        entity_id=row.id,
        before=before,
        after={
            "decision": decision,
            "status": row.status,
            "reject_scope": row.reject_scope,
            "snooze_until": row.snooze_until.isoformat() if row.snooze_until else None,
            "result_entity_id": str(row.result_entity_id) if row.result_entity_id else None,
        },
    )
    events.emit(
        session,
        type_="suggestion.decided",
        entity_type="suggestion",
        entity_id=row.id,
        payload={
            "kind": row.kind,
            "decision": decision,
            "status": row.status,
            "result_entity_type": row.result_entity_type,
            "result_entity_id": str(row.result_entity_id) if row.result_entity_id else None,
        },
    )


# The kinds whose reject is decide's plain branch (status rejected, nothing
# else touched): the kinds a Recommendations type holds, which reject_all
# rejects together (#1192, decision 235).
PLAIN_REJECT_KINDS = frozenset({KIND_SCHEDULE, KIND_SPLIT, KIND_TRADE_RULE})


def reject_all(session: Session, rows: Sequence[Suggestion], *, token: ApiToken) -> None:
    """Reject every one of ``rows`` (open cards of ``PLAIN_REJECT_KINDS``,
    read and locked with ``open_rows``) exactly, as ``decide`` rejects
    one: durable, remembered by its fingerprint, one ``suggestion.decide``
    audit row and one ``suggestion.decided`` event each, no undo (#1192,
    decision 235). One transaction and one flush at the end: one batched
    update, then an audit row and an event inserted per card. Write scope."""
    if not security.can_write(token.scopes):
        raise SuggestionError("deciding a suggestion requires write scope")
    other = {row.kind for row in rows} - PLAIN_REJECT_KINDS
    if other:
        raise SuggestionError(f"cannot reject {', '.join(sorted(other))} cards together")
    now = datetime.now(UTC)
    for row in rows:
        before = {
            "status": row.status,
            "snooze_until": (row.snooze_until.isoformat() if row.snooze_until else None),
        }
        row.status = STATUS_REJECTED
        row.reject_scope = "exact"
        row.decided_at = now
        row.decided_by = token.id
        row.updated_at = now
        _record_decision(session, row, decision="reject", before=before, token=token)
    session.flush()


def undo_match_decision(
    session: Session, *, suggestion_id: uuid.UUID, token: ApiToken
) -> Suggestion:
    """Take back a decision on a match card (#705): an accepted
    card's match goes back to review (``matching.return_to_review``) and a
    rejected card's pair is proposed again, which also forgets the rejection.
    Either way the card is open again, its proposal marked ``returned`` so
    the matcher leaves it to the person. Refused when the rows moved on — the
    bank row matched elsewhere, the scheduled transaction settled — and for
    any other card or status. Write scope."""
    from purser import (  # function-local: they import this module
        matching,
        occurrences,
        transaction_identity,
    )

    if not security.can_write(token.scopes):
        raise SuggestionError("undoing a decision requires write scope")
    row = get_suggestion(session, suggestion_id)
    if row.kind == KIND_SPLIT_BACKING:
        # An attach (automatic or accepted) is undone by detaching its rows,
        # which is remembered; a rejection by opening the card again (#627).
        from purser import split_backing  # function-local: it imports this module

        return split_backing.undo_card(session, row, token=token)
    if row.kind != KIND_MATCH:
        raise SuggestionError("only a match or split_backing card's decision can be undone")
    before = {"status": row.status}
    if row.status == STATUS_ACCEPTED:
        if row.result_entity_id is None:
            raise SuggestionError("this card records no match to undo")
        match = session.get(Match, row.result_entity_id)
        if match is None or match.state != "confirmed":
            raise SuggestionError("that match is no longer confirmed; nothing to undo")
        proposal = matching.return_to_review(session, match_id=match.id, token=token)
    elif row.status == STATUS_REJECTED:
        draft = MatchDraft.model_validate(row.draft)
        expected = session.get(Transaction, draft.expected_id)
        if expected is None or session.get(Transaction, draft.posted_id) is None:
            raise SuggestionError("the transactions behind this card are gone; nothing to undo")
        # A released match opened the entry again as a new row.
        expected_id = expected.id
        if expected.schedule_id is None:
            expected_id = transaction_identity.resolve(session, expected.id, role="occurrence")
        elif expected.occurrence_date is not None:
            holder = occurrences.slot_holder(
                session, expected.schedule_id, expected.occurrence_date
            )
            expected_id = holder.id if holder is not None else expected.id
        posted_id = bank_lineage.current_rows(session, [draft.posted_id])[draft.posted_id]
        proposal = matching.propose_pair(
            session,
            expected=matching._load_tx(session, expected_id),
            posted=matching._load_tx(session, posted_id),
            reason="returned",
            actor_token_id=token.id,
            via="undo_reject",
        )
    else:
        raise SuggestionError(f"suggestion is {row.status}; only a decided card can be undone")
    # The open card is this one, unless the bank row was corrected since: its
    # fingerprint names what the reopened entry keeps, and the bank row's id.
    reopened_for = session.get(Transaction, proposal.expected_id)
    assert reopened_for is not None
    open_row = session.execute(
        select(Suggestion).where(
            Suggestion.fingerprint == match_fingerprint(reopened_for, proposal.posted_id)
        )
    ).scalar_one_or_none()
    if open_row is None or open_row.status != STATUS_OPEN:
        raise SuggestionError("the pair could not be put back in review")
    audit.record(
        session,
        actor_token_id=token.id,
        action="suggestion.undo",
        entity_type="suggestion",
        entity_id=row.id,
        before=before,
        after={"status": open_row.status, "open_suggestion_id": str(open_row.id)},
    )
    return open_row


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


def _check_kind(kind: str | None) -> None:
    if kind is not None and kind not in KINDS:
        raise SuggestionError(f"kind must be one of {', '.join(KINDS)}")


def _check_status(status: str) -> None:
    if status != "all" and status not in STATUSES:
        raise SuggestionError(f"status must be one of {', '.join((*STATUSES, 'all'))}")


def _live_match_fingerprints(session: Session) -> set[str]:
    """Read the source of truth, including before a scheduled cleanup runs.

    Fingerprints are plaintext identities. One join finds the proposals;
    only groups need the extra receipt and pending-entry reads.
    """
    from purser import due_entries, matching

    posted = aliased(Transaction)
    pending_transfer = Match.restore_expected_status.is_not_distinct_from("pending")
    pairs = session.execute(
        select(
            Transaction, Match.posted_id, pending_transfer, matching.grouped_receipt_clause(posted)
        )
        .join(Match, Match.expected_id == Transaction.id)
        .join(posted, posted.id == Match.posted_id)
        .where(
            Match.state == "proposed",
            or_(
                pending_transfer,
                and_(
                    due_entries.open_clause(),
                    posted.status.in_(matching.MATCHABLE_STATUSES),
                    posted.superseded_by.is_(None),
                ),
            ),
        )
    ).all()
    occupied = matching.receipts_claimed_elsewhere(
        session, {posted_id for _, posted_id, pending, grouped in pairs if grouped and not pending}
    )
    fingerprints = {
        match_fingerprint(expected, posted_id)
        for expected, posted_id, pending, _ in pairs
        if not pending and posted_id not in occupied
    }
    if any(pending for _, _, pending, _ in pairs):
        fingerprints.update(
            match_fingerprint(expected, match.posted_id)
            for match, expected, eligible in matching.pending_transfer_proposals(session)
            if eligible
        )
    return fingerprints


def detector_evidence_current(row: Suggestion) -> bool:
    """Check detector-owned evidence without mutating a GET or an agent draft.

    The nightly detector refreshes from the ledger and audits withdrawals.
    This read-time gate also hides a lapsed card before that job runs.
    """
    if row.kind != KIND_SCHEDULE or row.detector != "recurrence_v2":
        return True
    from purser.core import recurrence

    evidence = (row.evidence or {}).get("occurrences", [])
    occurrences = [
        recurrence.Occurrence(
            date=date_value_type.fromisoformat(o["date"]), amount=Decimal(str(o["amount"]))
        )
        for o in evidence
    ]
    return recurrence.detect(occurrences, today=clock.ledger_today()) is not None


def withdraw_missing_schedules(
    session: Session,
    *,
    fingerprints: set[str],
    account_id: uuid.UUID | None,
    counterparty_id: uuid.UUID | None,
    actor_token_id: uuid.UUID | None,
) -> None:
    """Retire detector-owned proposals absent from the completed scan's scope."""
    query = select(Suggestion).where(
        Suggestion.kind == KIND_SCHEDULE,
        Suggestion.status == STATUS_OPEN,
        Suggestion.detector == "recurrence_v2",
        Suggestion.fingerprint.not_in(fingerprints),
    )
    if account_id is not None:
        query = query.where(Suggestion.subject_account_id == account_id)
    if counterparty_id is not None:
        query = query.where(Suggestion.counterparty_account_id == counterparty_id)
    for row in session.scalars(query):
        _close_card(
            session,
            row,
            status=STATUS_WITHDRAWN,
            actor_token_id=actor_token_id,
            reason="recurring pattern no longer supported by current history",
        )


def _live_card_clause(session: Session) -> Any:
    stale = [
        row.id
        for row in session.scalars(
            select(Suggestion).where(
                Suggestion.kind == KIND_SCHEDULE,
                Suggestion.status == STATUS_OPEN,
                Suggestion.detector == "recurrence_v2",
            )
        )
        if not detector_evidence_current(row)
    ]
    return and_(
        or_(
            Suggestion.kind != KIND_MATCH,
            Suggestion.fingerprint.in_(_live_match_fingerprints(session)),
        ),
        Suggestion.id.not_in(stale),
        held_split_clause(),
    )


def held_split_clause() -> Any:
    """SQL: the row is not a split card of a bank row a proposed match waits
    on (#1486, decision 412): a match recommendation decides what such a row
    becomes, so its split card is not offered until the proposal is rejected
    (it comes back) or confirmed (it is withdrawn). A card names its row by
    the first row of the row's correction chain; the proposal may sit on a
    correction's replacement, so the walk follows ``reverses_id`` back
    (replacement -> reversal -> the row it corrected). Part of the card
    query itself: no statement of its own."""
    walk = (
        select(Match.posted_id.label("cur"))
        .where(Match.state == "proposed")
        .cte("held_split_walk", recursive=True)
    )
    replacement = aliased(Transaction)
    reversal = aliased(Transaction)
    walk = walk.union(
        select(reversal.reverses_id)
        .join(replacement, replacement.reverses_id == reversal.id)
        .join(walk, walk.c.cur == replacement.id)
        .where(reversal.reverses_id.is_not(None))
    )
    return Suggestion.fingerprint.not_in(
        select(func.concat(SPLIT_PREFIX, cast(walk.c.cur, String)))
    )


def list_suggestions(
    session: Session,
    *,
    status: str = STATUS_OPEN,
    kind: str | None = None,
    account_ref: str | None = None,
    include_snoozed: bool = False,
    limit: int = LIST_MAX_ROWS,
    offset: int = 0,
    sort: str = "confidence",
) -> list[Suggestion]:
    """One page of the inbox, by confidence (unscored rows last), then age;
    ``offset`` skips the rows of earlier pages — the order is total, so the
    pages never overlap or skip a row while nothing changes. ``difference``
    puts match cards with the largest difference (relative to the scheduled
    amount) first (#705) and orders every other kind as ``confidence``; the
    draft is encrypted, so that order is made here, over the filtered rows."""
    _check_kind(kind)
    _check_status(status)
    if offset < 0:
        raise SuggestionError("offset must not be negative")
    if sort not in SORTS:
        raise SuggestionError(f"sort must be one of {', '.join(SORTS)}")
    order = [Suggestion.created_at, Suggestion.id]
    stmt = (
        select(Suggestion)
        .options(
            selectinload(Suggestion.subject_schedule).load_only(Schedule.name, Schedule.currency)
        )
        .order_by(
            *([Suggestion.confidence.desc().nulls_last(), *order] if sort != "oldest" else order)
        )
    )
    if status != "all":
        stmt = stmt.where(Suggestion.status == status)
        if status == STATUS_OPEN:
            stmt = stmt.where(_live_card_clause(session))
    if kind is not None:
        stmt = stmt.where(Suggestion.kind == kind)
    if account_ref is not None:
        account = ledger_service.resolve_account(session, account_ref)
        stmt = stmt.where(
            or_(
                Suggestion.subject_account_id == account.id,
                Suggestion.counterparty_account_id == account.id,
            )
        )
    if status == STATUS_OPEN and not include_snoozed:
        stmt = stmt.where(
            or_(Suggestion.snooze_until.is_(None), Suggestion.snooze_until <= clock.ledger_today())
        )
    if sort == "difference":
        rows = list(session.execute(stmt).scalars())
        # Stable: rows of equal difference (and every non-match row, keyed 0)
        # keep the confidence order.
        rows.sort(key=_difference_key)
        return rows[offset : offset + min(limit, LIST_MAX_ROWS)]
    return list(session.execute(stmt.offset(offset).limit(min(limit, LIST_MAX_ROWS))).scalars())


SORTS = ("confidence", "oldest", "difference")


def _difference_key(row: Suggestion) -> Decimal:
    """A match card's sort key under ``difference``: minus its difference
    relative to the scheduled amount, so the largest comes first; every other
    kind sorts after the matches."""
    if row.kind != KIND_MATCH:
        return Decimal(1)
    draft = row.draft or {}
    try:
        expected = abs(Decimal(str(draft.get("expected_amount"))))
        variance = abs(Decimal(str(draft.get("variance"))))
    except (InvalidOperation, TypeError):
        return Decimal(0)
    if expected == 0:
        return -variance
    return -(variance / expected)


def open_counts(session: Session, *, account_ref: str | None = None) -> dict[str, int]:
    """Open, un-snoozed rows of every kind, zero included: each kind's total
    beside the page the inbox lists, so a page never hides how many wait
    (#386 review)."""
    counts = dict.fromkeys(KINDS, 0)
    stmt = select(Suggestion.kind, func.count(Suggestion.id)).where(
        *_open_clauses(session, account_ref)
    )
    for kind, count in session.execute(stmt.group_by(Suggestion.kind)):
        counts[kind] = int(count)
    return counts


def _open_clauses(session: Session, account_ref: str | None) -> list[Any]:
    """The cards ``open_counts`` counts: open, live, not snoozed, and on
    ``account_ref`` (either side) when given."""
    clauses = [
        Suggestion.status == STATUS_OPEN,
        _live_card_clause(session),
        or_(Suggestion.snooze_until.is_(None), Suggestion.snooze_until <= clock.ledger_today()),
    ]
    if account_ref is not None:
        account = ledger_service.resolve_account(session, account_ref)
        clauses.append(
            or_(
                Suggestion.subject_account_id == account.id,
                Suggestion.counterparty_account_id == account.id,
            )
        )
    return clauses


def open_rows(
    session: Session, *, kinds: Sequence[str], account_ref: str | None = None
) -> list[Suggestion]:
    """Every card of ``kinds`` that ``open_counts`` counts (so their number
    is the kinds' counts), locked until the transaction ends: a decision
    made meanwhile is waited for, and its card is then no longer open
    (#1192)."""
    for kind in kinds:
        _check_kind(kind)
    stmt = (
        select(Suggestion)
        .where(Suggestion.kind.in_(kinds), *_open_clauses(session, account_ref))
        .order_by(Suggestion.created_at, Suggestion.id)
        .with_for_update()
    )
    return list(session.scalars(stmt))


def open_count(
    session: Session, *, account_id: uuid.UUID | None = None, kind: str | None = None
) -> int:
    """Open, un-snoozed rows — all kinds (the inbox), or one ``kind``: the
    forecast and the subscription radar count only schedule suggestions,
    since the other kinds change no expected transaction."""
    _check_kind(kind)
    stmt = select(func.count(Suggestion.id)).where(
        Suggestion.status == STATUS_OPEN,
        or_(Suggestion.snooze_until.is_(None), Suggestion.snooze_until <= clock.ledger_today()),
    )
    if kind is not None:
        stmt = stmt.where(Suggestion.kind == kind)
    if account_id is not None:
        stmt = stmt.where(
            or_(
                Suggestion.subject_account_id == account_id,
                Suggestion.counterparty_account_id == account_id,
            )
        )
    return int(session.execute(stmt).scalar_one())


def path_leaf_label(path: str) -> str:
    """A path no account carries any more (a deleted category, a system
    account such as ``equity.securities``) as words: its last label,
    humanized — the Purser UI's ``pathLeafLabel``, so both read alike."""
    leaf = next((label for label in reversed(path.split(".")) if label), path)
    words = re.sub(r"\s+", " ", re.sub(r"[_-]+", " ", leaf)).strip()
    return words[:1].upper() + words[1:] if words else path


class AccountNames:
    """Path -> the name a person knows an account or category by (#552). A
    headline reads accounts by name ("on Checking", never "on
    assets.checking"); the draft keeps the paths accept applies and tool
    calls take. Loaded on first use, once per response: build one and pass
    it to every row of a page."""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._by_path: dict[str, str] | None = None

    def __call__(self, path: object) -> str:
        text = str(path) if path else ""
        if not text:
            return ""
        if self._by_path is None:
            rows = self._session.execute(select(Account.path, Account.name))
            self._by_path = {str(path): name for path, name in rows}
        return self._by_path.get(text) or path_leaf_label(text)


ESTIMATE_MARK = "\u2248"


def estimate_text(amount: Decimal) -> str:
    """An estimated amount in text (#556): "≈ 1200.00" — U+2248, a space,
    then the amount to the cent, a negative one with a real minus sign
    (U+2212): the mark the Purser UI and the widgets show too.
    ``privacy.amount_forms`` knows the U+2212 spelling, so a withheld amount
    is still removed."""
    cents = amount.quantize(Decimal("0.01"))
    text = str(abs(cents) if cents.is_zero() else cents)
    if text.startswith("-"):
        text = MINUS_SIGN + text[1:]
    return f"{ESTIMATE_MARK} {text}"


def headline(row: Suggestion, names: AccountNames, *, draft: dict[str, Any] | None = None) -> str:
    """One line an agent (or a card) can show — for a schedule who, cadence
    and how much; for a transfer link the pair and the payee it is scoped
    to; for a match the bill against the bank row and the variance; for a
    transfer pair the amount, where it left and arrived, and when.

    Accounts read by name (#552): people read what an agent relays, and they
    know "Checking", not ``assets.checking``. The draft beside it keeps the
    paths. Amounts stay plain decimal strings, the spellings the privacy
    scrubber removes when a call withholds amounts (``privacy.amount_forms``);
    an estimated schedule amount is marked as one (:func:`estimate_text`)."""
    draft = row.draft if draft is None else draft
    if row.kind == KIND_SCHEDULE_UPDATE:
        schedule = row.subject_schedule
        return (
            f"Proposed schedule change for {schedule.name}"
            if schedule
            else "Proposed schedule change"
        )
    if row.kind == KIND_SPLIT_BACKING:
        rows = draft.get("rows") or []
        total = sum((Decimal(str(r.get("amount"))) for r in rows), Decimal(0))
        which = (
            f"the {total.quantize(Decimal('0.01'))} transaction of {rows[0].get('date')}"
            if len(rows) == 1
            else f"{len(rows)} transactions of {rows[0].get('date') if rows else '?'}"
            f" ({total.quantize(Decimal('0.01'))} together)"
        )
        verb = "Matched" if draft.get("automatic") else "Match"
        return (
            f"{verb} {which} on {names(draft.get('account'))} to the split entry of"
            f" {draft.get('split_date')} from {names(draft.get('split_account'))}"
            f" (its line to {names(draft.get('account'))})"
        )
    if row.kind == KIND_SPLIT:
        row_amount = Decimal(str(draft.get("amount"))).quantize(Decimal("0.01"))
        how = (
            f"into its schedule's lines (schedule {draft.get('schedule')})"
            if draft.get("schedule_id")
            else "like last time"
        )
        return (
            f"Split the {row_amount} transaction of {draft.get('date')} on "
            f"{names(draft.get('account'))}"
            f" {how} ({len(draft.get('lines') or [])} lines)"
        )
    if row.kind == KIND_TRANSFER_PAIR:
        moved = Decimal(str(draft.get("amount"))).quantize(Decimal("0.01"))
        joins = bool((row.evidence or {}).get("joins_transfer"))
        return (
            f"Link {moved} from {names(draft.get('from_account'))} ({draft.get('outgoing_date')})"
            f" to {names(draft.get('to_account'))} ({draft.get('incoming_date')}) as one transfer"
            + (
                "; until it is decided, the recorded transfer and this bank transaction both count"
                if joins
                else ""
            )
        )
    if row.kind == KIND_MATCH:
        cents = Decimal("0.01")
        expected = Decimal(str(draft.get("expected_amount"))).quantize(cents)
        posted = Decimal(str(draft.get("posted_amount"))).quantize(cents)
        scheduled = estimate_text(expected) if draft.get("amount_estimated") else str(expected)
        # The difference in words (#705): "+583.20" on a payment meant paid less.
        more = abs(posted) - abs(expected)
        difference = (
            "same amount"
            if more == 0
            else f"{abs(more)} {'more' if more > 0 else 'less'} than scheduled"
        )
        # A card raised because the bank words the payee its own way asks
        # that question first (decision 397): it is no payment variation.
        who = (
            f"Is this {draft.get('label')}? "
            if draft.get("reason") == "payee"
            else f"{draft.get('label')}: "
        )
        return (
            f"{who}{posted} on {draft.get('posted_date')} against {scheduled}"
            f" scheduled {draft.get('expected_date')} on {names(draft.get('account'))}"
            f" — {difference}"
        )
    if row.kind == KIND_SIGN_CHANGE:
        count = int(draft.get("count") or 0)
        rows = "1 transaction" if count == 1 else f"{count} transactions"
        return (
            f"The bank re-sent {rows} on {names(draft.get('account'))} with the opposite sign:"
            " it may have changed how it signs amounts"
        )
    if row.kind == KIND_TRADE_RULE:
        # The text predicate stays in the draft (withheld like other bank
        # text), never in the headline.
        which = {"debit": "buy (money out)", "credit": "sell (money in)"}.get(
            str(draft.get("direction")), "buy or sell"
        )
        return (
            f"Mark {which} rows like the one you marked on {names(draft.get('account'))} as a"
            " securities trade, with a rule"
        )
    if row.kind == KIND_TRANSFER_LINK:
        if draft.get("payee_prefix"):
            return (
                f"Link transfers between {names(draft.get('from_account'))} and"
                f" {names(draft.get('to_account'))} when the payee starts with"
                f" {str(draft.get('payee_prefix')).upper()}"
            )
        return (
            f"Link transfers between {names(draft.get('from_account'))} and"
            f" {names(draft.get('to_account'))} when the payee is {draft.get('payee')}"
            " (or an alias)"
        )
    from purser.core import forecasting as core_forecasting

    cadence = core_forecasting.cadence_label(str(draft.get("rrule", "")))
    amount = draft.get("amount")
    if not amount:
        how_much = "amount from history"
    elif draft.get("amount_type") == "estimated":
        how_much = estimate_text(Decimal(str(amount)))
    else:
        how_much = str(Decimal(str(amount)).quantize(Decimal("0.01")))
    counterparty = draft.get("counterparty_account")
    with_whom = names(counterparty) if counterparty else draft.get("payee") or draft.get("name")
    return (
        f"{draft.get('name')}: {cadence} {how_much} on {names(draft.get('account'))}"
        f" with {with_whom}"
    )


def _range(low: object, high: object) -> dict[str, str] | None:
    """A schedule card's ``{low, high}`` to the cent, or None without one."""
    if low is None or high is None:
        return None
    cents = Decimal("0.01")
    return {
        "low": str(Decimal(str(low)).quantize(cents)),
        "high": str(Decimal(str(high)).quantize(cents)),
    }


def serialize(
    session: Session,
    row: Suggestion,
    *,
    with_evidence: bool = False,
    names: AccountNames | None = None,
) -> dict[str, Any]:
    """The compact shape shared by REST and MCP (guardrail 6: evidence is
    summarized unless asked for). Every kind keeps its evidence as
    ``occurrences`` — detected rows for a schedule, confirmed pairs for a
    transfer link, the bank row for a match, the candidate pair for a
    transfer pair — so the summary reads the same way for each. A page of
    rows shares one ``names`` (one account query for the page)."""
    draft = row.draft
    if row.kind == KIND_SCHEDULE_UPDATE:
        draft = {key: value for key, value in draft.items() if not key.startswith("_")}
        if row.subject_schedule is not None:
            draft["currency"] = row.subject_schedule.currency
    evidence = row.evidence or {}
    if row.kind == KIND_MATCH and row.status == STATUS_OPEN:
        match = _live_proposal_for(session, row)
        loaded = _match_rows(session, match) if match is not None else None
        parts = _match_card(session, match, *loaded) if match is not None and loaded else None
        if parts is not None:
            draft = parts[0].stored()
            evidence = parts[1]
    occurrences = evidence.get("occurrences") or []
    amounts = [Decimal(str(o["amount"])) for o in occurrences if o.get("amount") is not None]
    summary: dict[str, Any] = {
        "count": len(occurrences),
        "first": occurrences[0]["date"] if occurrences else None,
        "last": occurrences[-1]["date"] if occurrences else None,
        "amount_range": (
            {
                "low": str(min(amounts).quantize(Decimal("0.01"))),
                "high": str(max(amounts).quantize(Decimal("0.01"))),
            }
            if amounts
            else None
        ),
        "cadence": evidence.get("cadence"),
    }
    if row.kind == KIND_SCHEDULE and "count" in evidence:
        # A schedule card's figures are the detector's per-day series,
        # uncapped (#1189): the listed occurrences are only its latest rows.
        # Evidence written before that has no figures and keeps its summary.
        figures = evidence.get("amount") or {}
        summary["count"] = int(evidence.get("count") or 0)
        summary["first"] = evidence.get("first")
        summary["last"] = evidence.get("last")
        summary["amount_range"] = _range(figures.get("low"), figures.get("high"))
        summary["earlier_amount_range"] = _range(
            figures.get("earlier_low"), figures.get("earlier_high")
        )
    if "amount" in evidence:
        summary["latest_amount"] = evidence["amount"].get("latest")
        summary["price_changed"] = evidence["amount"].get("price_changed", False)
    if evidence.get("warning"):
        summary["warning"] = evidence["warning"]
    if evidence.get("note"):
        # An agent's proposal note (#250), kept encrypted with the evidence.
        summary["note"] = evidence["note"]
    for key in ("projected_links", "projected_matches"):
        # A rule card's count as of its last confirm or mark (decision 234).
        if key in evidence:
            summary[key] = evidence[key]
    out: dict[str, Any] = {
        "id": str(row.id),
        "kind": row.kind,
        "status": row.status,
        "source": row.source,
        "confidence": str(row.confidence) if row.confidence is not None else None,
        "headline": headline(row, names or AccountNames(session), draft=draft),
        "draft": draft,
        "evidence_summary": summary,
        "snooze_until": row.snooze_until.isoformat() if row.snooze_until else None,
        "seen_count": row.seen_count,
        "created_at": row.created_at.isoformat(),
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "reject_scope": row.reject_scope,
        "result_entity_type": row.result_entity_type,
        "result_entity_id": str(row.result_entity_id) if row.result_entity_id else None,
    }
    if with_evidence:
        out["evidence"] = evidence
    return out


def payee_for(session: Session, payee_id: uuid.UUID | None) -> Payee | None:
    return session.get(Payee, payee_id) if payee_id else None
