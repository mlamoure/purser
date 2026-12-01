"""Shared request/response models for the manual-import endpoints (issue #138).

QIF (``/import/qif``) and CSV (``/import/csv``) return the identical preview and
result shapes — they ride one planner (``purser.qif_import``) — so the Pydantic
models live here and are reused by both routers. Modelling them (they were
``dict[str, Any]`` before) gives the frontend generated TypeScript types and
pins the DESIGN §7.2 counts contract in code.
"""

from datetime import date
from decimal import Decimal
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from purser import ledger, qif_import
from purser.core import import_overrides as core_overrides
from purser.core.rules import Direction, MatchMode


class AccountOptions(BaseModel):
    """Per-file-account import knobs. ``cutoff``: import only rows strictly older
    than this date (null = import everything). ``invert``: flip every amount."""

    cutoff: date | None = None
    invert: bool = False


def service_options(
    options: dict[str, AccountOptions],
) -> dict[str, qif_import.QifAccountOptions]:
    """Adapt the API option models to the service dataclass."""
    return {
        name: qif_import.QifAccountOptions(cutoff=opt.cutoff, invert=opt.invert)
        for name, opt in options.items()
    }


class OverridePayee(BaseModel):
    """How an override finds its payee: the rules engine's matching (decision
    46) on the file's payee. Case, accents and punctuation are ignored, and
    matches stop at word boundaries: `contains "ridge"` does not match
    "Bridge Toll", `prefix "star"` matches "Star Market" and not "Starlight"."""

    model_config = ConfigDict(extra="forbid")

    mode: MatchMode
    text: str = Field(min_length=1, max_length=200)


class CategoryOverride(BaseModel):
    """One entry of `category_overrides` (issue #812, decision 166): the rows,
    or the lines of a split row, with this payee go to `category` instead of
    the category the file gives them. The first entry in list order that
    matches a line decides it. Transfers and opening balances are never
    touched. A misspelled field is refused, never ignored: a condition
    dropped in silence would widen the match."""

    model_config = ConfigDict(extra="forbid")

    payee: OverridePayee
    file_account: str | None = Field(
        default=None,
        max_length=200,
        description="Only rows of this file account (the name `account_map` uses).",
    )
    direction: Direction | None = Field(
        default=None,
        description=(
            "Only money out (`debit`) or in (`credit`), by the sign of the row or, in a "
            "split row, of the line itself, after `invert`."
        ),
    )
    file_categories: list[str | None] | None = Field(
        default=None,
        description=(
            "Only lines the file has under one of these categories, spelled as the "
            "preview's `categories` lists them. Left out: every line the file has under a "
            "category. A `null` entry names the lines the file left without a category, "
            "which are otherwise never touched."
        ),
    )
    amount_exact: Decimal | None = Field(
        default=None,
        description=(
            "Only lines of exactly this amount: the line's own signed amount after "
            "`invert`, as `direction` reads it (money out is negative). Not with "
            "`amount_min` or `amount_max`."
        ),
    )
    amount_min: Decimal | None = Field(
        default=None,
        description="Only lines of at least this signed amount (-700.00 is below -500.00).",
    )
    amount_max: Decimal | None = Field(
        default=None, description="Only lines of at most this signed amount."
    )
    effective_from: date | None = Field(
        default=None, description="Only rows dated on or after this day."
    )
    effective_to: date | None = Field(
        default=None, description="Only rows dated on or before this day."
    )
    category: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "The Purser category path (give this or `balance_only`). One that does not "
            "exist is created like a "
            "`category_map` target (under `income` or `expenses`). Or `[File account]`, "
            "a file account's name in brackets (issue #855): a row or split line the file "
            "left without a transfer link becomes a transfer to that account, as if the "
            "file had linked it. It pairs with the other register's side of the same "
            "transfer (the opposite amount, dated up to `within_days` away, sent back the "
            "same way or linked by the file), books both sides when the other register "
            "holds none, and lands as a one-leg row when that account is left out. Lines "
            "the file already links are never touched."
        ),
    )
    within_days: int | None = Field(
        default=None,
        ge=0,
        le=core_overrides.MAX_WITHIN_DAYS,
        description=(
            "For a `[File account]` target only: how many days apart the other register's "
            "side may be dated and still pair (issue #893), nearest date first, then file "
            "order; each line pairs once at most. Left out: "
            f"{core_overrides.DEFAULT_WITHIN_DAYS}, the window the transfer auto-link pass "
            "uses. 0 pairs only sides of the same day."
        ),
    )
    balance_only: bool = Field(
        default=False,
        description=(
            "Instead of `category` (issue #983): the lines this entry decides go to the "
            "balance-adjustments category, `expenses.reconciliation_adjustments`, which is never "
            "counted as spending or income, as `balance_only_categories` sends a whole file "
            "category there. For a line the source offset with a balance adjustment (a "
            "duplicate deposit a reconcile plug cancels): sent there too, the pair nets to "
            "zero outside spending and income."
        ),
    )
    note: str | None = Field(
        default=None, max_length=500, description="Why; kept in the audit trail."
    )

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        if self.balance_only == (self.category is not None):
            raise ValueError("give category or balance_only: true, one of the two")
        return self


BALANCE_ONLY_DOC = (
    "File categories whose lines only set or correct an account's balance (issue #983): a "
    "loan's first balance or payoff, a reconcile plug, a cash plug, a value change, an "
    "account zeroed when it closed, as a register files them under a category such as "
    "`Adjustment`. Spelled as the preview's `categories` lists them. Their lines go to the "
    "balance-adjustments category, `expenses.reconciliation_adjustments`, where a reconcile "
    "posts its difference: never counted as spending or income, each line still a row on its "
    "date. An override that names a category still decides a line first. The preview's "
    "`balance_only` shows per account and year what leaves spending. A name may not also be "
    "in `category_map`."
)


def service_overrides(
    overrides: list[CategoryOverride] | None,
) -> list[core_overrides.Override]:
    """Adapt the request's overrides to the planner's, numbered from 0 in
    request order: the position is how the preview, the result and the audit
    trail name an override."""
    return [
        core_overrides.Override(
            index=index,
            mode=o.payee.mode,
            text=o.payee.text,
            category=(
                ledger.BALANCE_ADJUSTMENTS_PATH
                if o.balance_only or o.category is None
                else o.category.strip()
            ),
            balance_only=o.balance_only,
            file_account=o.file_account,
            direction=o.direction,
            file_categories=None if o.file_categories is None else frozenset(o.file_categories),
            note=o.note,
            amount_exact=o.amount_exact,
            amount_min=o.amount_min,
            amount_max=o.amount_max,
            effective_from=o.effective_from,
            effective_to=o.effective_to,
            within_days=o.within_days,
        )
        for index, o in enumerate(overrides or [])
    ]


class CategoryTally(BaseModel):
    """A count of category lines and their signed total (a decimal string). A
    flat row is one line; a split row has one per category line."""

    lines: int
    amount: str


class OverrideSource(CategoryTally):
    """The lines an override decided that the file has under `file_category`
    (`null`: lines the file left without a category)."""

    file_category: str | None


class OverrideReport(CategoryTally):
    """What one override decides in this request. `index` is its position in
    `category_overrides`, counting from 0. `rows`, `lines`, `amount` and
    `from_categories` count what this run writes; `already_imported` counts
    the matching rows an earlier import already holds, which are left exactly
    as they are (an override never rewrites a row, and never changes a row's
    identity, so it never imports one twice); `skipped_cutoff` counts the
    matching rows a cutoff leaves out.

    `left_out_by_amount` and `left_out_by_dates` count the lines of the file
    its payee, file account, direction and file categories take that its
    amount or its dates leave out (issue #892), whichever entry decides them
    instead, so a wrong range shows here. For a `[File account]` target
    (issue #893), of the lines it sends that this run writes: `paired_lines`
    joined the other register's side of the transfer, at most
    `most_days_apart` days away (`within_days`, the window it used);
    `unpaired_lines` found none within it and book the whole transfer alone,
    both sides, on `unpaired_dates` (the first 20, in date order). A line
    the other register also holds, unpaired, books the money twice: widen
    `within_days`, or send that side back too."""

    index: int
    category: str
    rows: int
    from_categories: list[OverrideSource]
    already_imported: int
    skipped_cutoff: int
    left_out_by_amount: int = 0
    left_out_by_dates: int = 0
    within_days: int | None = None
    paired_lines: int | None = None
    most_days_apart: int | None = None
    unpaired_lines: int | None = None
    unpaired_dates: list[str] | None = None


class CategoryMoved(CategoryTally):
    category: str


class UnmatchedOverride(BaseModel):
    """Why an override matched no line (issue #854), over the file's distinct
    payees as matching compares them (case, accents and punctuation
    ignored): `payees_matching_text` its text matches (its other conditions
    then left out every line), and how many start with or contain its text
    as plain characters. Payee text matches at word boundaries only, so a
    text that stops inside a word matches nothing; `hint` says which case
    this is. `left_out_by_amount` and `left_out_by_dates`: the lines its
    other conditions take that its amount or its dates leave out (issue
    #892). No payee is named."""

    index: int
    payees_matching_text: int
    payees_starting_with: int
    payees_containing: int
    left_out_by_amount: int = 0
    left_out_by_dates: int = 0
    hint: str


class CategorySummaryRow(BaseModel):
    """One file category among the lines this run writes (`null`: lines
    without one): `before` is all of them, `after` those that keep the file's
    category (through `category_map`, or its own name), `moved` where the
    overrides send the others, by Purser category path."""

    file_category: str | None
    before: CategoryTally
    after: CategoryTally
    moved: list[CategoryMoved]


class ImportCounts(BaseModel):
    """Per-file-account disposition of rows (DESIGN §7.2). The preview counts for
    a request equal the commit's per-account results for the same request.
    ``in_file`` is the sum of the other buckets, ``uncleared`` excepted;
    ``skipped_scheduled`` counts Quicken reminder rows (not history, never
    imported); ``skipped_investment`` counts QIF ``!Type:Invst`` records
    (investment actions, never bank rows; decision 84); ``promoted`` counts
    rows that posted an ``expected`` row an earlier import left, because the
    file now marks them cleared (per leg for a transfer); ``uncleared`` is the
    subset of the created rows that land ``expected`` because the file marks
    them uncleared (decision 60). ``split_transfers`` (QIF ``S[Account]``
    lines carved out of split rows as transfers) and ``split_remainders``
    (split rows whose lines left part of the amount unexplained, booked to
    the uncategorized placeholder) are sub-counts too (decision 87)."""

    in_file: int
    would_import: int
    skipped_dedup: int
    skipped_cutoff: int
    skipped_unmapped: int
    skipped_zero_amount: int
    skipped_scheduled: int
    skipped_investment: int
    transfers: int
    opening_balances: int
    one_leg_transfers: int
    promoted: int
    uncleared: int
    split_transfers: int
    split_remainders: int
    # An uncleared rule (the Quicken data-file import, issue #810): rows the
    # rule left out (a bucket, part of ``in_file``) and rows it landed posted
    # instead of expected (a sub-count). Zero without a rule.
    skipped_old_uncleared: int = 0
    old_uncleared_posted: int = 0
    # A transfer an earlier import booked one-legged, completed by this one
    # (#849): ``completed_transfers`` is a bucket, the legs whose one-leg row
    # becomes the transfer's leg (the other side's leg counts ``transfers``);
    # ``transfers_left_one_leg`` a sub-count of ``skipped_dedup``, the legs
    # not booked because the other side's one-leg row cannot be completed.
    completed_transfers: int = 0
    transfers_left_one_leg: int = 0


class BalanceOnlyRow(BaseModel):
    """What one balance-only file category carries in one year of one file
    account (issue #983): `lines` and `amount` (a decimal string, the lines'
    signed total) this run books to the balance-adjustments category, out of
    spending and income; `already_imported` those an earlier import holds,
    which stay under the category they were booked to (a content hash never
    changes): retire that import and import again to move them. Lines a
    cutoff leaves out are not counted. `file_category` null: lines the file
    left without a category, which only an override sends there."""

    file_account: str
    year: int
    file_category: str | None
    lines: int
    amount: str
    already_imported: CategoryTally


class BalanceOnlyLine(BaseModel):
    """One line the run books to the balance-adjustments category (or, in a
    pair, one without a category). No payee: the preview discloses none."""

    file_account: str
    date: str
    amount: str
    file_category: str | None


class BalanceOnlyPair(BaseModel):
    """Two lines on two accounts of opposite amounts dated `days_apart` days
    apart, at least one of them balance-only, the other balance-only or
    without a category: often a transfer between the two accounts the
    source never linked. Fix it at the source, or send the lines to each
    other's account with `[Account]` overrides, and neither is a balance
    adjustment."""

    days_apart: int
    out: BalanceOnlyLine
    in_: BalanceOnlyLine = Field(alias="in")

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)


class SignDiagnostic(BaseModel):
    """Sign diagnostic over non-transfer rows (raw amounts). Monetary fields are
    strings — money is never a float. ``suspect`` drives the invert pre-check."""

    positive: str
    negative: str
    net: str
    suspect: bool


class MappedAccount(BaseModel):
    id: str
    path: str
    type: str


class ImportPreviewAccount(BaseModel):
    name: str
    type: str
    mapped: MappedAccount | None
    transactions: int
    default_cutoff: str | None
    counts: ImportCounts
    sign: SignDiagnostic


class ImportDateRange(BaseModel):
    start: str | None
    end: str | None


class ImportPreviewResponse(BaseModel):
    accounts: list[ImportPreviewAccount]
    categories: list[str]
    date_range: ImportDateRange
    total_transactions: int
    # Issue #812: equal to the commit's numbers for the same request.
    category_summary: list[CategorySummaryRow] = []
    category_overrides: list[OverrideReport] = []
    category_overrides_unmatched: list[int] = Field(
        default=[],
        description="Positions of the overrides that match no line of the file at all.",
    )
    category_overrides_unmatched_detail: list[UnmatchedOverride] = []
    # Issue #983: what leaves spending and income, as the commit books it.
    balance_only: list[BalanceOnlyRow] = []
    balance_only_largest: list[BalanceOnlyLine] = []
    balance_only_pairs: list[BalanceOnlyPair] = []
    balance_only_unused: list[str] = Field(
        default=[],
        description="Names in `balance_only_categories` that no line of the file carries.",
    )


class UnpairedCandidate(BaseModel):
    transaction_id: str
    date: str
    amount: str


class ConfirmTransferArgs(BaseModel):
    outgoing_id: str
    incoming_id: str


class UnpairedTransfer(BaseModel):
    """A one-leg row of a transfer the file links to an account whose side
    another source brings (issue #985), still one-sided after the import:
    `candidate` is the posted one-sided row of the opposite amount on
    `names_account` nearest its date (within 14 days), null when there is
    none; `confirm_transfer` the body of `POST /matching/confirm-transfer`
    that pairs the two (MCP `confirm_transfer`)."""

    file_account: str
    transaction_id: str
    date: str
    amount: str
    names_account: str
    candidate: UnpairedCandidate | None
    confirm_transfer: ConfirmTransferArgs | None


class UnpairedTransfers(BaseModel):
    """Rows the import pairs with the account its file names, within the
    transfer window, whatever their text; `rows` lists the first 100 left
    one-sided, `count` all of them."""

    count: int = 0
    rows: list[UnpairedTransfer] = []
    candidates_withheld: bool = Field(
        default=False,
        description=(
            "True when the token holds no `read` scope (issue #1006): `candidate` and "
            "`confirm_transfer` name a row the ledger already holds, which a write-only token "
            "may not see, so every row carries null for both. A token with `read` gets them."
        ),
    )


class ImportResult(BaseModel):
    imported: int
    skipped: int
    transfers_created: int
    opening_balances: int
    skipped_cutoff: int
    skipped_unmapped: int
    skipped_zero_amount: int
    skipped_scheduled: int
    skipped_investment: int
    one_leg_transfers: int
    promoted: int
    uncleared: int
    split_transfers: int
    split_remainders: int
    skipped_old_uncleared: int = 0
    old_uncleared_posted: int = 0
    completed_transfers: int = 0
    transfers_left_one_leg: int = 0
    transfers_absorbed: int
    transfers_auto_linked: int
    categories_created: list[str]
    per_account: dict[str, ImportCounts]
    # Issue #812: what each override decided, as the preview reported it.
    category_overrides: list[OverrideReport] = []
    category_overrides_unmatched: list[int] = []
    category_overrides_unmatched_detail: list[UnmatchedOverride] = []
    # Issue #985: one-leg rows the auto-link pass left unpaired.
    transfers_unpaired: UnpairedTransfers = UnpairedTransfers()
    # Issue #983: the balance-only lines booked, as the preview reported them.
    balance_only: list[BalanceOnlyRow] = []
    balance_only_largest: list[BalanceOnlyLine] = []
    balance_only_pairs: list[BalanceOnlyPair] = []
    balance_only_unused: list[str] = []
