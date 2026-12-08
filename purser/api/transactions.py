"""Transactions API — flat outside, double-entry inside (DESIGN §3.3)."""

import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import audit, balances, ledger, splits
from purser import history as history_service
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.api.posting_accounts import PostingAccountsQuery
from purser.core import ledger as core
from purser.db import DbSession
from purser.decimals import PlainDecimal
from purser.logging import get_logger
from purser.models import Posting, Transaction

# Why a row needs review (decision 141); review.REASONS.
ReviewReason = Literal["uncategorized", "reconciliation_adjustment"]

log = get_logger(__name__)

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


VoidReason = Literal["duplicate", "information_only", "other"]


class VoidOut(BaseModel):
    """A live void (decision 174): set on the zero row a posted void left
    (the register's VOID row) and on the row it took out of the books."""

    void_id: uuid.UUID
    original_id: uuid.UUID | None = Field(
        description="the row the void took out of the books (its amount still stands there, "
        "netted to zero by the reversal); null only after a purge"
    )
    reason: VoidReason | None = Field(description="null only on a voided pending given none")
    duplicate_of: uuid.UUID | None = Field(
        default=None, description="reason duplicate: the live row this one repeated"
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
            reason=info.reason,
            duplicate_of=info.duplicate_of,
            note=info.note,
            amount=info.amount,
            prior_status=info.prior_status,
            at=info.at,
            by=info.by,
        )


class MergeCoverOut(BaseModel):
    """One split entry a merge's record covers (#1042)."""

    transaction_id: uuid.UUID | None = Field(description="the split, as it stands now")
    date: date_type | None
    payee: str | None = None
    line: int
    amount: PlainDecimal = Field(description="the leg the line books on the record's account")
    memo: str | None = None


class MergeRecordOut(BaseModel):
    """Set on a bank row that is the record of a merge (#1042, decision
    185): the split entries it settles, which the account's register no
    longer lists. `DELETE /merges/{merge_id}` undoes it."""

    merge_id: uuid.UUID
    automatic: bool = Field(description="settled at import as a certain one-to-one match")
    covers: list[MergeCoverOut]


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
        description="an account line no bank row settles yet: a split entry, counted on its "
        "account until that account's own row settles it (#1042), as the detail's split "
        "line says (#1114); false on a category line",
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
    description: str | None
    status: str
    origin: str
    amount: PlainDecimal | None = Field(
        description="With an explicit real account, the signed sum of the row's postings "
        "to that account. Zero means the postings net to zero. Null means no flat amount "
        "is available."
    )
    # Stored running balance AFTER this row from the perspective account's
    # register (decision 37); filled only for perspective queries, and only
    # for chain-head pending|posted rows — None otherwise.
    balance: PlainDecimal | None = None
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
    split_unbacked: bool = Field(
        default=False,
        description="A split a person or an agent made has an [Account] line on a "
        "bank-connected account that no bank row backs, more than 7 days after its date "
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
        description="An open 'split like last time?' card for this bank row (a split "
        "suggestion, not snoozed; #1080): GET /suggestions/{id} reads it and "
        "POST /suggestions/{id}/decide decides it. Filled by the list; null elsewhere.",
    )
    merge: MergeRecordOut | None = Field(
        default=None,
        description="Set on a bank row that settles split entries (a merge's record, #1042): "
        "what it covers. Its category is the merge; DELETE /merges/{merge_id} undoes it.",
    )
    split_entry: str | None = Field(
        default=None,
        description="Seen from an account a split's [Account] line books to (#1042): waiting "
        "(for that account's own bank row), kept (the feed will not send it), "
        "covered_by_starting_balance (dated before the account's starting balance, which "
        "counts it), before_feed, no_feed or imported. Filled by the "
        "register list; null elsewhere.",
    )
    unmatched: Literal["hand_entry", "transfer_side", "split_entry"] | None = Field(
        default=None,
        description="Why the row is still waiting for the bank's row (decision 225; the rows "
        "status=unmatched selects): hand_entry, an entry a person or an agent made, dated on "
        "or before today, that the bank's row has not settled; transfer_side, a pending "
        "transfer a person or an agent made whose side on a bank-fed account no bank row "
        "backs yet; split_entry, a split whose [Account] line on a bank-fed account waits for "
        "that account's own row. With `account` naming a real account, the waiting side or "
        "line is on that account. Filled by the list (GET /transactions); null elsewhere and "
        "on every other row.",
    )
    has_linked_originals: bool = False  # voided bank rows hang off this row (unlink-able)
    transfer_editable: bool = Field(
        default=False,
        description="A transfer a person or an agent made by hand that no bank row backs on "
        "either side (decision 230): expected, pending or posted, two real legs, no linked "
        "bank rows and not a bank row converted to a transfer. Its amount, date, payee and "
        "description are edited from either account and both legs move together: PATCH "
        "/transactions/{id} while it is expected or pending (`account` names the side an "
        "amount is for), POST /transactions/{id}/edit-preview then /edit-apply once it is "
        "posted. false on every other row. Filled by the list and the detail.",
    )
    # 'rule' | 'deterministic' | 'ai' | 'hand_entry' (a settled hand entry gave it,
    # decision 177) | 'person' (a person's choice on the pending row it posted
    # from, #824 round 3) | 'schedule' (a settled schedule occurrence gave it,
    # decision 189) | 'match_undone' (an undone match gave back a category no
    # writer recorded a source for) — filled only with ?with_category_provenance=true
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
            "why the row needs review, null when it does not: uncategorized (a bank-sync "
            "row with no category, or a split line with none; clears when it is "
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
        split_card_id: uuid.UUID | None = None,
        merge: dict[str, Any] | None = None,
        split_entry: str | None = None,
        unmatched: str | None = None,
        transfer_editable: bool = False,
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
            outgoing = min(real, key=lambda p: p.amount)
            amount = abs(outgoing.amount)
            account_path = outgoing.account.path
            incoming = max(real, key=lambda p: p.amount)
            transfer_account_path = incoming.account.path
        if len(virtual) == 1 and t.split_account_id is None:
            category_path = virtual[0].account.path
        remainder_amount = virtual[0].amount if shape is core.TransferShape.SPLIT else None
        return cls(
            id=t.id,
            date=t.date,
            payee=t.payee.name if t.payee else None,
            description=t.description,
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
            split_card_id=split_card_id,
            merge=MergeRecordOut(**merge) if merge is not None else None,
            split_entry=split_entry,
            unmatched=unmatched,
            # Unlink undoes a transfer; a split's backing rows come back
            # through removing the split.
            has_linked_originals=has_linked_originals and is_transfer,
            transfer_editable=transfer_editable,
            category_source=category_source,
            needs_review=review_reason is not None,
            review_reason=review_reason,
            schedule_id=t.schedule_id,
            schedule_pinned=t.schedule_pinned_at is not None,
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
    account's bank rows merged into the split — may back."""

    target: str = Field(description="category path, or [account path] for an account line")
    kind: Literal["category", "account"]
    amount: PlainDecimal = Field(
        description="the line's share of the row's amount (flat-form sign)"
    )
    memo: str | None = None
    backing_ids: list[uuid.UUID] = Field(
        default_factory=list, description="bank rows backing an account line's leg"
    )
    unbacked: bool = Field(
        default=False,
        description="an account line no bank row settles yet: a split entry, counted on its "
        "account until that account's own row settles it (#1042)",
    )
    merge_id: uuid.UUID | None = Field(
        default=None,
        description="the merge that settles (or keeps) this account line (#1042); "
        "DELETE /merges/{merge_id} undoes it",
    )
    merge_kind: Literal["feed_rows", "kept"] | None = None
    backed_automatically: "BackedAutomaticallyOut | None" = Field(
        default=None,
        description="set when the rows backing this line were attached automatically at "
        "import (an exact, unique match): when, and the suggestion whose Undo "
        "(POST /suggestions/{id}/undo) detaches them",
    )
    suggestion_id: uuid.UUID | None = Field(
        default=None,
        description="an open split_backing suggestion waiting for this line: a row that may "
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
    postings: list[PostingOut]
    content_hash: str | None
    source_fetch_id: uuid.UUID | None
    superseded_by: uuid.UUID | None
    reverses_id: uuid.UUID | None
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
        review_reason: str | None = None,
        split_lines: list[dict[str, Any]] | None = None,
        securities_trade_locked: bool | None = None,
        balance_adjustment: bool = False,
        void: Any = None,
        merge: dict[str, Any] | None = None,
        transfer_editable: bool = False,
    ) -> "TransactionDetail":
        base = TransactionOut.from_model(
            t,
            has_linked_originals=has_linked_originals,
            transfer_editable=transfer_editable,
            review_reason=review_reason,
            securities_trade_locked=securities_trade_locked,
            balance_adjustment=balance_adjustment,
            void=void,
            merge=merge,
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
            postings=[PostingOut.from_model(p, with_path=True) for p in t.postings],
            content_hash=t.content_hash,
            source_fetch_id=t.source_fetch_id,
            superseded_by=t.superseded_by,
            reverses_id=t.reverses_id,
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


def _saved(session: Session, tx_id: uuid.UUID) -> SavedTransactionDetail:
    """``_detail`` plus the row's transfer candidates (decision 242)."""
    from purser import transfers

    detail = _detail(session, tx_id)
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

    account: str = Field(description="account id or ltree path")
    category: str = Field(description="category id or ltree path, e.g. expenses.dining")
    amount: PlainDecimal = Field(decimal_places=4, max_digits=20)
    date: date_type
    payee: str | None = None
    description: str | None = None
    status: Literal["expected", "pending", "posted"] = "pending"


class TransferCreate(BaseModel):
    from_account: str
    to_account: str
    amount: PlainDecimal = Field(gt=0, decimal_places=4, max_digits=20)
    date: date_type
    payee: str | None = None
    description: str | None = None
    status: Literal["expected", "pending", "posted"] = Field(
        default="pending",
        description=(
            "expected: a transfer entered ahead of the bank, outside the balances until the "
            "matching engine settles it against the bank's row (§5)"
        ),
    )


class TransactionUpdate(BaseModel):
    date: date_type | None = None
    amount: PlainDecimal | None = Field(default=None, decimal_places=4, max_digits=20)
    category: str | None = Field(
        default=None,
        description=(
            "category id or ltree path; '[account]' converts the row to a "
            "transfer to that account (DESIGN §3.3)"
        ),
    )
    payee: str | None = None
    description: str | None = None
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


class SearchPage(BaseModel):
    items: list[TransactionOut]
    total: int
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


def _handle(exc: ledger.LedgerError) -> HTTPException:
    code = status.HTTP_404_NOT_FOUND if isinstance(exc, ledger.NotFoundError) else 422
    return HTTPException(code, str(exc))


def _detail(session: Session, tx_id: uuid.UUID) -> TransactionDetail:
    from purser import review as review_service
    from purser import transfers, voids

    tx = ledger.get_transaction(session, tx_id)
    locked, adjusted = _trade_flags(session, [tx])
    return TransactionDetail.from_model_detail(
        tx,
        has_linked_originals=transfers.has_linked_originals(session, tx.id),
        review_reason=review_service.review_reasons(session, [tx.id]).get(tx.id),
        split_lines=_split_lines(session, tx) if tx.split_account_id else None,
        securities_trade_locked=tx.id in locked,
        balance_adjustment=tx.id in adjusted,
        void=voids.describe(session, [tx.id]).get(tx.id),
        merge=_merge_fields(session, [tx], None)[0].get(tx.id),
        transfer_editable=tx.id in transfers.hand_made_unbacked(session, [tx]),
    )


def _merge_fields(
    session: Session, rows: list[Transaction], perspective_account_id: uuid.UUID | None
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
        cover = None
        for t in rows:
            if t.split_account_id is None or t.split_account_id == perspective_account_id:
                continue
            for entry in merges.split_entries(session, t):
                if entry.account.id != perspective_account_id or entry.settled:
                    continue
                if cover is None:
                    cover = merges.coverage(session, entry.account)
                states[t.id] = merges.entry_state(entry, cover)
                break
    return records, states


def _split_briefs(
    session: Session, rows: list[Transaction]
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """A page's splits -> their lines, largest first (#1080): each leg but
    the split account's own, as a category path or ``[account path]``, in
    the row's sign. A settled line's leg sits on ``equity.split_clearing``
    and is named by the account its merge settles, as the detail names it.

    An account line is ``unbacked`` (#1114) as the detail's line is
    (``_split_lines``): no live merge holds it (settled or kept) and no bank
    row backs it the old way. The merges are read in one pass for the page;
    the rare split a bank row still backs the old way (``superseded_by``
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
        lines: list[tuple[str, Decimal, bool]] = []
        for p in postings:
            account = held[p.id][0] if p.id in held else p.account
            amount = -Decimal(p.amount)
            if account.is_virtual:
                lines.append((str(account.path), amount, False))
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
            lines.append((target, amount, unbacked))
        lines.sort(key=lambda line: (-abs(line[1]), line[0]))
        out[tx_id] = [
            {"target": target, "amount": amount, "unbacked": unbacked}
            for target, amount, unbacked in lines
        ]
    return out


def _open_split_cards(session: Session, rows: list[Transaction]) -> dict[uuid.UUID, uuid.UUID]:
    """A page's bank rows -> the open, unsnoozed "split like last time?"
    card for each (#1080): one query for the page. A card names its row by
    the first row of the row's correction chain (its fingerprint)."""
    from sqlalchemy import or_

    from purser import clock
    from purser import lineage as bank_lineage
    from purser import suggestions as suggestions_service
    from purser.models import Suggestion

    flat = [
        t.id for t in rows if t.split_account_id is None and t.status == core.Status.POSTED.value
    ]
    if not flat:
        return {}
    roots = bank_lineage.correction_roots(session, flat)
    by_fingerprint = {
        suggestions_service.split_fingerprint(root): row_id for row_id, root in roots.items()
    }
    found = session.execute(
        select(Suggestion.fingerprint, Suggestion.id).where(
            Suggestion.kind == suggestions_service.KIND_SPLIT,
            Suggestion.status == suggestions_service.STATUS_OPEN,
            Suggestion.fingerprint.in_(by_fingerprint),
            or_(
                Suggestion.snooze_until.is_(None),
                Suggestion.snooze_until <= clock.ledger_today(),
            ),
        )
    ).all()
    return {by_fingerprint[fingerprint]: card_id for fingerprint, card_id in found}


def _split_lines(session: Session, tx: Transaction) -> list[dict[str, Any]]:
    """The split's lines with each account line's state (decision 180):
    unbacked, attached automatically, or waited on by an open card."""
    from purser import split_backing

    states = split_backing.line_states(session, tx)
    out = []
    for line in splits.describe_lines(session, tx):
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
    """Create from the flat form, with the requested status (#436). The
    answer lists the row's transfer candidates (`transfer_candidates`,
    decision 242)."""
    try:
        tx = ledger.create_flat_transaction(
            session,
            account_ref=body.account,
            category_ref=body.category,
            amount=body.amount,
            date=body.date,
            payee_name=body.payee,
            description=body.description,
            requested_status=core.Status(body.status),
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _saved(session, tx.id)


@router.post("/transfer", status_code=status.HTTP_201_CREATED)
def create_transfer(
    body: TransferCreate, token: WriteToken, session: DbSession
) -> TransactionDetail:
    """One transaction, two real-account postings — never two mirrored rows."""
    try:
        tx = ledger.create_transfer(
            session,
            from_account_ref=body.from_account,
            to_account_ref=body.to_account,
            amount=body.amount,
            date=body.date,
            payee_name=body.payee,
            description=body.description,
            requested_status=core.Status(body.status),
            token=token,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(session, tx.id)


@router.get(
    "",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=(
                    "items[].description",
                    "items[].void.note",
                    "items[].merge.covers[].memo",
                    "did_you_mean",
                ),
                amount=(
                    "items[].amount",
                    "items[].remainder_amount",
                    "items[].value_change",
                    "items[].balance_adjustment",
                    "items[].void.amount",
                    "items[].merge.covers[].amount",
                    "items[].split_brief[].amount",
                ),
                balance=("items[].balance",),
            )
        )
    ],
)
def search_transactions(
    request: Request,
    token: ReadToken,
    session: DbSession,
    posting_accounts: PostingAccountsQuery,
    account: Annotated[str | None, Query()] = None,
    category: Annotated[
        str | None, Query(description="category subtree, e.g. expenses.dining")
    ] = None,
    payee: Annotated[str | None, Query()] = None,
    q: Annotated[
        str | None,
        Query(
            description=(
                "search: words all found in payee, description or memo "
                '("a phrase", -word excludes, word~ allows one typo; payee:, desc:, memo: '
                "scope one; "
                "payee:py_... is that payee), plus account:, category:, "
                "amount:>100 (magnitude; is:debit or is:credit for direction), "
                "amount:10..20, date:2026-10, date:2026-01..2026-03, "
                "status:pending,posted, is:needs-review (-is:needs-review: every other row). "
                "A malformed clause is a 422."
            )
        ),
    ] = None,
    start: Annotated[date_type | None, Query()] = None,
    end: Annotated[date_type | None, Query()] = None,
    status_in: Annotated[
        list[str] | None,
        Query(
            alias="status",
            description=(
                "statuses to return (default pending and posted): pending, posted, expected, "
                "void, and three values that are views, not stored statuses. hand_entered: "
                "the open expected rows no schedule made that a person or an agent entered "
                "(origin human or agent), waiting for the bank's row to match them (a manual "
                "import's uncleared rows are not among them). unmatched: actual entries "
                "still waiting for the bank's row (each row's `unmatched` says which): hand "
                "entries dated today or earlier, pending transfers a person or an agent made "
                "whose side on a bank-fed account no bank row backs yet, and splits with an "
                "[Account] line still waiting for that account's row; with `account` naming "
                "a real account, the waiting side or line is on that account. upcoming: "
                "plans, every open expected row that is not an actual hand entry (schedule "
                "occurrences, a file import's uncleared rows, hand entries dated after "
                "today). status=pending&status=posted&status=unmatched is the register's "
                "All activity, status=unmatched its Unmatched view and status=upcoming its "
                "Upcoming view. expected already includes every expected row."
            ),
        ),
    ] = None,
    include_collapsed: Annotated[bool, Query()] = False,
    include_voided: Annotated[
        bool,
        Query(
            description="also list the zero rows voids left (the register's VOID rows, "
            "decision 174); hidden by default because they move nothing"
        ),
    ] = False,
    with_category_provenance: Annotated[
        bool, Query(description="fill category_source from the audit trail (register badges)")
    ] = False,
    needs_review: Annotated[
        bool | None,
        Query(
            description="true = the rows that need review (decision 141: a bank-sync row "
            "with no category, an unaccepted reconciliation adjustment); false = every "
            "other row"
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    # SQL OFFSET is a bigint: a larger value is a 422, not a 500 (#940).
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
) -> SearchPage:
    perspective_account_id: uuid.UUID | None = None
    if account is not None:
        try:
            perspective = ledger.resolve_account(session, account)
        except ledger.LedgerError as exc:
            raise _handle(exc) from exc
        # Categories are virtual and have no running-balance rows by
        # construction (DESIGN §3.5), so a category perspective yields a
        # blank Balance column either way — skip the lookup rather than
        # issue a query that can only come back empty.
        perspective_account_id = None if perspective.is_virtual else perspective.id
    try:
        rows, total = ledger.search_transactions(
            session,
            account_ref=account,
            category_subtree=category,
            payee=payee,
            q=q,
            start=start,
            end=end,
            statuses=status_in,
            include_collapsed=include_collapsed,
            needs_review=needs_review,
            include_voided=include_voided,
            posting_accounts=posting_accounts,
            limit=limit,
            offset=offset,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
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
                    Transaction.superseded_by.in_([t.id for t in rows]),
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
    if with_category_provenance and rows:
        # One grouped audit read. Pending in-place categorizations audit the
        # row itself; posted corrections audit the ORIGINAL and name the
        # replacement — the register shows chain heads, so match both.
        from sqlalchemy import or_

        from purser.models import AuditLog

        ids = [t.id for t in rows]
        id_strs = [str(i) for i in ids]
        entries = session.execute(
            select(AuditLog)
            .where(
                AuditLog.action.in_(("transaction.categorize", "transaction.update")),
                or_(
                    AuditLog.entity_id.in_(ids),
                    # before_after is encrypted (#137); the replacement id lives
                    # in its own plaintext column now.
                    AuditLog.replacement_id.in_(ids),
                ),
            )
            # Latest wins; two rows one transaction wrote share ``at``.
            .order_by(*audit.oldest_first())
        ).scalars()
        for entry in entries:
            after = (entry.before_after or {}).get("after") or {}
            source = after.get("source")
            if not source:
                continue
            target = after.get("replacement_id") or (
                str(entry.entity_id) if entry.entity_id else None
            )
            if target in id_strs:
                provenance[target] = source
    locked, adjusted = _trade_flags(session, rows)
    from purser import voids

    void_info = voids.describe(session, [t.id for t in rows])
    from purser import split_backing

    waiting = split_backing.unbacked_waiting(session, rows)
    records, entry_states = _merge_fields(session, rows, perspective_account_id)
    briefs = _split_briefs(session, rows)
    split_cards = _open_split_cards(session, rows)
    # Why each of the page's rows is unmatched, by the filter's own tests.
    waiting_for_bank = ledger.unmatched_kinds(session, rows, perspective_account_id)
    suggestion = None
    disclosure = getattr(request.state, "disclosure", None)
    withheld = disclosure.requested if disclosure is not None else frozenset()
    if q and total == 0 and not withheld & {"payee", "description"}:
        # A word from the ledger's own text: never offered to a caller that
        # withholds payees or descriptions.
        suggestion = ledger.did_you_mean(session, q)
    return SearchPage(
        items=[
            TransactionOut.from_model(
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
                split_card_id=split_cards.get(t.id),
                merge=records.get(t.id),
                split_entry=entry_states.get(t.id),
                unmatched=waiting_for_bank.get(t.id),
                transfer_editable=t.id in editable,
            )
            for t in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
        did_you_mean=suggestion,
    )


# NOTE: these literal paths MUST be declared before /{tx_id} below.
# FastAPI matches routes in registration order, so /transactions/review-batch
# declared after it is swallowed by the parameterized route and 422s trying
# to parse "review-batch" as a UUID.
class ReviewAccountSummary(BaseModel):
    account_id: uuid.UUID
    path: str
    name: str
    total: int = Field(description="rows on this account that need review")
    uncategorized: int = Field(description="of them, bank-sync rows with no category")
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
    total: int = Field(description="rows that need review, each counted once")
    uncategorized: int = Field(description="of them, bank-sync rows with no category")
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
def review_summary(token: ReadToken, session: DbSession) -> ReviewSummary:
    """How many transactions need review, by reason (decision 141: a
    bank-sync row with no category, a reconciliation adjustment nobody has
    explained or accepted), and on which accounts. Transfers count once
    globally but appear on both accounts; per-account totals must not be
    summed."""
    from purser import review as review_service

    return ReviewSummary(**review_service.summary(session))


class ReviewBatchRow(BaseModel):
    id: uuid.UUID
    date: date_type
    account: str | None
    payee: str | None
    description: str | None
    amount: PlainDecimal | None = Field(description="the account leg (negative = money out)")
    status: str
    reason: ReviewReason
    category: str | None = Field(description="the category path; null for a split")


class ReviewBatch(BaseModel):
    total: int = Field(
        description="rows that need review (on the account and for the reason, when given)"
    )
    rows: list[ReviewBatchRow]
    remaining: int = Field(description="rows after this page")


@router.get(
    "/review-batch",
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
) -> ReviewBatch:
    """The rows that need review, newest first, with their reason and what it
    takes to fix them — the same payload as the MCP tool `review_batch`, from
    one service function. `reason` keeps one reason's rows and `offset` pages
    on (`remaining` counts the rows after this page)."""
    from purser import review as review_service

    try:
        return ReviewBatch(
            **review_service.batch(
                session, limit=limit, account_ref=account, reason=reason, offset=offset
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
        "already has it · refused: not changed (`reason`)"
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
    others. A `[account]` transfer target, a split, a transfer, a row on a
    closed account and a row that is not the current one are refused.
    Every row it names stays locked until the call ends, changed or not:
    a bank sync that meets one can deadlock with it, and the 409 that
    ends it is safe to retry. A retry after a lost answer refuses the posted rows the first
    call changed ("a later row replaced this one"). `batch_id` ties the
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
def selection(
    token: ReadToken,
    session: DbSession,
    ids: Annotated[list[uuid.UUID], Query(alias="id", max_length=SELECTION_MAX)],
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
        return [_detail(session, tx_id) for tx_id in dict.fromkeys(ids)]
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


@router.get(
    "/{tx_id}",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=(
                    "description",
                    "postings[].memo",
                    "split.lines[].memo",
                    "void.note",
                    "merge.covers[].memo",
                ),
                amount=(
                    "amount",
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
        )
    ],
)
def get_transaction(tx_id: uuid.UUID, token: ReadToken, session: DbSession) -> TransactionDetail:
    try:
        return _detail(session, tx_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc


@router.get(
    "/{transaction_id}/history",
    # A change's detail quotes payees, descriptions and amounts ("Amount
    # -62.00 -> -64.18"): rendered withhold-aware by the service, which names
    # what it left out; payee names and narrative are scrubbed by value too.
    dependencies=[disclose(history_service.HISTORY_EMITS)],
)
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


@router.patch("/{tx_id}")
def update_transaction(
    tx_id: uuid.UUID, body: TransactionUpdate, token: WriteToken, session: DbSession
) -> SavedTransactionDetail:
    """pending/expected edit in place; posted becomes an atomic
    reversal + replacement pair. category='[account]'
    converts the row to a transfer; a plain category on a transfer converts
    it back (send `account` = the side that keeps the row). An amount on an
    expected/pending transfer is the leg of `account` (a schedule instance
    defaults to its schedule's account) and moves both legs, never the
    direction; a posted or bank-linked transfer is refused with how to
    correct it. securities_trade=true marks a feed-holdings brokerage row a
    securities trade and proposes a rule for rows like it in the inbox
    (`suggestion_id`). The answer lists the row's transfer candidates
    (`transfer_candidates`, decision 242)."""
    from purser import suggestions

    try:
        tx = ledger.update_transaction(
            session,
            tx_id=tx_id,
            token=token,
            date=body.date,
            amount=body.amount,
            category_ref=body.category,
            payee_name=body.payee,
            description=body.description,
            account_ref=body.account,
            securities_trade=body.securities_trade,
        )
        proposed = (
            suggestions.propose_trade_rule(session, tx=tx, token=token)
            if body.securities_trade
            else None
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    detail = _saved(session, tx.id)
    detail.suggestion_id = proposed.id if proposed is not None else None
    return detail


@router.post("/{tx_id}/post")
def post_transaction(tx_id: uuid.UUID, token: WriteToken, session: DbSession) -> TransactionDetail:
    try:
        tx = ledger.transition_status(
            session, tx_id=tx_id, new_status=core.Status.POSTED, token=token
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(session, tx.id)


class UnlinkResult(BaseModel):
    transfer_id: uuid.UUID
    transfer_voided: bool
    resurrected_ids: list[uuid.UUID]


@router.post("/{tx_id}/unlink-transfer")
def unlink_transfer(tx_id: uuid.UUID, token: WriteToken, session: DbSession) -> UnlinkResult:
    """Undo a transfer merge/absorb: resurrect the voided bank rows (their
    content hashes move with them, so re-imports stay no-ops) and suppress
    the automatic relink paths."""
    from purser import transfers

    try:
        result = transfers.unlink_transfer(session, transfer_id=tx_id, token=token)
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
    backing_ids: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=splits.MAX_BACKING_ROWS,
        description="account line only: bank rows on that account whose amounts sum exactly to"
        " the line's leg (its amount, negated); they are merged into the split. At most"
        f" {splits.MAX_BACKING_ROWS} across the split's lines",
    )


class SplitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lines: list[SplitLineIn] = Field(min_length=2, max_length=splits.MAX_LINES)
    dry_run: bool = False


class SplitResult(BaseModel):
    """What a split write did (or, with `dry_run`, would do)."""

    transaction_id: uuid.UUID = Field(
        description="the split row now (a posted row's replacement; the same row when only "
        "backing changed)"
    )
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
    status: str = Field(description="pending | posted, or merged for a row backing this split")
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
    `backing_ids` merge that account's bank rows into the split, so nothing
    is counted twice; rows that backed it before and are not named again
    come back. A posted row becomes a reversal + replacement; a manual
    pending row changes in place; a bank pending is refused until it posts.
    A request whose lines equal the split's current lines and differ only in
    `backing_ids` attaches and detaches those rows without a correction pair
    (`replaces_id` null, the split keeps its id; decision 180); a detach is
    remembered, so the row is never attached again automatically.
    `dry_run` validates and writes nothing."""
    from purser import splits

    try:
        result = splits.split_transaction(
            session,
            tx_id=tx_id,
            lines=[
                splits.LineInput(
                    target=line.category,
                    amount=line.amount,
                    memo=line.memo,
                    backing_ids=tuple(line.backing_ids),
                    backing_supplied="backing_ids" in line.model_fields_set,
                )
                for line in body.lines
            ],
            token=token,
            dry_run=body.dry_run,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if body.dry_run:
        session.rollback()
        result["lines"] = [_line_state(line) for line in result.get("lines", [])]
    else:
        session.commit()
        # The lines as GET shows them (unbacked, merge, automatic backing).
        head = session.get(Transaction, uuid.UUID(str(result["transaction_id"])))
        if head is not None and head.split_account_id is not None:
            result["lines"] = _split_lines(session, head)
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
        result = splits.unsplit_transaction(
            session, tx_id=tx_id, token=token, category_ref=category, dry_run=dry_run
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
    """Bank rows that could back an account line of this row's split: live
    single rows on that account within 7 days of the row, nearest amount
    then nearest date first; the rows already backing it come first."""
    from purser import splits

    try:
        found = splits.backing_candidates(session, tx_id=tx_id, account_ref=account, amount=amount)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return BackingCandidates(**found)


class VoidIn(BaseModel):
    """Why a row should not count (decision 174). Required on a posted row;
    optional on a pending one; an expected row (a schedule instance) takes
    no body and is skipped."""

    model_config = ConfigDict(extra="forbid")

    reason: VoidReason | None = Field(
        default=None,
        description="duplicate (with duplicate_of), information_only (a row the bank lists "
        "only for information, already counted in another row), or other (with a note)",
    )
    duplicate_of: uuid.UUID | None = Field(
        default=None,
        description="reason duplicate: the live row this one repeats (same account and "
        "amount, dated within 7 days)",
    )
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
        "postings[].memo",
        "split.lines[].memo",
        "void.note",
        "merge.covers[].memo",
    ),
    amount=(
        "amount",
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
      identity, so no sync, backfill or refetch brings it back. `reason` is
      required. Refused (422, with what to do instead) on a transfer, a
      split, a recorded trade's cash, a row marked as a securities trade, a
      true-up, a starting balance, an asset value change, a corrected row
      (void the row that stands now), a row a
      match settles (reject or unmatch it first) and a closed account's row.
    - **pending**: voided; a match it held is settled as before. The reason
      is optional.
    - **expected**: skipped; the slot stays filled. No body.

    Undo with `POST /transactions/{id}/restore`."""
    from purser import voids

    payload = body or VoidIn()
    try:
        outcome = voids.void(
            session,
            tx_id=tx_id,
            token=token,
            reason=payload.reason,
            duplicate_of=payload.duplicate_of,
            note=payload.note,
            dry_run=payload.dry_run,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if payload.dry_run:
        session.rollback()
    else:
        session.commit()
    detail = _detail(session, outcome.voided_id or outcome.original_id)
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
        outcome = voids.restore(session, tx_id=tx_id, token=token)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    assert outcome.restored_id is not None
    detail = _detail(session, outcome.restored_id)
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


@router.post("/{tx_id}/reset-instance")
def reset_instance(tx_id: uuid.UUID, token: WriteToken, session: DbSession) -> TransactionDetail:
    """Hand a schedule instance back to its rule: unpinned, with the rule's
    date (its slot), name, payee and current estimate — both legs of a
    transfer. When the rule no longer produces the slot, or estimates
    nothing, the instance is voided and its slot released instead. Live
    instances of active schedules only."""
    from purser import schedules

    try:
        tx = schedules.reset_instance(session, tx_id=tx_id, token=token)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return _detail(session, tx.id)
