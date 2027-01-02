"""Transactions API — flat outside, double-entry inside (DESIGN §3.3)."""

import base64
import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from datetime import date as date_type
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import MISSING, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import (
    audit,
    balances,
    clock,
    ledger,
    lineage,
    memos,
    splits,
    tags,
    transaction_identity,
    transfer_clearing,
)
from purser import history as history_service
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.api.posting_accounts import PostingAccountsQuery
from purser.api.tags import TAG_REFS_HELP, TagBrief
from purser.clearing import ClearingMark, ClearingStatus
from purser.core import ledger as core
from purser.db import DbSession, consistent_read, id_in
from purser.decimals import PlainDecimal
from purser.ledger import SortDirection, SortKey
from purser.ledger import register as register_read
from purser.live.topics import CLOCK, FINANCE, LEDGER, SCHEDULES, live
from purser.logging import get_logger
from purser.models import Account, Posting, Transaction
from purser.tags import PageTags
from purser.transfer_clearing import TransferClearing

# Why a row needs review (decision 141); review.REASONS.
ReviewReason = Literal["uncategorized", "reconciliation_adjustment"]

log = get_logger(__name__)
# Pydantic skips an absent opt-in field while keeping explicit nulls.
_ABSENT: Any = MISSING

router = APIRouter(prefix="/transactions", tags=["transactions"])


class PostingOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    account_path: str | None = None
    amount: PlainDecimal
    currency: str
    memo: str | None

    @classmethod
    def from_model(cls, p: Posting, *, with_path: bool = False) -> "PostingOut":
        return cls(
            id=p.id,
            account_id=p.account_id,
            account_path=p.account.path if with_path and p.account is not None else None,
            amount=p.amount,
            currency=p.currency.strip(),
            memo=p.memo,
        )


class VoidOut(BaseModel):
    """A live void (decision 174): set on the zero row a posted void left
    (the register's VOID row) and on the row it took out of the books."""

    void_id: uuid.UUID
    original_id: uuid.UUID | None = Field(
        description="the row the void took out of the books (its amount still stands there, "
        "netted to zero by the reversal); null only after a purge"
    )
    note: str | None = None
    amount: PlainDecimal | None = Field(
        default=None, description="what the void took out: the original row's amount"
    )
    prior_status: Literal["pending", "posted"]
    at: datetime
    by: uuid.UUID | None = Field(description="the token that voided it; null for a replay")

    @classmethod
    def from_info(cls, info: Any) -> "VoidOut":
        return cls(
            void_id=info.void_id,
            original_id=info.original_id,
            note=info.note,
            amount=info.amount,
            prior_status=info.prior_status,
            at=info.at,
            by=info.by,
        )


class MergeCoverOut(BaseModel):
    """One split entry a matched bank transaction covers (#1042)."""

    transaction_id: uuid.UUID | None = Field(description="the split, as it stands now")
    date: date_type | None
    payee: str | None = None
    line: int
    amount: PlainDecimal = Field(description="the leg the line books on the record's account")
    memo: str | None = None


class MergeRecordOut(BaseModel):
    """Set on a bank transaction matched to split entries (#1042, decision
    185): the split entries it covers, which the account's register no
    longer lists. `DELETE /merges/{merge_id}` undoes it."""

    merge_id: uuid.UUID
    automatic: bool = Field(description="matched at import as a certain one-to-one match")
    covers: list[MergeCoverOut]


class ScheduleBrief(BaseModel):
    """The schedule a register row belongs to (#1485): the occurrence's own
    schedule, or the one whose occurrence the bank transaction matched."""

    id: uuid.UUID
    name: str
    cadence: str = Field(description="how often it repeats, in words: 'monthly', 'every 2 weeks'")


class SplitCardLineOut(BaseModel):
    target: str = Field(description="category path, or [account path] for an account line")
    amount: PlainDecimal = Field(description="the line's share of the row's amount, in its sign")


class SplitCardOut(BaseModel):
    """What an open split card for the row would do (#1486): its lines,
    which add up to the row's amount, and where they were copied from."""

    id: uuid.UUID = Field(description="the card (GET /suggestions/{id}, POST .../decide)")
    lines: list[SplitCardLineOut]
    copied_from_date: date_type | None = Field(
        description="the date of the split the lines were copied from; null for a schedule's card"
    )
    copied_from_amount: PlainDecimal | None = Field(
        description="that split's amount on this account; null for a schedule's card"
    )
    payee: str | None = Field(description="the payee whose split was copied")
    schedule: str | None = Field(
        description="the schedule whose lines the card applies (decision 189); null otherwise"
    )


class SplitBriefLine(BaseModel):
    """One line of a split as a list row carries it (#1080): enough to name
    the row by its main line and list the others on hover."""

    target: str = Field(description="category path, or [account path] for an account line")
    amount: PlainDecimal = Field(
        description="the line's share of the row's amount, in the row's own sign: a line "
        "running the row's way (a paycheck's gross pay) has the bank amount's sign"
    )
    unbacked: bool = Field(
        default=False,
        description="an account line no bank transaction matches yet: a split entry, counted "
        "on its "
        "account until that account's own bank transaction matches it (#1042), as the detail's "
        "split line says (#1114); false on a category line",
    )
    tags: list[TagBrief] = Field(default_factory=list, description="the line's own tags, by name")


class RowTransferCard(BaseModel):
    """A row's open transfer_pair card (#1491, decision 417), in the shape
    GET /matching/transfer-candidates gives its pair: the row is one side,
    the other side is the row its bank line is on now."""

    outgoing_id: uuid.UUID = Field(description="the row the money left")
    incoming_id: uuid.UUID = Field(description="the row the money arrived on")
    amount: PlainDecimal = Field(description="the amount moved (positive)")
    date_gap_days: int
    outgoing_description: str | None = Field(description="the outgoing row's bank text")
    incoming_description: str | None = Field(description="the incoming row's bank text")
    outgoing_account_name: str | None = Field(
        default=None,
        description="the account the outgoing side stands for (a transfer waiting for a row: "
        "its account other than the row's)",
    )
    incoming_account_name: str | None = None
    outgoing_date: date_type
    incoming_date: date_type
    suggestion_id: uuid.UUID = Field(
        description="the card: POST /suggestions/{suggestion_id}/decide accepts (links the "
        "pair) or rejects it ('not a transfer')"
    )


class TransactionOut(BaseModel):
    """Flat view: the real-account delta plus category path.

    With a perspective account (the register view: `GET /transactions?account=X`)
    the amount is that account's signed net movement; without one, transfers present
    their outgoing side with a positive amount (the historical shape).

    A row is a transfer only when its postings are a shape Purser creates
    (DESIGN §3.3): a plain transfer, or a split loan payment — whose
    `category_path` is the interest/fee category and `remainder_amount` that
    posting's amount. Any other multi-posting row is not a transfer.

    A split transaction (decisions 87 and 118) has `category_path` null,
    `split_lines` set to its line count (category and `[Account]` lines) and
    `split_account_path` set to the account it splits — the real leg that
    keeps the bank's amount. It is never a transfer. Seen from another
    account its lines book to, the row shows their signed net movement. The
    detail's `split` lists the lines; `PUT /transactions/{id}/split` edits
    them and `DELETE /transactions/{id}/split` removes the split.
    """

    id: uuid.UUID
    date: date_type
    payee: str | None
    description: str | None = Field(
        description="Bank text: the text the bank or the import gave the row (decision 413); "
        "the register shows it in the row's History, not on the row."
    )
    memo: str | None = Field(
        default=None,
        description="The person's or the agent's own note on the row (decision 413): the "
        "register's second line. `PUT /transactions/{id}/memo` sets it.",
    )
    tags: list[TagBrief] = Field(
        default_factory=list,
        description="The tags on the transaction itself, by name; on a split they cover every "
        "line. `PUT /transactions/{id}/tags` sets them.",
    )
    line_tags: list[TagBrief] = Field(
        default_factory=list,
        description="The tags on a split's lines that the transaction itself does not have, "
        "once each, by name: a row lists `tags`, then these.",
    )
    status: str
    origin: str
    amount: PlainDecimal | None = Field(
        description="With an explicit real account, the signed sum of the row's postings "
        "to that account. Zero means the postings net to zero. Null means no flat amount "
        "is available."
    )
    amount_estimated: bool | None = Field(
        default=None,
        description="Whether the amount is an estimate, shown with an approximately-equal sign "
        "(decision 504): true or false on a payment a schedule still waits for (planned, or "
        "entered and waiting for the bank); null on every other row.",
    )
    amount_source: str | None = Field(
        default=None,
        description="Where that payment's amount comes from, in words to show as they are; "
        "null on every other row.",
    )
    # Stored running balance AFTER this row from the perspective account's
    # register (decision 37); filled only for perspective queries, and only
    # for chain-head pending|posted rows — None otherwise.
    balance: PlainDecimal | None = None
    register_state: register_read.RegisterState = Field(default=_ABSENT)
    projected_balance: PlainDecimal | None = Field(default=_ABSENT)
    projected_balance_date: date_type | None = Field(default=_ABSENT)
    account_path: str | None
    category_path: str | None
    transfer_account_path: str | None  # transfers: the other real leg
    is_transfer: bool
    # Split loan payment (decision 62): the interest/fee posting booked to
    # category_path (positive = expense). None on every other row.
    remainder_amount: PlainDecimal | None = None
    split_lines: int = Field(
        default=0,
        description="Lines of a split transaction (category and [Account] lines, decisions "
        "87 and 118); 0 for every other row.",
    )
    split_account_path: str | None = Field(
        default=None,
        description="The account a split transaction splits (its real leg keeps the bank's "
        "amount); null for every other row.",
    )
    transfer_clearing: TransferClearing | None = Field(
        default=None,
        description="Confirmation on each account side, the server's overdue transfer count "
        "and label, and its summary. Null for a row with no recorded transfer.",
    )
    split_unbacked: bool = Field(
        default=False,
        description="A split a person or an agent made has an [Account] line on a "
        "bank-connected account that no bank transaction backs, more than 7 days after its date "
        "(decision 180): the register's 'no matching row yet' badge. Filled by the register "
        "list; false elsewhere and on every other row.",
    )
    split_brief: list[SplitBriefLine] = Field(
        default_factory=list,
        description="A split's lines, largest first (#1080): the register names the row by "
        "its largest line in the row's direction and lists the rest on hover. Filled by the "
        "list (GET /transactions; the detail's split has the full lines); empty elsewhere and "
        "on every other row.",
    )
    split_card_id: uuid.UUID | None = Field(
        default=None,
        description="An open split card for this bank transaction (a split suggestion, not "
        "snoozed, "
        "the register's Recommended split; #1080): GET /suggestions/{id} reads it and "
        "POST /suggestions/{id}/decide decides it. Not offered while a match is proposed for "
        "the row (#1486). Filled by the list; null elsewhere.",
    )
    split_card: SplitCardOut | None = Field(
        default=None,
        description="That card's lines and where they were copied from (#1486), for the "
        "register's preview. Filled by the list; null elsewhere.",
    )
    transfer_card: RowTransferCard | None = Field(
        default=None,
        description="The row's transfer recommendation (decision 417): its open, unsnoozed "
        "kind=transfer_pair card, the pair it names (this row and the other side's row now), "
        "in GET /matching/transfer-candidates' shape. POST /suggestions/{suggestion_id}/decide "
        "decides it; POST /matching/confirm-transfer links the two ids. Only stored cards are "
        "read: pairs whose newer row is within the card window (60 days, decision 102) that a "
        "matching pass has seen; GET /matching/transfer-candidates still lists every pair. "
        "Filled by the list (GET /transactions); null elsewhere.",
    )
    merge: MergeRecordOut | None = Field(
        default=None,
        description="Set on a bank transaction that matches split entries (#1042): "
        "what it covers. Its category is the match; DELETE /merges/{merge_id} undoes it.",
    )
    split_entry: str | None = Field(
        default=None,
        description="Seen from an account a split's [Account] line books to (#1042): waiting "
        "(for that account's own bank transaction), kept (the feed will not send it), "
        "covered_by_starting_balance (dated before the account's starting balance, which "
        "counts it), before_feed, no_feed, follows_balance (a loan or property whose feed "
        "reports its balance: nothing there waits for a bank transaction) or imported. Filled by "
        "the register list; null elsewhere.",
    )
    waiting_for_bank: bool | None = Field(
        default=None,
        description="This pending entry uses expected-entry actions until its bank "
        "transaction matches.",
    )
    clearing_status: ClearingStatus | None = Field(
        default=None,
        description="Whether this account's side is in the bank's balance, or null when no mark "
        "applies. On an account no bank feeds (checking, savings, cash, credit card) a side is "
        "not_cleared until a person marks it, and what a file posted has no mark (decision 461).",
    )
    clearing_date: date_type | None = Field(
        default=None, description="The date explained by the clearing mark."
    )
    clearing_marked: bool = Field(
        default=False,
        description="The cleared mark is a person's, an agent's or a reconcile's, not the "
        "bank's: PUT /transactions/{tx_id}/cleared with cleared=false takes it away.",
    )
    unmatched: Literal["hand_entry", "transfer_side", "split_entry"] | None = Field(
        default=None,
        description="Why the row is still waiting for the bank's transaction (decision 225), "
        "marked "
        "cleared by a person or not: hand_entry, an entry a person or an agent made, dated on "
        "or before today, that the bank's transaction has not matched; transfer_side, a pending "
        "transfer a person or an agent made whose side on a bank-fed account no bank transaction "
        "backs yet; split_entry, a split whose [Account] line on a bank-fed account waits for "
        "that account's own bank transaction. With `account` naming a real account, the waiting "
        "side or line is on that account. Filled by the list (GET /transactions); null elsewhere "
        "and on every other row.",
    )
    has_linked_originals: bool = False  # voided bank rows hang off this row (unlink-able)
    transfer_editable: bool = Field(
        default=False,
        description="A transfer a person or an agent made by hand that no bank transaction "
        "backs on "
        "either side (decision 230): expected, pending or posted, two real legs, no linked "
        "bank transactions and not a bank transaction converted to a transfer. Its amount, date, "
        "payee and description are edited from either account and both legs move together: PATCH "
        "/transactions/{id} while it is expected or pending (`account` names the side an "
        "amount is for), POST /transactions/{id}/edit-preview then /edit-apply once it is "
        "posted. false on every other row. Filled by the list and the detail.",
    )
    # 'rule' | 'deterministic' | 'ai' | 'hand_entry' (a settled manual transaction gave it,
    # decision 177) | 'person' (a person's choice on the pending row it posted
    # from, #824 round 3) | 'schedule' (a settled schedule occurrence gave it,
    # decision 189) | 'match_undone' (an undone match gave back a category no
    # writer recorded a source for) — filled on a pending bank row, and on
    # every row with ?with_category_provenance=true (#1484)
    category_source: str | None = None
    # Computed by review.py's one predicate (#248, decision 141): clients
    # render these, never re-derive them from origin or category.
    needs_review: bool = Field(
        description=(
            "true when the row needs review (decision 141): the same test as "
            "GET /transactions?needs_review=true and the review counts"
        )
    )
    review_reason: ReviewReason | None = Field(
        default=None,
        description=(
            "why the row needs review, null when it does not: uncategorized (a bank "
            "transaction with no category, or a split line with none; clears when it is "
            "categorized) or reconciliation_adjustment (the difference a reconcile "
            "posted; clears when it is recategorized or split away from "
            "expenses.reconciliation_adjustments, or accepted with "
            "POST /transactions/{id}/accept-adjustment)"
        ),
    )
    # Schedule instances (#231): the rule this row fills a slot of, and
    # whether a human/agent edit pinned it (exempt from rule refresh).
    schedule_id: uuid.UUID | None = None
    schedule_pinned: bool = False
    schedule: ScheduleBrief | None = Field(
        default=None,
        description="The schedule this row belongs to (#1485): an occurrence's own "
        "(schedule_id), or, on a bank transaction, the schedule whose occurrence the row "
        "has a confirmed match with. Filled by the list (GET /transactions); null elsewhere and on "
        "every other row.",
    )
    # Booked as a securities trade (#390, decision 103; #591, decision 119):
    # its category leg is the system account equity.securities.
    securities_trade: bool = Field(
        default=False,
        description="The row is a securities trade (a buy or sell: its other leg is the system "
        "account equity.securities, never spending or income). See securities_trade_locked.",
    )
    securities_trade_locked: bool = Field(
        default=False,
        description="A securities trade whose cash a recorded trade holds (a position event, "
        "decision 103): it moves only with that trade — reverse the trade to correct it. false "
        "on a row a person, an agent or a rule marked (PATCH it with a category to change it "
        "back) and on a balance adjustment.",
    )
    balance_adjustment: bool = Field(
        default=False,
        description="Purser's post-sync balance true-up of a brokerage account (decision 119): "
        "cash put in step with the broker's balance less its holdings, against "
        "equity.securities. The register labels it 'Balance adjustment (invested cash)'.",
    )
    # A change in a hand-valued asset's value (#566, decision 113): its other
    # leg is the system account equity.revaluation. Corrected by reversing it
    # (POST /value-changes/{id}/reverse), never edited.
    value_change: bool = False
    # Of those, money put into the asset (its other leg equity.capital, #567)
    # rather than a change in market value.
    money_put_in: bool = False
    # The account's starting balance from the bank (#585, decision 123): its
    # other leg is the system account equity.opening_balances. Purser derives
    # it and keeps it in step, so it is never edited; DELETE
    # /accounts/{id}/starting-balance takes it out. Also true for an opening
    # balance a file import recorded there (#860), which then has
    # `opening_balance` true too: the file's figure, never edited.
    starting_balance: bool = False
    opening_balance: bool = False
    void: VoidOut | None = Field(
        default=None,
        description="Set on a voided row (decision 174): the zero row a posted void left (the "
        "register's VOID row, hidden unless include_voided=true) and the row the void took "
        "out of the books. Restore with POST /transactions/{id}/restore.",
    )
    created_at: datetime

    @classmethod
    def from_model(
        cls,
        t: Transaction,
        *,
        perspective_account_id: uuid.UUID | None = None,
        has_linked_originals: bool = False,
        category_source: str | None = None,
        review_reason: str | None = None,
        balance: Decimal | None = None,
        securities_trade_locked: bool | None = None,
        balance_adjustment: bool = False,
        void: Any = None,
        split_unbacked: bool = False,
        split_brief: list[dict[str, Any]] | None = None,
        split_card: dict[str, Any] | None = None,
        transfer_card: dict[str, Any] | None = None,
        merge: dict[str, Any] | None = None,
        split_entry: str | None = None,
        unmatched: str | None = None,
        transfer_editable: bool = False,
        clearing_mark: ClearingMark | None = None,
        waiting_for_bank: bool = False,
        memo: str | None = None,
        tagged: PageTags | None = None,
        schedule: dict[str, Any] | None = None,
    ) -> "TransactionOut":
        """``securities_trade_locked`` None (a caller that did not look):
        a securities trade reads as locked, the safe answer."""
        from purser import transfers

        real = [p for p in t.postings if p.account is not None and not p.account.is_virtual]
        virtual = [p for p in t.postings if p.account is not None and p.account.is_virtual]
        # Shape, not leg count: a multi-posting row that merely touches two
        # real accounts (#245) is not a transfer (decision 62).
        shape = transfers.transfer_shape(t)
        is_transfer = shape is not None
        amount: Decimal | None = None
        account_path: str | None = None
        category_path: str | None = None
        transfer_account_path: str | None = None
        mine = [p for p in real if p.account_id == perspective_account_id]
        own = next((p for p in real if p.account_id == t.split_account_id), None)
        if t.split_account_id is not None and not mine and own is not None:
            # A split is seen through its own leg unless the perspective is
            # one of its [Account] lines (decision 118).
            mine = [own]
        if mine:
            amount = sum((p.amount for p in mine), Decimal(0))
            account_path = mine[0].account.path
            if is_transfer:
                other = next(p for p in real if p is not mine[0])
                transfer_account_path = other.account.path
        elif len(real) == 1:
            amount = real[0].amount
            account_path = real[0].account.path
        elif is_transfer:
            outgoing = transfers.outgoing_leg(t)
            amount = abs(outgoing.amount)
            account_path = outgoing.account.path
            incoming = next(p for p in real if p is not outgoing)
            transfer_account_path = incoming.account.path
        if len(virtual) == 1 and t.split_account_id is None:
            category_path = virtual[0].account.path
        remainder_amount = virtual[0].amount if shape is core.TransferShape.SPLIT else None
        return cls(
            id=transaction_identity.outward_id(t),
            date=t.date,
            payee=t.payee.label if t.payee else None,
            description=t.description,
            memo=memo,
            tags=TagBrief.many(tagged.of(t)) if tagged is not None else [],
            line_tags=TagBrief.many(tagged.of_lines(t)) if tagged is not None else [],
            status=t.status,
            origin=t.origin,
            amount=amount,
            balance=balance,
            account_path=account_path,
            category_path=category_path,
            transfer_account_path=transfer_account_path,
            is_transfer=is_transfer,
            remainder_amount=remainder_amount,
            split_lines=transfers.split_lines(t),
            split_account_path=own.account.path if own is not None else None,
            split_unbacked=split_unbacked,
            split_brief=[SplitBriefLine(**line) for line in split_brief or []],
            split_card_id=split_card["id"] if split_card is not None else None,
            split_card=SplitCardOut(**split_card) if split_card is not None else None,
            transfer_card=RowTransferCard(**transfer_card) if transfer_card is not None else None,
            merge=MergeRecordOut(**merge) if merge is not None else None,
            split_entry=split_entry,
            unmatched=unmatched,
            waiting_for_bank=waiting_for_bank,
            clearing_status=clearing_mark.status if clearing_mark is not None else None,
            clearing_date=clearing_mark.date if clearing_mark is not None else None,
            clearing_marked=clearing_mark is not None and clearing_mark.marked,
            # Unlink undoes a transfer; a split's backing rows come back
            # through removing the split.
            has_linked_originals=has_linked_originals and is_transfer,
            transfer_editable=transfer_editable,
            category_source=category_source,
            needs_review=review_reason is not None,
            review_reason=review_reason,
            schedule_id=t.schedule_id,
            schedule_pinned=t.schedule_pinned_at is not None,
            schedule=ScheduleBrief(**schedule) if schedule is not None else None,
            securities_trade=(trade := ledger.is_securities_trade(t.postings)),
            securities_trade_locked=trade
            and (securities_trade_locked if securities_trade_locked is not None else True),
            balance_adjustment=balance_adjustment,
            value_change=ledger.is_value_change(t.postings),
            money_put_in=ledger.is_capital(t.postings),
            starting_balance=(starting := ledger.is_starting_balance(t.postings)),
            opening_balance=starting and t.origin == "import",
            void=VoidOut.from_info(void) if void is not None else None,
            created_at=t.created_at,
        )


class SplitLineOut(BaseModel):
    """One line of a split (decision 118): a category, or an `[Account]`
    line booking a leg on another account, which `backing_ids` — that
    account's bank transactions matched to the line — may back."""

    target: str = Field(description="category path, or [account path] for an account line")
    kind: Literal["category", "account"]
    takes_difference: bool = False
    amount: PlainDecimal = Field(
        description="the line's share of the row's amount (flat-form sign)"
    )
    memo: str | None = None
    tags: list[TagBrief] = Field(default_factory=list, description="the line's own tags, by name")
    backing_ids: list[uuid.UUID] = Field(
        default_factory=list, description="bank transactions backing an account line's leg"
    )
    unbacked: bool = Field(
        default=False,
        description="an account line no bank transaction matches yet: a split entry, counted "
        "on its "
        "account until that account's own bank transaction matches it (#1042)",
    )
    merge_id: uuid.UUID | None = Field(
        default=None,
        description="the match that covers (or keeps) this account line (#1042); "
        "DELETE /merges/{merge_id} undoes it",
    )
    merge_kind: Literal["feed_rows", "kept"] | None = None
    backed_automatically: "BackedAutomaticallyOut | None" = Field(
        default=None,
        description="set when the bank transactions matched to this line were attached "
        "automatically at "
        "import (an exact, unique match): when, and the suggestion whose Undo "
        "(POST /suggestions/{id}/undo) detaches them",
    )
    suggestion_id: uuid.UUID | None = Field(
        default=None,
        description="an open split_backing suggestion waiting for this line: a bank "
        "transaction that may "
        "be its other side",
    )


class BackedAutomaticallyOut(BaseModel):
    at: datetime
    suggestion_id: uuid.UUID


SplitLineOut.model_rebuild()


class SplitOut(BaseModel):
    account_path: str
    lines: list[SplitLineOut]


class TransactionDetail(TransactionOut):
    """Full detail: postings and provenance links; `split` lists a split's
    lines with their backing rows."""

    split: SplitOut | None = None
    change_note: str | None = None
    postings: list[PostingOut]
    content_hash: str | None
    source_fetch_id: uuid.UUID | None
    created_by: uuid.UUID | None
    suggestion_id: uuid.UUID | None = Field(
        default=None,
        description="PATCH with securities_trade=true: the trade_rule suggestion the mark "
        "proposed (or refreshed) in the inbox — a rule that marks rows like this one. Null "
        "when it proposed none (no payee or description, or a rule or rejection covers it).",
    )

    @classmethod
    def from_model_detail(
        cls,
        t: Transaction,
        *,
        has_linked_originals: bool = False,
        perspective_account_id: uuid.UUID | None = None,
        balance: Decimal | None = None,
        review_reason: str | None = None,
        split_lines: list[dict[str, Any]] | None = None,
        securities_trade_locked: bool | None = None,
        balance_adjustment: bool = False,
        void: Any = None,
        merge: dict[str, Any] | None = None,
        transfer_editable: bool = False,
        clearing_mark: ClearingMark | None = None,
        waiting_for_bank: bool = False,
        memo: str | None = None,
        tagged: PageTags | None = None,
        unmatched: str | None = None,
    ) -> "TransactionDetail":
        base = TransactionOut.from_model(
            t,
            memo=memo,
            tagged=tagged,
            perspective_account_id=perspective_account_id,
            balance=balance,
            has_linked_originals=has_linked_originals,
            transfer_editable=transfer_editable,
            clearing_mark=clearing_mark,
            waiting_for_bank=waiting_for_bank,
            review_reason=review_reason,
            securities_trade_locked=securities_trade_locked,
            balance_adjustment=balance_adjustment,
            void=void,
            merge=merge,
            unmatched=unmatched,
        )
        split = None
        if split_lines is not None and base.split_account_path is not None:
            split = SplitOut(
                account_path=base.split_account_path,
                lines=[SplitLineOut(**line) for line in split_lines],
            )
        return cls(
            **base.model_dump(),
            split=split,
            change_note=t.change_note,
            postings=[PostingOut.from_model(p, with_path=True) for p in t.postings],
            content_hash=t.content_hash,
            source_fetch_id=t.source_fetch_id,
            created_by=t.created_by,
        )


class SavedTransferCandidateOut(BaseModel):
    """A row the saved row may be the other side of a transfer with
    (decision 242): POST /matching/confirm-transfer with `outgoing_id` and
    `incoming_id` links the two."""

    outgoing_id: uuid.UUID
    incoming_id: uuid.UUID
    transaction_id: uuid.UUID = Field(
        description="the other row (for a transfer still waiting for this side: the transfer)"
    )
    account_path: str = Field(description="the other row's account")
    account_name: str
    date: date_type = Field(description="the other row's date")
    days_apart: int


class SavedTransactionDetail(TransactionDetail):
    """A create's or an edit's answer: the row, and its transfer candidates."""

    transfer_candidates: list[SavedTransferCandidateOut] = Field(
        default_factory=list,
        description="rows this one may be the other side of a transfer with, nearest first, "
        "at most 3 (decision 242): the same pairs GET /matching/transfer-candidates lists for "
        "it. Empty for a transfer, a split, a schedule's occurrence and a row with none",
    )


def _saved(
    session: Session, tx_id: uuid.UUID, *, include_transfer_clearing: bool = True
) -> SavedTransactionDetail:
    """``_detail`` plus the row's transfer candidates (decision 242)."""
    from purser import transfers

    detail = _detail(session, tx_id, include_transfer_clearing=include_transfer_clearing)
    try:
        found = transfers.save_candidates(session, ledger.get_transaction(session, tx_id))
    except Exception:
        # The save is committed: a failure reading its hint must not answer
        # 500 for a row that exists. Logged, and answered without candidates.
        log.exception("transfer candidates for a saved row failed", transaction_id=str(tx_id))
        session.rollback()
        found = []
    return SavedTransactionDetail(
        **detail.model_dump(),
        transfer_candidates=[
            SavedTransferCandidateOut(
                outgoing_id=c.outgoing_id,
                incoming_id=c.incoming_id,
                transaction_id=c.other.id,
                account_path=c.account.path,
                account_name=c.account.name,
                date=c.other.date,
                days_apart=c.days_apart,
            )
            for c in found
        ],
    )


class TransactionCreate(BaseModel):
    """The flat form agents and humans submit (DESIGN §3.3)."""

    # Unknown fields are refused: `description` (bank text) is the bank's, no
    # longer written by hand (decision 413), and a client sending it learns so.
    model_config = ConfigDict(extra="forbid")

    account: str = Field(description="account id or ltree path")
    category: str = Field(description="category id or ltree path, e.g. expenses.dining")
    amount: PlainDecimal = Field(decimal_places=4, max_digits=20)
    date: date_type
    payee: str | None = None
    memo: str | None = Field(
        default=None,
        max_length=500,
        description="The person's own note on the row (Memo, decision 413): at most 500 "
        "characters; empty clears it. An annotation: setting it on a posted row writes no "
        "correction.",
    )
    tags: list[str] = Field(default_factory=list, description=f"its tags. {TAG_REFS_HELP}")
    status: Literal["expected", "pending", "posted"] = Field(
        default="pending",
        description=(
            "A manual transaction is pending through today and expected if dated ahead. "
            "On a loan or property with a bank feed, posted is recorded as pending, "
            "or expected if dated ahead."
        ),
    )


class TransferCreate(BaseModel):
    # Unknown fields are refused: `description` (bank text) is the bank's, no
    # longer written by hand (decision 413), and a client sending it learns so.
    model_config = ConfigDict(extra="forbid")

    from_account: str
    to_account: str
    amount: PlainDecimal = Field(gt=0, decimal_places=4, max_digits=20)
    date: date_type
    payee: str | None = None
    memo: str | None = Field(
        default=None,
        max_length=500,
        description="The person's own note on the row (Memo, decision 413): at most 500 "
        "characters; empty clears it. An annotation: setting it on a posted row writes no "
        "correction.",
    )
    tags: list[str] = Field(default_factory=list, description=f"its tags. {TAG_REFS_HELP}")
    status: Literal["expected", "pending", "posted"] = Field(
        default="pending",
        description=(
            "expected: a transfer entered ahead of the bank, outside the balances until the "
            "matching engine matches it to the bank's transaction (§5)"
        ),
    )


class TransactionUpdate(BaseModel):
    note: str | None = Field(
        default=None,
        max_length=200,
        description="reason for a planned payment, with or without an edit",
    )
    # Unknown fields are refused: `description` (bank text) is the bank's, no
    # longer written by hand (decision 413), and a client sending it learns so.
    model_config = ConfigDict(extra="forbid")

    date: date_type | None = None
    amount: PlainDecimal | None = Field(default=None, decimal_places=4, max_digits=20)
    category: str | None = Field(
        default=None,
        description=(
            "category id or ltree path; '[account]' converts the row to a "
            "transfer to that account (DESIGN §3.3)"
        ),
    )
    payee: str | None = Field(
        default=None,
        description="who was paid or paid you; null or empty takes the payee off, absent leaves it",
    )
    memo: str | None = Field(
        default=None,
        max_length=500,
        description="The person's own note on the row (decision 413); null or empty clears it, "
        "absent leaves it. A memo alone is an annotation: it writes no correction on a posted "
        "row, whatever the row's status.",
    )
    tags: list[str] | None = Field(
        default=None,
        description="the tags the transaction itself has from now on; an empty list removes "
        "them, absent or null leaves them. As the memo, tags alone write no correction. "
        f"{TAG_REFS_HELP}",
    )
    account: str | None = Field(
        default=None,
        description=(
            "perspective account (id or path) of a transfer: when recategorizing "
            "it back to a category, the side that keeps the row; with an amount "
            "on an expected/pending transfer, the side whose leg the amount is "
            "(a schedule instance defaults to its schedule's account)"
        ),
    )
    securities_trade: bool | None = Field(
        default=None,
        description=(
            "true marks a row on a brokerage account whose holdings come from the feed as a "
            "securities trade (a buy or sell: booked to the system account equity.securities, "
            "never spending or income), in place of `category`; the response's suggestion_id "
            "names the rule it proposes in the inbox. To change a marked row back, send the "
            "category it should have (false needs that category). Refused (422) on any other "
            "account, a transfer, a split, an expected row and a recorded trade's cash."
        ),
    )


class RegisterOut(BaseModel):
    today: date_type
    forecast_days: int
    forecast_state: register_read.ForecastState | None
    today_balance: PlainDecimal | None
    forecast_only_count: int | None
    today_index: int | None = Field(
        description="on an unsectioned date page, insert Today before this item; "
        "the item count places it after the last row; null when the seam is elsewhere"
    )


class SearchPage(BaseModel):
    items: list[TransactionOut]
    total: int | None = Field(
        description="every row the filters select; null with include_total=false or after"
    )
    has_more: bool = Field(description="rows follow this page (offset + limit)")
    next_cursor: str | None = Field(
        description="pass as `after` to read the rows that follow this page; null when none do, "
        "and under any order but the default"
    )
    limit: int
    offset: int
    did_you_mean: str | None = Field(
        default=None,
        description=(
            "on a search of one word that matched nothing: the query with that word "
            "replaced by a word one typo away that does occur (the search itself "
            "stays exact; `word~` asks for typo tolerance)"
        ),
    )
    register_data: RegisterOut = Field(default=_ABSENT, alias="register")


def _cursor(tx: Transaction, in_history: bool | None = None) -> str:
    """``next_cursor`` for a page that ends on ``tx``: its place in the
    register's order, not its id, so it holds when the row is purged."""
    place = f"{tx.date.isoformat()} {tx.created_at.astimezone(UTC).isoformat()} {tx.id}"
    if in_history is not None:
        place += " history" if in_history else " ahead"
    return base64.urlsafe_b64encode(place.encode()).decode().rstrip("=")


def _cursor_position(cursor: str) -> balances.RegisterPosition:
    try:
        padded = cursor.encode("ascii") + b"=" * (-len(cursor) % 4)
        day, at, row_id, *sections = base64.urlsafe_b64decode(padded).decode("ascii").split(" ")
        created_at = datetime.fromisoformat(at)
        if created_at.tzinfo is None:
            raise ValueError("no time zone")
        if sections not in ([], ["history"], ["ahead"]):
            raise ValueError("unknown register section")
        return balances.RegisterPosition(
            date_type.fromisoformat(day),
            created_at,
            uuid.UUID(row_id),
            sections == ["history"] if sections else None,
        )
    except ValueError as exc:
        raise HTTPException(422, "after is not a next_cursor this list returned") from exc


def _handle(exc: ledger.LedgerError) -> HTTPException:
    from purser import due_entries

    if isinstance(exc, due_entries.MatchProposed):
        return HTTPException(422, exc.detail)
    code = status.HTTP_404_NOT_FOUND if isinstance(exc, ledger.NotFoundError) else 422
    return HTTPException(code, str(exc))


def _detail(
    session: Session,
    tx_id: uuid.UUID,
    perspective: uuid.UUID | None = None,
    *,
    today: date_type | None = None,
    annotate_register: bool = False,
    include_transfer_clearing: bool = True,
) -> TransactionDetail:
    from purser import clearing, due_entries, occurrences, transfers, voids
    from purser import review as review_service

    tx = ledger.get_transaction(session, tx_id)
    locked, adjusted = _trade_flags(session, [tx])
    day = today or clock.ledger_today()
    marks = clearing.classify(session, [tx], day)
    unmatched = (
        ledger.unmatched_kinds(session, [tx], perspective, today=day).get(tx.id)
        if annotate_register
        else None
    )
    out = TransactionDetail.from_model_detail(
        tx,
        perspective_account_id=perspective,
        balance=balances.balances_for_transactions(session, perspective, [tx.id]).get(tx.id)
        if perspective is not None
        else None,
        has_linked_originals=transfers.has_linked_originals(session, tx.id),
        review_reason=review_service.review_reasons(session, [tx.id]).get(tx.id),
        split_lines=_split_lines(session, tx) if tx.split_account_id else None,
        securities_trade_locked=tx.id in locked,
        balance_adjustment=tx.id in adjusted,
        void=voids.describe(session, [tx.id]).get(tx.id),
        merge=_merge_fields(session, [tx], None)[0].get(tx.id),
        transfer_editable=tx.id in transfers.hand_made_unbacked(session, [tx]),
        clearing_mark=clearing.from_perspective(tx, perspective, marks),
        waiting_for_bank=tx.id in due_entries.waiting_for_bank(session, [tx]),
        memo=memos.effective(session, tx),
        tagged=tags.tags_for(session, [tx]),
        unmatched=unmatched,
    )
    out.amount_estimated, out.amount_source = occurrences.amount_answers(
        session, [tx], perspective
    ).get(tx.id, (None, None))
    if include_transfer_clearing:
        out.transfer_clearing = transfer_clearing.read(session, [tx], day).get(tx.id)
    if annotate_register:
        account = session.get(Account, perspective) if perspective is not None else None
        waiting = register_read.waiting_rows(session, [tx], account, day)
        out.register_state = register_read.row_state(
            tx,
            day,
            late=tx.id in register_read.late_rows(session, [tx], day, waiting),
            voided=out.void is not None,
            waiting=tx.id in waiting,
        )
    return out


def _merge_fields(
    session: Session,
    rows: list[Transaction],
    perspective_account_id: uuid.UUID | None,
    page: Any = None,
) -> tuple[dict[uuid.UUID, dict[str, Any]], dict[uuid.UUID, str]]:
    """A page's merge records (row id -> what it covers) and, seen from
    ``perspective_account_id``, the state of each split entry still on it
    (#1042)."""
    from purser import merges

    records: dict[uuid.UUID, dict[str, Any]] = {}
    candidates = [
        t.id for t in rows if t.split_account_id is None and ledger.has_clearing_leg(t.postings)
    ]
    for row_id, record in merges.merge_of_rows(session, candidates).items():
        records[row_id] = {
            "merge_id": record.id,
            "automatic": record.automatic,
            "covers": merges.covers(session, record),
        }
    states: dict[uuid.UUID, str] = {}
    if perspective_account_id is not None:
        page = page if page is not None else merges.PageReads(session)
        page.prefetch(
            [
                t
                for t in rows
                if t.split_account_id is not None and t.split_account_id != perspective_account_id
            ]
        )
        for t in rows:
            if t.split_account_id is None or t.split_account_id == perspective_account_id:
                continue
            for entry in page.entries(t):
                if entry.account.id != perspective_account_id or entry.settled:
                    continue
                state = merges.entry_state(entry, page.coverage(entry.account))
                if state == "waiting":
                    states[t.id] = state
                    break
                states.setdefault(t.id, state)
    return records, states


def _split_briefs(
    session: Session, rows: list[Transaction], tagged: PageTags
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """A page's splits -> their lines, largest first (#1080): each leg but
    the split account's own, as a category path or ``[account path]``, in
    the row's sign. A settled line's leg sits on ``equity.split_clearing``
    and is named by the account its merge settles, as the detail names it.

    An account line is ``unbacked`` (#1114) as the detail's line is
    (``_split_lines``): no live merge holds it (settled or kept) and no bank
    transaction backs it the old way. The merges are read in one pass for the page;
    the rare split a bank transaction still backs the old way (``superseded_by``
    it) takes the detail's own lines for the flag."""
    from purser import merges, transfers

    owns = {t.id: splits.own_leg(t) for t in rows if t.split_account_id is not None}
    legs = {
        t.id: [p for p in t.postings if p is not owns[t.id]]
        for t in rows
        if owns.get(t.id) is not None
    }
    # Splits with an account line: one still on its account, or settled.
    with_accounts = [
        (t, legs[t.id])
        for t in rows
        if t.id in legs
        and (
            any(not p.account.is_virtual for p in legs[t.id]) or ledger.has_clearing_leg(legs[t.id])
        )
    ]
    held = merges.assign_postings_many(session, with_accounts)
    legacy_ids = (
        set(
            session.execute(
                select(Transaction.superseded_by)
                .where(
                    Transaction.status == core.Status.VOID.value,
                    Transaction.superseded_by.in_([t.id for t, _ in with_accounts]),
                    transfers.linked_original_clause(),
                )
                .distinct()
            ).scalars()
        )
        if with_accounts
        else set()
    )
    # (target, amount) -> unbacked flags of the detail's lines, for those splits.
    legacy: dict[uuid.UUID, list[tuple[str, PlainDecimal, bool]]] = {
        t.id: [
            (
                line["target"],
                core.quantize(line["amount"]),
                not line.get("backing_ids") and line.get("merge_kind") is None,
            )
            for line in splits.describe_lines(session, t)
            if line["kind"] == "account"
        ]
        for t, _ in with_accounts
        if t.id in legacy_ids
    }
    out: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for tx_id, postings in legs.items():
        lines: list[tuple[str, Decimal, bool, list[TagBrief]]] = []
        for p in postings:
            account = held[p.id][0] if p.id in held else p.account
            amount = -Decimal(p.amount)
            line_tags = TagBrief.many(tagged.lines.get(p.id, []))
            if account.is_virtual:
                lines.append((str(account.path), amount, False, line_tags))
                continue
            target = f"[{account.path}]"
            unbacked = p.id not in held
            described = legacy.get(tx_id)
            if described is not None:
                found = next(
                    (d for d in described if d[0] == target and d[1] == core.quantize(amount)),
                    None,
                )
                if found is not None:
                    described.remove(found)
                    unbacked = found[2]
            lines.append((target, amount, unbacked, line_tags))
        lines.sort(key=lambda line: (-abs(line[1]), line[0]))
        out[tx_id] = [
            {"target": target, "amount": amount, "unbacked": unbacked, "tags": line_tags}
            for target, amount, unbacked, line_tags in lines
        ]
    return out


def _schedule_briefs(session: Session, rows: list[Transaction]) -> dict[uuid.UUID, dict[str, Any]]:
    """A page's rows -> the schedule each belongs to (#1485): an occurrence
    names its own; a bank transaction the schedule of the occurrence a confirmed
    match of its bank line settled (a correction leaves the match on the
    row it was decided on, so the whole correction chain is read). A fixed
    number of queries per page."""
    from purser import matching
    from purser.core import forecasting
    from purser.models import Schedule

    owner: dict[uuid.UUID, uuid.UUID] = {
        t.id: t.schedule_id for t in rows if t.schedule_id is not None
    }
    bank = [t for t in rows if t.schedule_id is None and t.status == core.Status.POSTED.value]
    settled_by = {
        row_id: next((m.expected_id for m in matches if m.state == "confirmed"), None)
        for row_id, matches in matching._live_matches_on_lineage(session, bank).items()
    }
    expected_ids = {e for e in settled_by.values() if e is not None}
    if expected_ids:
        schedule_of = {
            expected_id: schedule_id
            for expected_id, schedule_id in session.execute(
                select(Transaction.id, Transaction.schedule_id).where(
                    Transaction.id.in_(expected_ids), Transaction.schedule_id.is_not(None)
                )
            ).tuples()
            if schedule_id is not None
        }
        for row_id, expected_id in settled_by.items():
            if expected_id is not None and expected_id in schedule_of:
                owner[row_id] = schedule_of[expected_id]
    if not owner:
        return {}
    schedules = {
        s.id: s
        for s in session.scalars(select(Schedule).where(Schedule.id.in_(set(owner.values()))))
    }
    return {
        row_id: {
            "id": schedule.id,
            "name": schedule.name,
            "cadence": forecasting.cadence_label(schedule.rrule),
        }
        for row_id, schedule_id in owner.items()
        if (schedule := schedules.get(schedule_id)) is not None
    }


def _open_split_cards(
    session: Session, rows: list[Transaction], roots: dict[uuid.UUID, uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """A page's bank transactions -> the open, unsnoozed split card for each
    (#1080) and what its preview needs (#1486): a fixed number of queries for
    the page. A card names its row by the first row of the row's correction
    chain (its fingerprint, ``roots``). A row a proposed match waits on has none
    (decision 412): the match decides what it becomes."""
    from sqlalchemy import or_

    from purser import clock, matching
    from purser import suggestions as suggestions_service
    from purser.models import Suggestion

    flat = [t for t in rows if t.split_account_id is None and t.status == core.Status.POSTED.value]
    if not flat:
        return {}
    by_fingerprint = {
        suggestions_service.split_fingerprint(roots.get(t.id, t.id)): t.id for t in flat
    }
    cards = list(
        session.execute(
            select(Suggestion).where(
                Suggestion.kind == suggestions_service.KIND_SPLIT,
                Suggestion.status == suggestions_service.STATUS_OPEN,
                Suggestion.fingerprint.in_(by_fingerprint),
                or_(
                    Suggestion.snooze_until.is_(None),
                    Suggestion.snooze_until <= clock.ledger_today(),
                ),
            )
        ).scalars()
    )
    if not cards:
        return {}
    carded = {by_fingerprint[card.fingerprint] for card in cards}
    held = {
        row_id
        for row_id, matches in matching._live_matches_on_lineage(
            session, [t for t in flat if t.id in carded]
        ).items()
        if any(m.state == "proposed" for m in matches)
    }
    drafts = {card.id: suggestions_service.SplitDraft.model_validate(card.draft) for card in cards}
    templates = {d.template_id for d in drafts.values() if d.template_id is not None}
    dates = (
        {
            tx_id: on
            for tx_id, on in session.execute(
                select(Transaction.id, Transaction.date).where(Transaction.id.in_(templates))
            )
        }
        if templates
        else {}
    )
    out: dict[uuid.UUID, dict[str, Any]] = {}
    for card in cards:
        row_id = by_fingerprint[card.fingerprint]
        if row_id in held:
            continue
        draft = drafts[card.id]
        out[row_id] = {
            "id": card.id,
            "lines": [{"target": line.target, "amount": line.amount} for line in draft.lines],
            "copied_from_date": dates.get(draft.template_id) if draft.template_id else None,
            "copied_from_amount": draft.template_amount,
            "payee": draft.payee,
            "schedule": draft.schedule,
        }
    return out


def _split_lines(session: Session, tx: Transaction) -> list[dict[str, Any]]:
    """The split's lines with each account line's state (decision 180):
    unbacked, attached automatically, or waited on by an open card."""
    from purser import split_backing

    states = split_backing.line_states(session, tx)
    out = []
    for line in _tagged_lines(session, splits.describe_lines(session, tx)):
        line = {k: v for k, v in line.items() if k not in ("account_id", "legacy_backing_ids")}
        if line["kind"] == "account":
            state = states.get((line["target"], line["amount"]), {})
            line = {
                **line,
                "unbacked": not line.get("backing_ids") and line.get("merge_kind") is None,
                "backed_automatically": state.get("backed_automatically")
                if line.get("backing_ids")
                else None,
                "suggestion_id": state.get("suggestion_id")
                if not line.get("backing_ids")
                else None,
            }
        out.append(line)
    return out


def _tagged_lines(session: Session, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A split's lines with their tags in place of the tags' ids."""
    found = {t.id: t for t in tags.by_ids(session, {i for x in lines for i in x["tag_ids"]})}
    return [
        {
            **{k: v for k, v in line.items() if k not in ("tag_ids", "posting_id")},
            "tags": TagBrief.many([found[i] for i in line["tag_ids"]]),
        }
        for line in lines
    ]


def _trade_flags(
    session: Session, rows: list[Transaction]
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """(rows a recorded trade holds, balance true-ups) among ``rows``' securities
    trades (decision 119). Securities rows are few, so the per-row trade walk
    runs only for them."""
    from purser.feed import trueup

    trades = [t for t in rows if ledger.is_securities_trade(t.postings)]
    if not trades:
        return set(), set()
    locked = {t.id for t in trades if ledger.held_by_trade(session, t)}
    return locked, trueup.true_up_ids(session, [t.id for t in trades])


@router.post("", status_code=status.HTTP_201_CREATED)
def create_transaction(
    body: TransactionCreate, token: WriteToken, session: DbSession
) -> SavedTransactionDetail:
    """Create from the flat form, with the requested status (#436).
    On a loan or property with a bank feed, posted is recorded as pending,
    or expected if dated ahead. The response lists transfer candidates (`transfer_candidates`,
    decision 242)."""
    try:
        chosen = tags.resolve(session, body.tags)
        tx = ledger.create_flat_transaction(
            session,
            account_ref=body.account,
            category_ref=body.category,
            amount=body.amount,
            date=body.date,
            payee_name=body.payee,
            requested_status=core.Status(body.status),
            token=token,
        )
        memos.set_memo(session, tx=tx, memo=body.memo, token_id=token.id)
        tags.set_tags(session, tx=tx, tags=chosen, token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _saved(session, tx.id, include_transfer_clearing=security.can_read(token.scopes))


@router.post("/transfer", status_code=status.HTTP_201_CREATED)
def create_transfer(
    body: TransferCreate, token: WriteToken, session: DbSession
) -> TransactionDetail:
    """One transaction, two real-account postings — never two mirrored rows."""
    try:
        chosen = tags.resolve(session, body.tags)
        tx = ledger.create_transfer(
            session,
            from_account_ref=body.from_account,
            to_account_ref=body.to_account,
            amount=body.amount,
            date=body.date,
            payee_name=body.payee,
            requested_status=core.Status(body.status),
            token=token,
        )
        memos.set_memo(session, tx=tx, memo=body.memo, token_id=token.id)
        tags.set_tags(session, tx=tx, tags=chosen, token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(session, tx.id, include_transfer_clearing=security.can_read(token.scopes))


@dataclass(frozen=True)
class _TransactionFilters:
    """The rows `GET /transactions` lists and `POST
    /transactions/selection/totals` adds up: one declaration, so the two
    cannot read a filter differently. A new filter goes here."""

    posting_accounts: PostingAccountsQuery
    account: Annotated[str | None, Query()] = None
    category: Annotated[str | None, Query(description="category subtree, e.g. expenses.dining")] = (
        None
    )
    payee: Annotated[str | None, Query()] = None
    tag: Annotated[
        str | None,
        Query(
            description="a tag's id, or its name in any case: the rows with it on the "
            "transaction or on a line of it; with `category`, those where it covers a posting "
            "of that category. 422 when no tag has the name"
        ),
    ] = None
    untagged: Annotated[
        bool,
        Query(
            description="only the rows no tag covers: none on the transaction, nor on at least "
            "one of a split's lines (with `category`, one of that category's lines). On its own "
            "that includes income and transfers: the rows behind *No tag* in spending by tag are "
            "those with the report's `category`, or `category=expenses` when it has none, and its "
            "dates and account filters"
        ),
    ] = False
    q: Annotated[
        str | None,
        Query(
            description=(
                "search: words all found in payee, description or memo "
                '("a phrase", -word excludes, word~ allows one typo; payee:, desc:, memo: '
                "scope one; "
                "payee:py_... is that payee), plus account:, category:, tag: "
                '(tag:maine, tag:"work expense", -tag:maine), '
                "amount:>100 (magnitude; is:debit or is:credit for direction), "
                "amount:10..20, date:2026-10, date:2026-01..2026-03, "
                "status:pending,posted, is:needs-review (-is:needs-review: every other row). "
                "A malformed clause is a 422."
            )
        ),
    ] = None
    start: Annotated[date_type | None, Query()] = None
    end: Annotated[date_type | None, Query()] = None
    status_in: Annotated[
        list[str] | None,
        Query(
            alias="status",
            description=(
                "statuses to return (default pending and posted): pending, posted, expected, "
                "void, and three values that are views, not stored statuses. hand_entered: "
                "the open expected rows no schedule made that a person or an agent entered "
                "(origin human or agent), waiting for the bank's transaction to match them (a "
                "manual import's uncleared rows are not among them). unmatched: the Not cleared "
                "view through today, including entries waiting for the bank and rows pending at "
                "the bank on an account whose online balance excludes them. With account naming a "
                "real account, only its side is considered. upcoming: plans and transactions "
                "dated after today. status=pending&status=posted&status=unmatched is All "
                "activity through today, status=unmatched is Not cleared and status=upcoming is "
                "Upcoming view. expected already includes every expected row."
            ),
        ),
    ] = None
    include_voided: Annotated[
        bool,
        Query(
            description="also list the zero rows voids left (the register's VOID rows, "
            "decision 174); hidden by default because they move nothing"
        ),
    ] = False
    needs_review: Annotated[
        bool | None,
        Query(
            description="true = the rows that need review (decision 141: a bank transaction "
            "with no category, an unaccepted reconciliation adjustment); false = every "
            "other row"
        ),
    ] = None

    def search(self) -> dict[str, Any]:
        """As keywords of `ledger.search_transactions` and `totals_of_filter`."""
        return {
            "account_ref": self.account,
            "category_subtree": self.category,
            "payee": self.payee,
            "tag": self.tag,
            "untagged": self.untagged,
            "q": self.q,
            "start": self.start,
            "end": self.end,
            "statuses": self.status_in,
            "needs_review": self.needs_review,
            "include_voided": self.include_voided,
            "posting_accounts": self.posting_accounts,
        }

    def only_account(self) -> bool:
        """No filter but `account`, which also says whose amounts to show."""
        return not self.posting_accounts.active and self == replace(
            _TransactionFilters(posting_accounts=self.posting_accounts), account=self.account
        )


TransactionFilters = Annotated[_TransactionFilters, Depends()]

RegisterViewQuery = Annotated[
    register_read.RegisterView | None,
    Query(description="activity for one account's All activity, or annotated for row states"),
]
ForecastDaysQuery = Annotated[
    int | None, Query(ge=0, le=365, description="All activity look-ahead; 0 is Off")
]


def _correction_steps_read_once(session: DbSession) -> Iterator[None]:
    with lineage.steps_read_once(session):
        yield


@router.get(
    "",
    dependencies=[
        Depends(_correction_steps_read_once, scope="function"),
        disclose(
            Emits(
                payee=True,
                description=(
                    "items[].description",
                    "items[].memo",
                    "items[].void.note",
                    "items[].merge.covers[].memo",
                    "items[].transfer_card.outgoing_description",
                    "items[].transfer_card.incoming_description",
                    "did_you_mean",
                ),
                amount=(
                    "items[].amount",
                    "items[].amount_source",
                    "items[].remainder_amount",
                    "items[].value_change",
                    "items[].balance_adjustment",
                    "items[].void.amount",
                    "items[].merge.covers[].amount",
                    "items[].split_brief[].amount",
                    "items[].split_card.lines[].amount",
                    "items[].split_card.copied_from_amount",
                    "items[].transfer_card.amount",
                    "items[].transfer_clearing.sides[].amount",
                ),
                balance=(
                    "items[].balance",
                    "items[].projected_balance",
                    "register.today_balance",
                ),
            )
        ),
    ],
)
@live(*FINANCE)
def search_transactions(
    request: Request,
    token: ReadToken,
    session: DbSession,
    filters: TransactionFilters,
    with_category_provenance: Annotated[
        bool,
        Query(
            description="fill category_source from the audit trail on every row; without it "
            "only a pending bank transaction's is filled"
        ),
    ] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    # SQL OFFSET is a bigint: a larger value is a 422, not a 500 (#940).
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    include_total: Annotated[
        bool,
        Query(
            description="false skips counting every row the filters select (total is null; "
            "has_more still says whether rows follow): a register page that does not show "
            "the count reads much faster on a long history"
        ),
    ] = True,
    sort: Annotated[
        SortKey,
        Query(
            description="the column the rows are ordered by, by the value each row shows: date "
            "(the register's own order, the default), amount (signed; the bare number, "
            "whatever the currency; with no account named a transfer sorts as money out, "
            "though its amount here is the amount moved), category (by name, ignoring case "
            "and accents; a split, any transfer (a split loan payment too) and an entry on "
            "one of Purser's own accounts, such as a value change, have none), "
            "cleared (not cleared, then pending at the bank, then every other row) or payee "
            "(ignoring case and accents). Ties are newest first in either direction, and a "
            "row with no value in the column comes last in either direction. balance stays "
            "the balance after the row in date order"
        ),
    ] = "date",
    direction: Annotated[
        SortDirection,
        Query(description="desc (the default: newest, largest or Z first) or asc"),
    ] = "desc",
    after: Annotated[
        str | None,
        Query(
            description="a page's `next_cursor`: only the rows that follow that page. Reads "
            "as fast far down a long history as at its top, where a large offset does not, "
            "and rows added meanwhile neither repeat nor skip one. Keep the other filters "
            "the same. `offset` counts from there and `total` is null. The default order only: "
            "refused with any other `sort` or `direction`"
        ),
    ] = None,
    register_view: RegisterViewQuery = None,
    forecast_days: ForecastDaysQuery = None,
    register_section: Annotated[
        register_read.RegisterSection | None,
        Query(
            description="for newest first, ahead gives the full block above Today and history "
            "gives the paged rows below; omit for one paged list"
        ),
    ] = None,
) -> SearchPage:
    from purser import clearing
    from purser.search.textcache import consistent_search

    today = clock.ledger_today()
    unpaged = register_view == "activity" and register_section == "ahead"
    position = _cursor_position(after) if after is not None and not unpaged else None
    include_total = include_total and position is None
    # A cursor is a place in the default order; another order pages by offset.
    by_place = sort == "date" and direction == "desc"
    disclosure = getattr(request.state, "disclosure", None)
    withheld = disclosure.requested if disclosure is not None else frozenset()
    forecast_requested = register_read.wants_projection(register_view, register_section, sort)
    date_union = forecast_requested and register_section is None
    try_history = date_union and direction == "asc" and filters.only_account()

    type SearchRead = tuple[
        register_read.Activity | None,
        Account | None,
        list[Transaction],
        int | None,
        bool,
        str | None,
        register_read.DatePage | None,
    ]

    def read_page(start: register_read.SnapshotStart | None, history_probe: bool) -> SearchRead:
        with consistent_search(session, filters.q, start=start) as text_store:
            perspective: Account | None = None
            try:
                activity = register_read.activity_for(
                    session, register_view, filters.account, today, forecast_days, register_section
                )
                if activity is not None:
                    perspective = activity.account
                elif filters.account is not None:
                    perspective = ledger.resolve_account(session, filters.account)
                rows, total = ledger.search_transactions(
                    session,
                    **filters.search(),
                    # The extra row locates Today at a page boundary or says
                    # there are more rows when the count was skipped.
                    limit=None if unpaged else limit + int(date_union or not include_total),
                    offset=0 if unpaged else offset,
                    today=today,
                    snapshot_read=True,
                    text_store=text_store,
                    with_total=include_total and not unpaged,
                    sort=sort,
                    direction=direction,
                    after=position,
                    activity=activity,
                    history_probe=history_probe,
                )
            except ledger.LedgerError as exc:
                raise _handle(exc) from exc
            dated = (
                register_read.date_page(
                    session,
                    activity,
                    rows,
                    limit=limit,
                    direction=direction,
                    first_page=offset == 0 and position is None,
                )
                if date_union and activity is not None
                else None
            )
            has_more = not unpaged and len(rows) > limit
            if unpaged:
                total = len(rows) if include_total else None
            else:
                rows = rows[:limit]
            if total is not None and not unpaged:
                has_more = offset + len(rows) < total
            suggestion = None
            if position is not None:
                # A text search counts what it matched: here, what follows.
                total = None
            elif filters.q and total == 0 and not withheld & {"payee", "description"}:
                suggestion = ledger.did_you_mean(
                    session, filters.q, snapshot_read=True, text_store=text_store
                )
        return activity, perspective, rows, total, has_more, suggestion, dated

    result, snapshot = register_read.search_snapshot(
        session,
        read_page,
        projection=forecast_requested,
        try_history=try_history,
        days=forecast_days,
    )
    activity, perspective, rows, total, has_more, suggestion, dated = result
    # Category perspectives have no running-balance rows.
    if perspective is not None and perspective.is_virtual:
        perspective = None
    perspective_account_id = perspective.id if perspective is not None else None
    balances_map: dict[uuid.UUID, PlainDecimal] = {}
    if rows and perspective_account_id is not None:
        balances_map = balances.balances_for_transactions(
            session, perspective_account_id, [t.id for t in rows]
        )
    linked: set[uuid.UUID] = set()
    editable: set[uuid.UUID] = set()
    if rows:
        from purser import transfers

        editable = transfers.hand_made_unbacked(session, rows)
        linked = {
            row_id
            for row_id in session.execute(
                select(Transaction.superseded_by)
                .where(
                    id_in(Transaction.superseded_by, [t.id for t in rows]),
                    Transaction.status == "void",
                    # An expected a row settles is not a linked bank row: a
                    # matched bill payment carries nothing to unlink.
                    transfers.linked_original_clause(),
                )
                .distinct()
            ).scalars()
            if row_id is not None
        }
    # The badge's truth, from the same predicate as ?needs_review=true (#248).
    from purser import review as review_service

    reasons = review_service.review_reasons(session, [t.id for t in rows])
    provenance: dict[str, str] = {}
    # Without the flag only a pending bank row's source is read (#1484): the
    # register's "Confirm category" asks it, and pending rows are few.
    provenance_rows = (
        rows
        if with_category_provenance
        else [t for t in rows if t.status == "pending" and t.origin == "import"]
    )
    if provenance_rows:
        # One grouped audit read. Pending in-place categorizations audit the
        # row itself; posted corrections audit the ORIGINAL and name the
        # replacement — the register shows chain heads, so match both.
        from sqlalchemy import or_

        from purser.models import AuditLog

        ids = [t.id for t in provenance_rows]
        id_strs = [str(i) for i in ids]
        entries = session.execute(
            select(AuditLog)
            .where(
                # Every writer of these actions says "transaction". The index
                # leads with it: without it each page read the whole audit
                # trail, a row for every API call (#1434).
                AuditLog.entity_type == "transaction",
                AuditLog.action.in_(("transaction.categorize", "transaction.update")),
                or_(
                    id_in(AuditLog.entity_id, ids),
                    # before_after is encrypted (#137); the replacement id lives
                    # in its own plaintext column now.
                    id_in(AuditLog.replacement_id, ids),
                ),
            )
            # Latest wins; two rows one transaction wrote share ``at``.
            .order_by(*audit.oldest_first())
        ).scalars()
        for entry in entries:
            written = (entry.before_after or {}).get("after") or {}
            source = written.get("source")
            if not source:
                continue
            target = written.get("replacement_id") or (
                str(entry.entity_id) if entry.entity_id else None
            )
            if target in id_strs:
                provenance[target] = source
        # A row with a category has the source every other reader sees
        # (#1592); the records above answer for a transfer, a split and an
        # uncategorized row, which that reader does not read.
        from purser import hand_entries

        filed = [t for t in provenance_rows if hand_entries.is_categorized(t)]
        for t in filed:
            provenance.pop(str(t.id), None)
        for row_id, source in hand_entries.recorded_sources(session, filed).items():
            provenance[str(row_id)] = source
    locked, adjusted = _trade_flags(session, rows)
    from purser import voids

    void_info = voids.describe(session, [t.id for t in rows])
    # Split entries and coverages, read once for everything below (#1434).
    from purser import due_entries, merges, occurrences, split_backing

    page = merges.PageReads(session)
    transfer_states = transfer_clearing.read(session, rows, today, page=page)
    waiting = split_backing.unbacked_waiting(session, rows, page)
    records, entry_states = _merge_fields(session, rows, perspective_account_id, page)
    tagged = tags.tags_for(session, rows)
    briefs = _split_briefs(session, rows, tagged)
    # The page's correction roots: the identity both card kinds name a row by.
    roots = lineage.correction_roots(session, [t.id for t in rows]) if rows else {}
    split_cards = _open_split_cards(session, rows, roots)
    # A posted row voided to zero paid no occurrence.
    schedule_briefs = _schedule_briefs(
        session, [t for t in rows if t.id not in void_info or t.status != core.Status.POSTED.value]
    )
    from purser import matching

    transfer_cards = matching.row_transfer_cards(session, rows, roots)
    # Why each of the page's rows is unmatched, by the filter's own tests.
    unmatched = ledger.unmatched_kinds(
        session, rows, perspective_account_id, today=today, page=page
    )
    waiting_for_bank = due_entries.waiting_for_bank(session, rows)
    answers = occurrences.amount_answers(session, rows, perspective_account_id)
    marks = clearing.classify(session, rows, today)
    notes = memos.memos_for(session, rows)
    register_waiting = (
        dated.waiting
        if dated is not None
        else (
            register_read.waiting_rows(
                session,
                rows,
                perspective,
                today,
                activity.section if activity else None,
            )
            if register_view is not None
            else set()
        )
    )
    register_late = (
        register_read.late_rows(session, rows, today, register_waiting)
        if register_view is not None
        else set()
    )
    today_index = dated.index if dated is not None else None
    forecast = (
        register_read.read_forecast(session, activity, snapshot)
        if activity is not None and forecast_requested and (dated is None or dated.needs_forecast)
        else None
    )
    items = []
    for t in rows:
        item = TransactionOut.from_model(
            t,
            perspective_account_id=perspective_account_id,
            has_linked_originals=t.id in linked,
            category_source=provenance.get(str(t.id)),
            review_reason=reasons.get(t.id),
            balance=balances_map.get(t.id),
            securities_trade_locked=t.id in locked,
            balance_adjustment=t.id in adjusted,
            void=void_info.get(t.id),
            split_unbacked=t.id in waiting,
            split_brief=briefs.get(t.id),
            split_card=split_cards.get(t.id),
            transfer_card=transfer_cards.get(t.id),
            merge=records.get(t.id),
            split_entry=entry_states.get(t.id),
            unmatched=unmatched.get(t.id),
            waiting_for_bank=t.id in waiting_for_bank,
            clearing_mark=clearing.from_perspective(t, perspective_account_id, marks),
            transfer_editable=t.id in editable,
            memo=notes.get(t.stable_id),
            tagged=tagged,
            schedule=schedule_briefs.get(t.id),
        )
        item.transfer_clearing = transfer_states.get(t.id)
        item.amount_estimated, item.amount_source = answers.get(t.id, (None, None))
        if register_view is not None:
            item.register_state = register_read.row_state(
                t,
                today,
                late=t.id in register_late,
                voided=t.id in void_info,
                waiting=t.id in register_waiting,
            )
        if forecast_requested:
            projected = (
                forecast.rows.get(t.id)
                if forecast is not None and item.register_state != "void"
                else None
            )
            item.projected_balance = projected.balance if projected else None
            item.projected_balance_date = projected.date if projected else None
        items.append(item)
    out = SearchPage(
        items=items,
        total=total,
        has_more=has_more,
        next_cursor=(
            _cursor(
                rows[-1],
                register_read.in_history(rows[-1], today, register_waiting) if date_union else None,
            )
            if has_more and rows and by_place
            else None
        ),
        limit=limit,
        offset=0 if unpaged else offset,
        did_you_mean=suggestion,
    )
    if activity is not None:
        out.register_data = RegisterOut(
            today=today,
            forecast_days=activity.days,
            forecast_state=forecast.forecast_state if forecast else None,
            today_balance=(
                forecast.today_balance
                if forecast and (not date_union or today_index is not None)
                else None
            ),
            forecast_only_count=forecast.forecast_only_count if forecast else None,
            today_index=today_index,
        )
    return out


# NOTE: these literal paths MUST be declared before /{tx_id} below.
# FastAPI matches routes in registration order, so /transactions/review-batch
# declared after it is swallowed by the parameterized route and 422s trying
# to parse "review-batch" as a UUID.
class ReviewAccountSummary(BaseModel):
    account_id: uuid.UUID
    path: str
    name: str
    total: int = Field(description="rows on this account that need review")
    uncategorized: int = Field(description="of them, bank transactions with no category")
    reconciliation_adjustments: int = Field(
        description="of them, reconciliation adjustments nobody has explained or accepted"
    )
    pending: int = Field(description="of them, pending rows")
    agent_pending: int = Field(
        description="legacy count kept for transition (decision 226): pending rows an API "
        "token wrote; no longer a Needs attention type"
    )


class UncategorizedOther(BaseModel):
    """Live rows on an uncategorized category that are not flagged for review
    (#796): a QIF, CSV or Quicken history, or rows a person or an agent
    entered with no category (every such row when review_uncategorized is
    off). A backlog to categorize when the person wants complete reports;
    decision 141's needs review does not change."""

    count: int
    oldest_date: date_type | None
    newest_date: date_type | None
    q: str = Field(description="the search (GET /transactions q) that lists these rows")


class ReviewSummary(BaseModel):
    account_id: uuid.UUID | None = None
    total: int = Field(description="rows that need review, each counted once")
    uncategorized: int = Field(description="of them, bank transactions with no category")
    reconciliation_adjustments: int = Field(
        description="of them, reconciliation adjustments nobody has explained or accepted"
    )
    pending: int = Field(description="of them, pending rows")
    agent_pending: int = Field(
        description="legacy count kept for transition (decision 226): pending rows an API "
        "token wrote; no longer a Needs attention type"
    )
    oldest_date: date_type | None = Field(description="the oldest row that needs review")
    uncategorized_other: UncategorizedOther = Field(
        description="rows with no category that do NOT need review (imported history, rows "
        "a person or an agent entered): not part of total"
    )
    accounts: list[ReviewAccountSummary] = Field(
        description="per real account; a transfer counts on both, so these must not be summed"
    )


@router.get("/review-summary", dependencies=[disclose(NOTHING)])
@live(LEDGER, SCHEDULES)
def review_summary(
    token: ReadToken, session: DbSession, account: str | None = None
) -> ReviewSummary:
    """How many transactions need review, by reason (decision 141: a
    bank transaction with no category, a reconciliation adjustment nobody has
    explained or accepted), and on which accounts. Transfers count once
    globally but appear on both accounts; per-account totals must not be
    summed."""
    from purser import review as review_service

    try:
        account_id = ledger.resolve_account(session, account).id if account is not None else None
        return ReviewSummary(
            account_id=account_id, **review_service.summary(session, account_id=account_id)
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


class ReviewBatchRow(BaseModel):
    id: uuid.UUID
    date: date_type
    account: str | None
    payee: str | None
    description: str | None
    amount: PlainDecimal | None = Field(description="the account leg (negative = money out)")
    status: str
    reason: ReviewReason
    category: str | None = Field(description="the category path when there is one")
    account_id: uuid.UUID | None = None
    account_name: str | None = None
    currency: str | None = None
    is_split: bool | None = Field(
        default=None, description="true if the row has no single editable category"
    )


class OlderReviewRows(BaseModel):
    count: int
    q: str = Field(
        description="the Transactions search for uncategorized review rows before the window"
    )


class ReviewBatch(BaseModel):
    total: int = Field(
        description="rows that need review (on the account and for the reason, when given)"
    )
    rows: list[ReviewBatchRow]
    remaining: int = Field(description="rows after this page")
    older: OlderReviewRows | None = Field(
        default=None, description="older uncategorized review rows in attention mode"
    )


@router.get(
    "/review-batch",
    response_model_exclude_unset=True,
    dependencies=[
        disclose(
            Emits(
                payee=True,
                narrative=True,
                description=("rows[].description",),
                amount=("rows[].amount",),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES, CLOCK)
def review_batch(
    token: ReadToken,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=25)] = 10,
    account: Annotated[str | None, Query()] = None,
    reason: Annotated[
        ReviewReason | None,
        Query(description="only the rows that need review for this reason"),
    ] = None,
    offset: Annotated[
        int, Query(ge=0, description="skip the rows of earlier pages (same order)")
    ] = 0,
    attention: Annotated[
        bool, Query(description="page recent uncategorized rows and count the older ones")
    ] = False,
) -> ReviewBatch:
    """The rows that need review, newest first, with their reason and what it
    takes to fix them — the same payload as the MCP tool `review_batch`, from
    one service function. `reason` keeps one reason's rows and `offset` pages
    on (`remaining` counts the rows after this page)."""
    from purser import review as review_service

    try:
        return ReviewBatch(
            **review_service.batch(
                session,
                limit=limit,
                account_ref=account,
                reason=reason,
                offset=offset,
                attention=attention,
            )
        )
    except ledger.LedgerError as exc:  # unknown (404) or malformed (422, #214) account
        raise _handle(exc) from exc


SELECTION_MAX = 50


class PresentIn(BaseModel):
    transaction_ids: list[uuid.UUID] = Field(min_length=1, max_length=SELECTION_MAX)
    note: str | None = Field(default=None, max_length=200)


class PresentOut(BaseModel):
    url: str
    count: int


class CategorizeRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_id: str
    category: str = Field(description="a category id or path, as PATCH /transactions/{id} takes")


class CategorizeIn(BaseModel):
    """Either `rows` (each transaction with its category) or
    `transaction_ids` with one `category` for all of them."""

    model_config = ConfigDict(extra="forbid")

    rows: list[CategorizeRow] | None = Field(None, description="each transaction and its category")
    transaction_ids: list[str] | None = Field(
        None, description="transactions that all take `category`"
    )
    category: str | None = Field(None, description="the category for every transaction_ids row")
    dry_run: bool = Field(False, description="check every row and write nothing")


CategorizeResultKind = Literal["changed", "unchanged", "refused"]


class CategorizeResult(BaseModel):
    transaction_id: str
    result: CategorizeResultKind = Field(
        description="changed: given the category (would be, on a dry run) · unchanged: it "
        "already has it, now recorded as the caller's choice · refused: not changed (`reason`)"
    )
    category: str | None = Field(None, description="changed: the category it has now")
    id: str | None = Field(
        None,
        description="changed: the transaction that carries the category now (a posted row's "
        "replacement); not set on a dry run",
    )
    reason: str | None = Field(None, description="refused: why")


class CategorizeOut(BaseModel):
    dry_run: bool
    batch_id: str | None = Field(
        description="the audit request id every change of this call carries "
        "(GET /audit?request_id=); null on a dry run"
    )
    counts: dict[str, int] = Field(description="how many rows had each result")
    results: list[CategorizeResult] = Field(description="one per row, in the order given")


@router.post("/categorize")
def categorize(body: CategorizeIn, token: WriteToken, session: DbSession) -> CategorizeOut:
    """Give many transactions their category in one call (#797): 1 to 500
    rows, as `rows` of `{transaction_id, category}` or as `transaction_ids`
    with one `category`. Each row is categorized as PATCH /transactions/{id}
    with a category would (a pending row in place, a posted one by a reversal
    and a replacement, one audit row each) and answers `changed`,
    `unchanged` or `refused` with the reason; a refused row never stops the
    others. A row that already has the category is `unchanged`: the category
    is recorded as the caller's choice, which no rule applied to history or
    automatic link replaces, and the row is not rewritten. A `[account]`
    transfer target, a split, a transfer, a row on a closed account are
    refused.
    Every row it names stays locked until the call ends, changed or not:
    a bank sync that meets one can deadlock with it, and the 409 that
    ends it is safe to retry. A retry after a lost answer finds the rows
    already changed `unchanged`. `batch_id` ties the
    call's audit rows together (GET /audit?request_id=, admin). `dry_run`
    checks every row the same way and writes nothing."""
    from purser import categorize as categorize_service

    try:
        pairs = categorize_service.requested_rows(
            rows=[row.model_dump() for row in body.rows] if body.rows is not None else None,
            transaction_ids=body.transaction_ids,
            category=body.category,
        )
        result = categorize_service.set_categories(
            session, rows=pairs, token=token, dry_run=body.dry_run
        )
    except ledger.LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    session.commit()
    return CategorizeOut(**result)


@router.post("/present", dependencies=[disclose(NOTHING)])
def present(body: PresentIn, token: ReadToken, session: DbSession) -> PresentOut:
    """Show the person transactions without passing their details through
    the caller (#613; the MCP `present` tool). Returns a link that opens
    those rows, in full detail and in the order given, for the signed-in
    person in Purser's web app; an integration replies with the link instead
    of repeating payees, descriptions or amounts. Up to 50 ids; the note (200
    characters or fewer) is shown above the rows. The link carries only ids
    and the note. A read: nothing changes."""
    from purser.selection import selection_link

    try:
        out = selection_link(session, [str(t) for t in body.transaction_ids], body.note)
    except ledger.LedgerError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return PresentOut(**out)


@router.get("/selection", dependencies=[disclose(NOTHING)])
@live(LEDGER, SCHEDULES)
def selection(
    token: ReadToken,
    session: DbSession,
    ids: Annotated[list[uuid.UUID], Query(alias="id", max_length=SELECTION_MAX)],
    register_view: Annotated[Literal["annotated"] | None, Query()] = None,
) -> list[TransactionDetail]:
    """The rows an agent showed the person with `present` (MCP tool or
    `POST /transactions/present`; #437, #613), in full detail and in the
    order given. A signed-in person's view: the point of `present` is that
    the values reach the person without passing through the model, so an API
    token is refused."""
    if token.kind != "session":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "a presented selection is for a signed-in person"
        )
    try:
        resolved = transaction_identity.resolve_many(session, ids)
        missing = next((tx_id for tx_id in ids if tx_id not in resolved), None)
        if missing is not None:
            raise ledger.NotFoundError(f"transaction {missing} not found")
        return [
            _detail(session, tx_id, annotate_register=register_view is not None)
            for tx_id in dict.fromkeys(resolved[value] for value in ids)
        ]
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


class SelectionTotalsIn(BaseModel):
    """The selection, when it is not every row the filters select."""

    model_config = ConfigDict(extra="forbid")

    transaction_ids: list[uuid.UUID] | None = Field(
        default=None,
        description="the selected rows, any number of them; the whole selection, so no filter "
        "but `account` goes with it",
    )
    excluded_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="rows taken out of what the filters select (Select All, then some rows "
        "cleared); one the filters do not select changes nothing",
    )

    @model_validator(mode="after")
    def _one_kind(self) -> "SelectionTotalsIn":
        if self.transaction_ids is not None and self.excluded_ids:
            raise ValueError("excluded_ids goes with the filters, not with transaction_ids")
        return self


class CurrencyTotalOut(BaseModel):
    currency: str
    total: PlainDecimal


class SelectionTotalsOut(BaseModel):
    count: int = Field(description="the rows selected")
    totals: list[CurrencyTotalOut] = Field(
        description="the sum of the rows' amounts as GET /transactions shows them (with no "
        "`account`, a transfer as money out), one entry per currency, by currency code; "
        "empty when no selected row has an amount"
    )
    without_amount: int = Field(
        description="selected rows counted but not added: void rows, which move nothing, and "
        "rows whose `amount` is null"
    )


@contextmanager
def _selection(
    session: Session,
    body: SelectionTotalsIn,
    filters: _TransactionFilters,
    register_view: register_read.RegisterView | None,
    forecast_days: int | None,
) -> Iterator[tuple[set[uuid.UUID] | None, dict[str, Any]]]:
    """The one reading of a selection: the exact rows it names, or None and
    the keywords of `ledger.totals_of_filter` for the rows its filters list.
    A ledger refusal in the block is answered as one."""
    from purser.search.textcache import consistent_search

    ids = body.transaction_ids
    if ids is not None and not filters.only_account():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "transaction_ids is the whole selection: send no filter but account with it",
        )
    with consistent_search(session, filters.q) as text_store:
        try:
            if ids is not None:
                resolved = transaction_identity.resolve_many(session, set(ids))
                missing = next((tx_id for tx_id in ids if tx_id not in resolved), None)
                if missing is not None:
                    raise ledger.NotFoundError(f"transaction {missing} not found")
                yield set(resolved.values()), {}
            else:
                excluded = transaction_identity.resolve_many(session, set(body.excluded_ids))
                today = clock.ledger_today()
                yield (
                    None,
                    {
                        "excluded": set(excluded.values()),
                        **filters.search(),
                        "today": today,
                        "snapshot_read": True,
                        "text_store": text_store,
                        "activity": register_read.activity_for(
                            session, register_view, filters.account, today, forecast_days
                        ),
                    },
                )
        except ledger.LedgerError as exc:
            raise _handle(exc) from exc


@router.post("/selection/totals", dependencies=[disclose(NOTHING)])
def selection_totals(
    body: SelectionTotalsIn,
    filters: TransactionFilters,
    token: ReadToken,
    session: DbSession,
    register_view: RegisterViewQuery = None,
    forecast_days: ForecastDaysQuery = None,
) -> SelectionTotalsOut:
    """What a selection of transactions adds up to (#1590): the count, and the
    total per currency. Send `transaction_ids` for a list of rows, or send
    `{}` with the filters of `GET /transactions` as query parameters for every
    row they select, with `excluded_ids` for the rows left out.

    A row counts once, by the `amount` `GET /transactions` gives it for the
    same `account`: a split by its whole amount; a transfer by its signed side
    on that account, and with no account as money out (negative), the way a
    list across accounts shows it, though its `amount` there is positive. A
    read: nothing changes."""
    with _selection(session, body, filters, register_view, forecast_days) as (ids, selected):
        out = (
            ledger.totals_of_rows(session, ids, account_ref=filters.account)
            if ids is not None
            else ledger.totals_of_filter(session, **selected)
        )
    return SelectionTotalsOut(
        count=out.count,
        totals=[CurrencyTotalOut(currency=code, total=total) for code, total in out.totals],
        without_amount=out.without_amount,
    )


class TagShare(TagBrief):
    count: int = Field(
        description="how many of the selected transactions have it on the transaction itself"
    )


class SelectionTagsOut(BaseModel):
    count: int = Field(
        description="the selected transactions that take tags: every one but those voided while "
        "pending"
    )
    tags: list[TagShare] = Field(
        description="each tag any of them has, by name. Its `count` is the transactions with it "
        "on the transaction itself: all when that is the selection's `count`, some when it is "
        "less (0 when it is only on lines of splits), and a tag not listed is on none"
    )

    @classmethod
    def read(
        cls, session: Session, row_ids: Collection[uuid.UUID], **more: Any
    ) -> "SelectionTagsOut":
        count, shares = tags.shares(session, row_ids)
        return cls(
            count=count,
            tags=[
                TagShare(**brief.model_dump(), count=held)
                for brief, (_, held) in zip(
                    TagBrief.many([tag for tag, _ in shares]), shares, strict=True
                )
            ],
            **more,
        )


class SelectionTagsIn(SelectionTotalsIn):
    add: list[str] = Field(default_factory=list, description=f"tags to put on. {TAG_REFS_HELP}")
    remove: list[str] = Field(
        default_factory=list,
        description="tags to take off, from the transaction and from its lines; named as in "
        "`add`. One in both is taken off first, then put on the transaction",
    )


class SelectionTagged(SelectionTagsOut):
    changed: int = Field(description="how many of them the call changed")


@router.post("/selection/tags/state", dependencies=[disclose(NOTHING)])
def selection_tags(
    body: SelectionTotalsIn,
    filters: TransactionFilters,
    token: ReadToken,
    session: DbSession,
    register_view: RegisterViewQuery = None,
    forecast_days: ForecastDaysQuery = None,
) -> SelectionTagsOut:
    """Which tags a selection of transactions has: all, some or none of them.
    The selection is the one `POST /transactions/selection/totals` takes. A
    read: nothing changes."""
    with _selection(session, body, filters, register_view, forecast_days) as (ids, selected):
        rows = ids if ids is not None else ledger.rows_of_filter(session, **selected)
        return SelectionTagsOut.read(session, rows)


@router.post(
    "/selection/tags",
    response_model=SelectionTagged,
    responses={204: {"description": "Tag change saved by a write-only token."}},
)
def tag_selection(
    body: SelectionTagsIn,
    filters: TransactionFilters,
    token: WriteToken,
    session: DbSession,
    register_view: RegisterViewQuery = None,
    forecast_days: ForecastDaysQuery = None,
) -> SelectionTagged | Response:
    """Put tags on, and take tags off, many transactions at once: the rows
    `transaction_ids` names, or with the filters of `GET /transactions` as
    query parameters every row they list but `excluded_ids`. `add` puts a
    tag on the transaction itself, and leaves the tags of its lines alone;
    `remove` takes it off the lines too. One voided while pending is
    passed over. One History entry per transaction changed, and no
    correction. The answer carries the selection's tags afterwards."""
    with _selection(session, body, filters, register_view, forecast_days) as (ids, selected):
        rows = ids if ids is not None else ledger.rows_of_filter(session, **selected)
    # Outside the block: with a search text it holds the lock every search waits for.
    try:
        changed = tags.change_many(
            session,
            rows,
            add=tags.resolve(session, body.add),
            remove=tags.resolve(session, body.remove),
            token_id=token.id,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if not security.can_read(token.scopes):
        session.commit()
        return Response(status_code=204)
    out = SelectionTagged.read(session, rows, changed=changed)
    session.commit()
    return out  # type: ignore[return-value]


@router.get(
    "/{tx_id}",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=(
                    "description",
                    "memo",
                    "change_note",
                    "postings[].memo",
                    "split.lines[].memo",
                    "void.note",
                    "merge.covers[].memo",
                ),
                amount=(
                    "amount",
                    "amount_source",
                    "postings[].amount",
                    "split.lines[].amount",
                    "remainder_amount",
                    "value_change",
                    "balance_adjustment",
                    "void.amount",
                    "merge.covers[].amount",
                    "transfer_clearing.sides[].amount",
                ),
                balance=("balance",),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
def get_transaction(
    tx_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    account: Annotated[str | None, Query(description="show the signed leg on this account")] = None,
    register_view: Annotated[Literal["annotated"] | None, Query()] = None,
) -> TransactionDetail:
    today = clock.ledger_today()
    consistent_read(session)
    try:
        perspective = ledger.resolve_account(session, account).id if account else None
        return _detail(
            session,
            transaction_identity.resolve(session, tx_id),
            perspective,
            today=today,
            annotate_register=register_view is not None,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


@router.get(
    "/{transaction_id}/history",
    # A change's detail quotes payees, descriptions and amounts ("Amount
    # -62.00 -> -64.18"): rendered withhold-aware by the service, which names
    # what it left out; payee names and narrative are scrubbed by value too.
    dependencies=[disclose(history_service.HISTORY_EMITS)],
)
@live(LEDGER, SCHEDULES)
def transaction_history(
    transaction_id: uuid.UUID,
    request: Request,
    token: ReadToken,
    session: DbSession,
    cursor: Annotated[
        str | None, Query(description="next_cursor from the previous page; omit for the newest")
    ] = None,
    limit: Annotated[
        int, Query(ge=1, le=history_service.MAX_LIMIT, description="changes per page")
    ] = history_service.DEFAULT_LIMIT,
) -> history_service.TransactionHistory:
    """Who or what created this transaction, when, and every later change
    across its correction chain, newest first (#981). Answers exactly when
    `GET /transactions/{id}` does. Names follow existing access: a person's
    name to every caller, a token's own name only to a caller who may
    manage that token (decision 75). Changes older than `retention_days`
    are pruned from the audit log; `may_be_incomplete` says when that can
    have cut the list, or when the row was corrected more times than one
    history follows (`created` is then null if its first row is not known)."""
    disclosure = getattr(request.state, "disclosure", None)
    withheld = set(disclosure.requested) if disclosure is not None else set()
    try:
        return history_service.transaction_history(
            session,
            tx_id=transaction_id,
            caller=token,
            cursor=cursor,
            limit=limit,
            withheld=withheld,
        )
    except history_service.BadCursor as exc:
        raise HTTPException(422, str(exc)) from exc
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


@router.patch(
    "/{tx_id}",
    response_model=SavedTransactionDetail,
    dependencies=[disclose(Emits(description=("change_note",), amount=("change_note",)))],
    responses={204: {"description": "Transaction updated by a write-only token."}},
)
def update_transaction(
    tx_id: uuid.UUID, body: TransactionUpdate, token: WriteToken, session: DbSession
) -> SavedTransactionDetail | Response:
    """pending/expected edit in place; posted becomes an atomic
    reversal + replacement pair. Naming only the category a pending or posted
    row already has records it as the caller's choice and changes nothing else:
    no reversal, no event. category='[account]'
    converts the row to a transfer; a plain category on a transfer converts
    it back (send `account` = the side that keeps the row). An amount on an
    expected/pending transfer is the leg of `account` (a schedule instance
    defaults to its schedule's account) and moves both legs, never the
    direction; a posted or bank-linked transfer is refused with how to
    correct it. securities_trade=true marks a feed-holdings brokerage row a
    securities trade and proposes a rule for rows like it in the inbox
    (`suggestion_id`). With read scope the answer lists the row's transfer
    candidates (`transfer_candidates`, decision 242)."""
    from purser import suggestions

    # The ledger reads None as "leave it": a payee sent as null is cleared.
    payee = body.payee or "" if "payee" in body.model_fields_set else None

    def edit(exact: uuid.UUID) -> Transaction:
        return ledger.update_transaction(
            session,
            tx_id=exact,
            token=token,
            date=body.date,
            amount=body.amount,
            category_ref=body.category,
            payee_name=payee,
            account_ref=body.account,
            securities_trade=body.securities_trade,
            addressed_as=tx_id,
            change_note=body.note,
        )

    try:
        ledger_edit = payee is not None or any(
            value is not None for name, value in body if name not in ("memo", "tags")
        )
        chosen = tags.resolve(session, body.tags) if body.tags is not None else None
        if ledger_edit or not body.model_fields_set & {"memo", "tags"}:
            tx = transaction_identity.write(session, tx_id, edit)
        else:
            tx = ledger.get_transaction(session, transaction_identity.resolve(session, tx_id))
        if "memo" in body.model_fields_set:
            memos.set_memo(session, tx=tx, memo=body.memo, token_id=token.id)
        if chosen is not None:
            tags.set_tags(session, tx=tx, tags=chosen, token_id=token.id)
        proposed = (
            suggestions.propose_trade_rule(session, tx=tx, token=token)
            if body.securities_trade
            else None
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if not security.can_read(token.scopes):
        return Response(status_code=204)
    detail = _saved(session, tx.id)
    detail.suggestion_id = proposed.id if proposed is not None else None
    return detail


@router.post("/{tx_id}/post")
def post_transaction(tx_id: uuid.UUID, token: WriteToken, session: DbSession) -> TransactionDetail:
    """Post an expected or pending entry as it stands (write scope). 422 for
    an expected entry on an account a bank feeds, or an entry waiting for its
    bank transaction (match that instead, or it would count the money twice), for
    an entry on a loan or property with a feed (it counts while it is pending,
    open to the lender's own transaction), and
    for a planned occurrence with a proposed match (`match_proposed`, with
    `match_id` and `posted_id`: confirm or reject it first)."""
    try:
        tx = transaction_identity.write(
            session,
            tx_id,
            lambda exact: ledger.transition_status(
                session, tx_id=exact, new_status=core.Status.POSTED, token=token, addressed_as=tx_id
            ),
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(session, tx.id, include_transfer_clearing=security.can_read(token.scopes))


class UnlinkResult(BaseModel):
    transfer_id: uuid.UUID
    transfer_voided: bool
    resurrected_ids: list[uuid.UUID]


@router.post("/{tx_id}/unlink-transfer")
def unlink_transfer(tx_id: uuid.UUID, token: WriteToken, session: DbSession) -> UnlinkResult:
    """Undo a transfer's link: resurrect the voided bank transactions (their
    content hashes move with them, so re-imports stay no-ops) and suppress
    the automatic relink paths."""
    from purser import transfers

    try:
        result = transaction_identity.write(
            session,
            tx_id,
            lambda exact: transfers.unlink_transfer(session, transfer_id=exact, token=token),
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return UnlinkResult(**result)


class SplitLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str = Field(
        description="category path or id, or '[account path or id]' for an account line"
    )
    amount: PlainDecimal = Field(
        decimal_places=4,
        max_digits=20,
        description="the line's share of the row's amount, in the flat form's sign (negative ="
        " money out); the lines sum to the row's amount",
    )
    memo: str | None = Field(default=None, max_length=splits.MAX_MEMO_CHARS)
    tags: list[str] | None = Field(
        default=None,
        description="the line's own tags; an empty list removes them. Left out, the line keeps "
        f"the tags of the one it replaces. {TAG_REFS_HELP}",
    )
    takes_difference: bool | None = Field(
        default=None,
        description="category line that takes any difference when the bank transaction "
        "replaces this split",
    )
    backing_ids: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=splits.MAX_BACKING_ROWS,
        description="account line only: bank transactions on that account whose amounts sum "
        "exactly to"
        " the line's leg (its amount, negated); they are matched to it. At most"
        f" {splits.MAX_BACKING_ROWS} across the split's lines",
    )


class SplitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lines: list[SplitLineIn] = Field(min_length=2, max_length=splits.MAX_LINES)
    dry_run: bool = False


class SplitResult(BaseModel):
    """What a split write did (or, with `dry_run`, would do)."""

    transaction_id: uuid.UUID = Field(description="the split transaction's stable ID")
    replaces_id: uuid.UUID | None = None
    dry_run: bool = False
    status: str | None = None
    account: str
    amount: PlainDecimal
    category: str | None = None
    lines: list[SplitLineOut] = Field(default_factory=list)
    backing_added: list[uuid.UUID] = Field(default_factory=list)
    backing_restored: list[uuid.UUID] = Field(
        default_factory=list, description="rows that backed the split before and come back"
    )
    restored_ids: list[uuid.UUID] = Field(
        default_factory=list, description="the clones those rows came back as"
    )


class BackingCandidate(BaseModel):
    id: uuid.UUID
    date: date_type
    amount: PlainDecimal
    status: str = Field(
        description="pending | posted, or merged for one already matched to this split"
    )
    payee: str | None
    description: str | None
    backing: bool = Field(description="already backs this split")
    exact: bool = Field(description="its amount is exactly the `amount` asked for")


class BackingCandidates(BaseModel):
    account: str
    window_days: int
    amount: PlainDecimal | None
    candidates: list[BackingCandidate]


@router.put("/{tx_id}/split")
def split_transaction(
    tx_id: uuid.UUID, body: SplitIn, token: WriteToken, session: DbSession
) -> SplitResult:
    """Split a row across categories and `[Account]` lines, or replace the
    lines of a split (decision 118). The row keeps its real leg at the
    bank's amount; the lines must sum to it. An account line's
    `backing_ids` match that account's bank transactions to it, so nothing
    is counted twice; those that backed it before and are not named again
    come back. A posted row becomes a reversal + replacement; a manual
    pending row changes in place; a bank pending is refused until it posts.
    A request whose lines equal the split's current lines and differ only in
    `backing_ids` attaches and detaches those rows without a correction pair
    (`replaces_id` null, the split keeps its id; decision 180); a detach is
    remembered, so the row is never attached again automatically. So does one
    that differs only in the lines' `tags`.
    `dry_run` validates and writes nothing."""
    from purser import splits

    def split(exact: uuid.UUID) -> dict[str, Any]:
        backing = transaction_identity.resolve_many(
            session, {row for line in body.lines for row in line.backing_ids}, role="backing"
        )
        return splits.split_transaction(
            session,
            tx_id=exact,
            lines=[
                splits.LineInput(
                    target=line.category,
                    amount=line.amount,
                    memo=line.memo,
                    backing_ids=tuple(backing.get(row, row) for row in line.backing_ids),
                    backing_supplied="backing_ids" in line.model_fields_set,
                    takes_difference=bool(line.takes_difference),
                    tags=tuple(t.id for t in tags.resolve(session, line.tags))
                    if line.tags is not None
                    else None,
                )
                for line in body.lines
            ],
            token=token,
            dry_run=body.dry_run,
        )

    try:
        result = transaction_identity.write(session, tx_id, split)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if body.dry_run:
        session.rollback()
        result["lines"] = [
            _line_state(line) for line in _tagged_lines(session, result.get("lines", []))
        ]
    else:
        session.commit()
        # The lines as GET shows them (unbacked, merge, automatic backing).
        head = session.get(Transaction, uuid.UUID(str(result["transaction_id"])))
        if head is not None and head.split_account_id is not None:
            result["lines"] = _split_lines(session, head)
        else:
            result["lines"] = _tagged_lines(session, result.get("lines", []))
    return SplitResult(**result)


def _line_state(line: dict[str, Any]) -> dict[str, Any]:
    """A planned line's ``unbacked`` flag (a dry run writes nothing to read back)."""
    if line.get("kind") != "account" or "unbacked" in line:
        return line
    return {
        **line,
        "unbacked": not line.get("backing_ids") and line.get("merge_kind") is None,
    }


@router.delete("/{tx_id}/split")
def unsplit_transaction(
    tx_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    category: Annotated[
        str | None,
        Query(description="the row's category afterwards; default the uncategorized placeholder"),
    ] = None,
    dry_run: Annotated[bool, Query()] = False,
) -> SplitResult:
    """Remove a split: the row goes back to one category (the uncategorized
    placeholder unless `category` names one) and every backing row comes
    back exactly as it was."""
    from purser import splits

    try:
        result = transaction_identity.write(
            session,
            tx_id,
            lambda exact: splits.remove_split(
                session, tx_id=exact, token=token, category_ref=category, dry_run=dry_run
            ),
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if dry_run:
        session.rollback()
    else:
        session.commit()
    return SplitResult(**result)


@router.get(
    "/{tx_id}/split/candidates",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("candidates[].description",),
                amount=("amount", "candidates[].amount"),
            )
        )
    ],
)
@live(LEDGER, SCHEDULES)
def split_backing_candidates(
    tx_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    account: Annotated[str, Query(description="the account line's account (path or id)")],
    amount: Annotated[
        Decimal | None,
        Query(description="the leg the line books on that account (its amount, negated)"),
    ] = None,
) -> BackingCandidates:
    """Bank transactions that could back an account line of this row's split: live
    single rows on that account within 7 days of the row, nearest amount
    then nearest date first; the rows already backing it come first."""
    from purser import splits

    try:
        tx_id = transaction_identity.resolve(session, tx_id)
        found = splits.backing_candidates(session, tx_id=tx_id, account_ref=account, amount=amount)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return BackingCandidates(**found)


class VoidIn(BaseModel):
    """An optional note on the void (decisions 174 and 427); an expected row
    (a schedule instance) is skipped and takes none."""

    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(default=None, max_length=500)
    dry_run: bool = Field(
        default=False, description="check the void and answer what it would do; write nothing"
    )


class VoidResult(TransactionDetail):
    """The row after the void: the zero row a posted void left (with `void`
    set), or the voided pending or expected row itself. On a dry run, the row
    as it is now."""

    voided_id: uuid.UUID | None = Field(
        description="the row that now stands for the voided one (the zero row of a posted "
        "void, the void row of a pending); null on a dry run"
    )
    void_id: uuid.UUID | None = Field(
        description="the void record restore undoes; null for an expected row and a dry run"
    )
    dry_run: bool = False


_VOID_EMITS = Emits(
    payee=True,
    description=(
        "description",
        "memo",
        "postings[].memo",
        "split.lines[].memo",
        "void.note",
        "merge.covers[].memo",
    ),
    amount=(
        "amount",
        "amount_source",
        "postings[].amount",
        "split.lines[].amount",
        "remainder_amount",
        "value_change",
        "balance_adjustment",
        "void.amount",
        "merge.covers[].amount",
    ),
    balance=("balance",),
)


@router.post("/{tx_id}/void", dependencies=[disclose(_VOID_EMITS)])
def void_transaction(
    tx_id: uuid.UUID, token: WriteToken, session: DbSession, body: VoidIn | None = None
) -> VoidResult:
    """Void a row so it no longer counts (decision 174).

    - **posted**: a correction to zero — the reversal plus a zero replacement
      (the VOID row). The original stays in the ledger and keeps its bank
      identity, so no sync, backfill or refetch brings it back. Refused
      (422, with what to do instead) on a transfer (unless a person, an
      agent or a schedule entered it and no bank transaction backs it: then both
      sides go to zero), a split, a recorded trade's cash, a row marked as a
      securities trade, a true-up, a
      starting balance, an asset value change, a corrected row (void the row
      that stands now), a row a match holds (reject or unmatch it first) and
      a closed account's row.
    - **pending**: voided; a match it held is released as before. A manual
      transaction still waiting for its bank transaction, on an account with a bank
      feed, is skipped like an expected entry instead and takes no note.
    - **expected**: skipped; the slot stays filled. No note.

    `note` is optional and is shown on the voided row and in its history.

    Undo with `POST /transactions/{id}/restore`."""
    from purser import voids

    payload = body or VoidIn()
    try:
        outcome = transaction_identity.write(
            session,
            tx_id,
            lambda exact: voids.void(
                session,
                tx_id=exact,
                token=token,
                note=payload.note,
                dry_run=payload.dry_run,
                addressed_as=tx_id,
            ),
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if payload.dry_run:
        session.rollback()
    else:
        session.commit()
    detail = _detail(
        session,
        outcome.voided_id or outcome.original_id,
        include_transfer_clearing=security.can_read(token.scopes),
    )
    return VoidResult(
        **detail.model_dump(),
        voided_id=outcome.voided_id,
        void_id=outcome.void_id,
        dry_run=outcome.dry_run,
    )


class RestoreResult(TransactionDetail):
    """The row that counts again after a restore."""

    restored_id: uuid.UUID = Field(description="the row that counts again")
    original_id: uuid.UUID | None = Field(description="the row the void had taken out")
    void_id: uuid.UUID = Field(description="the void record, now marked restored")


@router.post("/{tx_id}/restore", dependencies=[disclose(_VOID_EMITS)])
def restore_transaction(tx_id: uuid.UUID, token: WriteToken, session: DbSession) -> RestoreResult:
    """Undo a void (decision 174). `tx_id` is the VOID row, the row it took
    out, or the voided pending. A posted void is corrected back to the
    original's amount and category (one more correction); a voided pending
    comes back as a pending holding the bank's identity, so the next sync
    sees it open. 422 when the row is not voided or was already restored."""
    from purser import voids

    try:
        outcome = transaction_identity.write(
            session,
            tx_id,
            lambda exact: voids.restore(session, tx_id=exact, token=token),
            role="restore",
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    assert outcome.restored_id is not None
    detail = _detail(
        session, outcome.restored_id, include_transfer_clearing=security.can_read(token.scopes)
    )
    return RestoreResult(
        **detail.model_dump(),
        restored_id=outcome.restored_id,
        original_id=outcome.original_id,
        void_id=outcome.void_id,
    )


class AcceptAdjustmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str | None = Field(
        default=None,
        max_length=200,
        description="why the adjustment is right: kept on the audit record and shown in the "
        "row's history (GET /transactions/{id}/history) to every caller who may read the row",
    )


class AcceptAdjustmentOut(BaseModel):
    """A reconciliation adjustment's acceptance (decision 141)."""

    reconciliation_id: uuid.UUID
    account_id: uuid.UUID
    adjustment_tx_id: uuid.UUID = Field(description="the row the reconcile posted")
    accepted_at: datetime
    accepted_by: uuid.UUID | None = Field(description="the token that accepted it")
    created: bool = Field(
        description="true when this call recorded the acceptance; false when it was "
        "already accepted (the call is idempotent)"
    )


@router.post("/{tx_id}/accept-adjustment")
def accept_adjustment(
    tx_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    body: AcceptAdjustmentIn | None = None,
) -> AcceptAdjustmentOut:
    """Accept a reconciliation adjustment as it is, so it no longer needs
    review (decision 141). `tx_id` is the adjustment a reconcile posted, or
    the row a correction of it left. Idempotent: an accepted adjustment
    answers `created: false`. Audited `reconciliation.adjustment_accepted`
    with the optional `note`. To explain the difference instead, recategorize
    or split the row (PATCH / PUT .../split). 404 for an unknown row; 422 for
    a row that is no reconciliation adjustment (an asset's value change
    included: it never needs review)."""
    from purser import reconciliation

    try:
        tx_id = transaction_identity.resolve(session, tx_id)
        accepted = reconciliation.accept_adjustment(
            session, tx_id=tx_id, token=token, note=body.note if body else None
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return AcceptAdjustmentOut(
        reconciliation_id=accepted.reconciliation_id,
        account_id=accepted.account_id,
        adjustment_tx_id=accepted.adjustment_tx_id,
        accepted_at=accepted.accepted_at,
        accepted_by=accepted.accepted_by,
        created=accepted.created,
    )


class ClearedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cleared: bool = Field(description="true marks the side cleared; false takes the mark away")
    account: str | None = Field(
        default=None,
        description="The side (account id or path). Omitted: the side the register row shows "
        "across accounts (the row's account, a split's own account, a transfer's outflow).",
    )


@router.put("/{tx_id}/cleared")
def set_cleared(
    tx_id: uuid.UUID, body: ClearedIn, token: WriteToken, session: DbSession
) -> TransactionDetail:
    """Mark a transaction's side cleared, or take the mark away (decision
    392): the bank's balance has it though no bank transaction does. It shows a
    check, like the bank's, dated the day it was marked. Any row the
    account's Not cleared view lists can be marked (decision 457): a manual
    transaction, a transfer's side and a split's account line waiting for
    their bank transactions included. A recorded waiting transfer side on an investment
    account can also be marked. A marked side leaves the transfer clearing label.
    It still waits for its bank transaction for matching, and once the two match the
    money counts once. On an account no
    bank feeds nothing waits, and the mark is the only evidence (decision
    461). A transfer still `expected` is entered (`pending`) first, and a row
    a file left uncleared is posted. 422 for one the bank lists as pending,
    posted by hand or not (it clears when the bank posts it), and for a side
    with no clearing mark. Unmarking is always allowed. Idempotent; audited
    `transaction.mark_cleared` / `transaction.unmark_cleared`. A reconcile
    marks the rows its statement covered or the caller chose (decisions 393
    and 457)."""
    from purser import clearing

    try:
        exact = transaction_identity.resolve(session, tx_id)
        account_id = clearing.set_mark(
            session,
            tx_id=exact,
            account_id=ledger.resolve_account(session, body.account).id if body.account else None,
            cleared=body.cleared,
            token=token,
            today=clock.ledger_today(),
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(
        session, exact, account_id, include_transfer_clearing=security.can_read(token.scopes)
    )


class MemoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memo: str | None = Field(
        max_length=500,
        description="The person's own note on the row (Memo, decision 413), at most 500 "
        "characters; null or empty removes it.",
    )


@router.put("/{tx_id}/memo")
def set_memo(
    tx_id: uuid.UUID, body: MemoIn, token: WriteToken, session: DbSession
) -> TransactionDetail:
    """Set, change or remove the memo of a live row (decision 413): the
    person's own note, the register's second line. Any status, either side
    of a transfer, a split. An annotation: on a posted row it writes no
    correction, and it stays with the row through corrections and the bank's
    posted copy of a pending row. A call that changes nothing writes nothing;
    a change is audited `transaction.memo`."""
    try:
        exact = transaction_identity.resolve(session, tx_id)
        memos.set_memo(
            session,
            tx=ledger.get_transaction(session, exact),
            memo=body.memo,
            token_id=token.id,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(session, exact, include_transfer_clearing=security.can_read(token.scopes))


class TagsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tags: list[str] = Field(
        description="every tag the transaction itself has from now on; an empty list removes "
        f"them. {TAG_REFS_HELP}"
    )


@router.put(
    "/{tx_id}/tags",
    response_model=TransactionDetail,
    responses={204: {"description": "Tag change saved by a write-only token."}},
)
def set_tags(
    tx_id: uuid.UUID, body: TagsIn, token: WriteToken, session: DbSession
) -> TransactionDetail | Response:
    """Set the tags of a live row (decision 510), whatever its status: an
    annotation, so a posted row gets no correction. A split's lines keep
    their own tags (`PUT /transactions/{id}/split` sets those). A call that
    changes nothing writes nothing; a change is audited `transaction.tags`."""
    try:
        exact = transaction_identity.resolve(session, tx_id)
        tags.set_tags(
            session,
            tx=ledger.get_transaction(session, exact),
            tags=tags.resolve(session, body.tags),
            token_id=token.id,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if not security.can_read(token.scopes):
        return Response(status_code=204)
    return _detail(session, exact)


@router.post("/{tx_id}/reset-instance")
def reset_instance(tx_id: uuid.UUID, token: WriteToken, session: DbSession) -> TransactionDetail:
    """Hand a schedule instance back to its rule: unpinned, with the rule's
    date (its slot), name, payee and current estimate — both legs of a
    transfer. When the rule no longer produces the slot, or estimates
    nothing, the instance is voided and its slot released instead. Live
    instances of active schedules only."""
    from purser import schedules

    try:
        tx = transaction_identity.write(
            session,
            tx_id,
            lambda exact: schedules.reset_instance(session, tx_id=exact, token=token),
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(session, tx.id, include_transfer_clearing=security.can_read(token.scopes))
