"""Shared request/response models for the manual-import endpoints (issue #138).

QIF (``/import/qif``) and CSV (``/import/csv``) return the identical preview and
result shapes — they ride one planner (``purser.qif_import``) — so the Pydantic
models live here and are reused by both routers. Modelling them (they were
``dict[str, Any]`` before) gives the frontend generated TypeScript types and
pins the DESIGN §7.2 counts contract in code.
"""

from collections.abc import Mapping
from datetime import date
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from purser import import_mapping, ledger, qif_import
from purser.core import import_overrides as core_overrides
from purser.core.rules import Direction, MatchMode
from purser.decimals import PlainDecimal


class UnclearedOlderThan(BaseModel):
    """What to do with rows the file marks uncleared that are dated before
    `before` (a date, or `"cutoff"`: the account's own cutoff, every row of
    an account that has none) or more than `days` before today: `post` lands
    them posted, as the source's own register balance counts them; `leave_out` does not
    import them; `expected` is no rule (an account's own entry uses it to
    keep the request-wide rule off it). Give `before` or `days`, not both; a
    date keeps the request the same request whenever it runs. Without a rule
    every uncleared row lands `expected`, however old. A transfer is decided
    as one, on the date it is booked: it posts when the rule of either
    side's account posts it, and is left out only when both leave it out;
    opening balances always post."""

    days: int | None = Field(default=None, ge=0, le=36500)
    before: date | Literal["cutoff"] | None = None
    action: Literal["post", "leave_out", "expected"]

    @model_validator(mode="after")
    def _one_threshold(self) -> Self:
        if self.action == "expected":
            if self.days is not None or self.before is not None:
                raise ValueError("action expected takes neither days nor before")
        elif (self.days is None) == (self.before is None):
            raise ValueError("give one of days or before")
        return self

    def service(self) -> import_mapping.OldUncleared:
        return import_mapping.OldUncleared(self.days, self.action, self.before)


class AccountOptions(BaseModel):
    """Per-file-account import knobs. ``cutoff``: import only rows strictly older
    than this date (null = import everything). ``invert``: flip every amount.
    ``uncleared``: this account's own rule for old uncleared rows, over the
    request's ``uncleared_older_than`` (#850; every format, decision 204)."""

    cutoff: date | None = None
    invert: bool = False
    uncleared: UnclearedOlderThan | None = None


class CreateAccount(BaseModel):
    """The Purser account to create for a file account at the commit
    (decision 204: nothing is created before it). Every field is optional:
    the name defaults to the file account's (a file that names no account,
    `__default__`, needs one), the type to the one suggested for it and the
    path to its `suggested_path`. The same request again finds the account
    its first run created."""

    name: str | None = None
    type: str | None = None
    path: str | None = None


class CreateTarget(BaseModel):
    create: CreateAccount


def service_targets(
    account_map: Mapping[str, str | CreateTarget | None],
) -> dict[str, import_mapping.Target]:
    """Adapt the request's ``account_map`` to the service's targets."""
    out: dict[str, import_mapping.Target] = {}
    for name, target in account_map.items():
        if isinstance(target, CreateTarget):
            out[name] = import_mapping.CreateAccount(
                name=target.create.name, type=target.create.type, path=target.create.path
            )
        else:
            out[name] = target
    return out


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
    amount_exact: PlainDecimal | None = Field(
        default=None,
        description=(
            "Only lines of exactly this amount: the line's own signed amount after "
            "`invert`, as `direction` reads it (money out is negative). Not with "
            "`amount_min` or `amount_max`."
        ),
    )
    amount_min: PlainDecimal | None = Field(
        default=None,
        description="Only lines of at least this signed amount (-700.00 is below -500.00).",
    )
    amount_max: PlainDecimal | None = Field(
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
            f"{core_overrides.DEFAULT_WITHIN_DAYS}, the default of the household's transfer "
            "window. 0 pairs only sides of the same day."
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


CATEGORY_MAP_DOC = (
    "File category -> the Purser category path its lines go to; one that does not exist is "
    'created under `income` or `expenses`. Null is "No category" (decision 204): each line '
    "goes to the uncategorized placeholder of its sign, `expenses.uncategorized` or "
    "`income.uncategorized`, with no payee memory (a row the file left without a category takes "
    "payee memory first: the category last chosen for its payee on that account, for money going "
    "the same way). The placeholders are never listed in "
    "`categories_created`. A category the map leaves out goes under its own name."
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
    (investment actions, never bank transactions; decision 84); ``promoted`` counts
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


class WillCreate(BaseModel):
    name: str
    type: str
    path: str


class ExistingAccount(BaseModel):
    """The Purser account a file account's suggested path (`match: path`) or
    its name (`match: name`, one account of that name only) already finds.
    `review` (issue #895) says why the match is only a suggestion to
    confirm: one of the two is closed and the other open (a Quicken data
    file says which of its accounts are closed; a QIF or CSV file does not,
    and its matches are never flagged). `suggested_request` maps an account
    to it only when `review` is null."""

    id: str
    path: str
    match: Literal["path", "name"]
    closed: bool
    review: str | None = None


class CategoryTarget(BaseModel):
    path: str
    entries: int
    total: str
    exists: bool  # false: the commit creates this category


class ExistingCategory(BaseModel):
    path: str
    name: str


class ImportCategory(BaseModel):
    """A file category, over every line of the file (decision 204: the same
    row for QIF, CSV and a Quicken data file). ``resolves_to`` is where its
    lines go under ``category_map``: an unmapped category takes one root for
    all its lines (#821), and ``exists: false`` marks a path the commit
    creates; mapped to null ("No category"), its lines go to the
    uncategorized placeholder of their sign, so one used both ways lists
    two. ``suggested_path`` is the one path its file ``kind`` implies;
    ``existing_category`` the one existing category, under the same root,
    whose name is the file category's last name part ("Fuel" for
    "Auto:Fuel"), given only when its own path does not exist and the
    request does not map it: `suggested_request` maps it there. ``error``
    says why a name yields no path (the commit refuses it until it is
    mapped). Lines that ``category_overrides`` send elsewhere are reported in
    ``category_summary``. ``error`` is also the refusal of a ``category_map``
    target the commit refuses before it starts (#984): a system account
    under ``equity`` (name the category in ``balance_only_categories``
    instead), an account, a new path outside ``income`` and ``expenses``."""

    name: str
    kind: str | None
    entries: int
    total: str
    mapped: bool
    # Named in `balance_only_categories` (#983): its lines book to the
    # balance-adjustments category, expenses.reconciliation_adjustments, the
    # one path `resolves_to` lists.
    balance_only: bool = False
    resolves_to: list[CategoryTarget]
    suggested_path: str | None
    existing_category: ExistingCategory | None = None
    error: str | None


class ImportPreviewAccount(BaseModel):
    name: str
    type: str
    mapped: MappedAccount | None
    transactions: int
    default_cutoff: str | None
    counts: ImportCounts
    sign: SignDiagnostic
    # Decision 204: what the Import page maps from.
    existing_account: ExistingAccount | None = None
    will_create: WillCreate | None = None
    found_created: str | None = Field(
        default=None,
        description=(
            "The path of the account a `create` entry finds because an earlier run of the "
            "same import created it for this file account (#859)."
        ),
    )
    suggested_path: str | None = Field(
        default=None,
        description=(
            "Where a new account for this file account would go; null when no path can be made "
            "from its name (a `create` then needs a `path` or a `name`) or the file names no "
            "account."
        ),
    )
    transfers_only: bool = Field(
        default=False,
        description=(
            "A QIF or CSV file names this account only in its transfers (`[Savings]`), with no "
            "register of its own: map it to take the transfers' other side (a two-sided "
            "transfer), create it, or leave it out (null: each such transfer books one-sided)."
        ),
    )


class ImportDateRange(BaseModel):
    start: str | None
    end: str | None


class UnresolvedCategory(BaseModel):
    name: str
    error: str


SUGGESTED_DOC = (
    "The request to start from (decision 204): the request this preview ran, with what it "
    "does not say filled in, less its `category_overrides` (they name payees, which a preview "
    "never echoes: send them with it). Each file account it does not name goes to the account "
    "`existing_account` finds (unless that match needs `review`), else is set to be created at "
    "its suggested type and path; each category it does not map goes to its "
    "`existing_category`. Send it back, edited or not; nothing is created before the commit."
)


class SuggestedRequest(BaseModel):
    """The request a QIF or CSV preview suggests: every field of the request
    but the file itself and `category_overrides` (they name payees, which a
    preview never echoes); send it with the file's `content` (and
    `date_format`, `column_map`) and your overrides."""

    account_map: dict[str, str | CreateTarget | None]
    category_map: dict[str, str | None]
    account_options: dict[str, AccountOptions]
    balance_only_categories: list[str] | None = None
    uncleared_older_than: UnclearedOlderThan | None = None


def uncleared_options(body: Any) -> dict[str, Any]:
    """The service's keyword arguments for a request's uncleared rules."""
    return {
        "old_uncleared": (
            None if body.uncleared_older_than is None else body.uncleared_older_than.service()
        ),
        "uncleared_by_account": {
            name: option.uncleared.service()
            for name, option in body.account_options.items()
            if option.uncleared is not None
        },
    }


def suggested_with(result: dict[str, Any], body: Any) -> dict[str, Any]:
    """The preview's suggested request with what the request itself said:
    its balance-only names, its per-account options as sent, and its
    uncleared rule when it gave one (null included)."""
    suggested = result["suggested_request"]
    result["suggested_request"] = {
        **suggested,
        "balance_only_categories": body.balance_only_categories,
        "account_options": {
            **suggested["account_options"],
            **{
                name: option.model_dump(mode="json")
                for name, option in body.account_options.items()
            },
        },
        "uncleared_older_than": (
            None
            if body.uncleared_older_than is None
            else body.uncleared_older_than.model_dump(mode="json")
        )
        if "uncleared_older_than" in body.model_fields_set
        else suggested["uncleared_older_than"],
    }
    return result


UNCLEARED_DOC = (
    "Rows the file marks uncleared and dates before a threshold (decision 204, every format): "
    "`post` lands them posted, as the source's register balance counts them; `leave_out` "
    "does not import them. Without a rule every uncleared row lands `expected`, however old. "
    "An account's own `account_options[...].uncleared` wins over it. An account that marks no "
    "row cleared carries no clearing information: all its rows count as cleared."
)


class ImportTag(BaseModel):
    """A tag the file names (a QIF class, a Quicken for Mac tag) on what the
    request adds to the ledger."""

    name: str
    transactions: int = Field(
        description="The new transactions with it, on the transaction or on a line of its split."
    )
    created: bool = Field(
        description="The import creates it. False: Purser has a tag of that name, in any case."
    )


NEW_TRANSACTIONS_DOC = (
    "The transactions this request adds to the ledger: each row, split row and opening balance "
    "once, each transfer once for both its sides. A promotion of an earlier expected row adds "
    "none. The preview and the commit give the same number for the same request."
)


class FileWarning(BaseModel):
    """Something the reader met that a person should know before trusting the
    import. The import goes ahead; the message says where to look."""

    code: str
    count: int
    message: str


_WARNINGS_DOC = (
    "What a person should know before trusting the import; it goes ahead. "
    "`category_map_unmatched`: entries of `category_map` that match no category in the file."
)


class ImportPreviewResponse(BaseModel):
    accounts: list[ImportPreviewAccount]
    new_transactions: int = Field(default=0, description=NEW_TRANSACTIONS_DOC)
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
    # Issue #820/#821: the categories the commit resolves, as it resolves them.
    category_paths: dict[str, str] = Field(
        default={},
        description=(
            "Each file category the commit books a line to, with the category path it lands "
            "in: its `category_map` entry, else its own name under one root for all its lines "
            "(the type the file gives it, else `income` when its lines bring money in overall, "
            "`expenses` otherwise). Lines an override decides go where `category_summary` says."
        ),
    )
    categories_created: list[str] = Field(
        default=[],
        description=(
            "The category paths the commit would create, ancestors included: the commit "
            "result's `categories_created` for the same request."
        ),
    )
    categories_unresolved: list[UnresolvedCategory] = Field(
        default=[],
        description=(
            "File categories that yield no category path (`-`, `???`, `Food:`): the commit "
            "refuses the request at the first line it would book under one. Map each with "
            "`category_map`, or leave its lines out, before committing."
        ),
    )
    tags: list[ImportTag] = Field(
        default=[],
        description=(
            "The tags the commit puts on the transactions it adds, by name. Transactions an "
            "earlier import brought get none. Always empty for a CSV."
        ),
    )
    warnings: list[FileWarning] = Field(default=[], description=_WARNINGS_DOC)
    # Decision 204: every file category in one shape, for every file type.
    category_details: list[ImportCategory] = []
    suggested_request: SuggestedRequest | None = Field(default=None, description=SUGGESTED_DOC)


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


class PairedTransfer(BaseModel):
    """A row the ledger held that the import paired with a one-leg row of a
    transfer the file links to its account (issue #1008): the transfer took
    the place of the row's category. `transaction_id` is the transfer;
    `POST /transactions/{id}/unlink-transfer` on it gives the two rows back."""

    file_account: str
    transaction_id: str
    date: str
    amount: str
    names_account: str
    categories: list[str]


class PairedTransfers(BaseModel):
    """Rows the import's pairing turned into transfers that had a category;
    `rows` lists the first 100, `count` all of them. Uncategorized rows are
    not listed."""

    count: int = 0
    rows: list[PairedTransfer] = []
    rows_withheld: bool = Field(
        default=False,
        description=(
            "True when the token holds no `read` scope: the rows are rows the ledger already "
            "held, so only `count` is given."
        ),
    )


class ImportResult(BaseModel):
    new_transactions: int = Field(default=0, description=NEW_TRANSACTIONS_DOC)
    imported: int
    # Accounts a `create` entry made (decision 204), by path.
    accounts_created: list[str] = []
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
    uncategorized: int = Field(
        default=0,
        description=(
            "Of the rows this import created, those with no category (a category or split "
            "line on expenses.uncategorized or income.uncategorized), issue #796. They do not "
            "need review; the Needs attention page lists them as one recommendation."
        ),
    )
    categories_created: list[str]
    tags: list[ImportTag] = Field(
        default=[], description="The tags on the transactions it added, as the preview lists them."
    )
    warnings: list[FileWarning] = Field(default=[], description=_WARNINGS_DOC)
    per_account: dict[str, ImportCounts]
    # Issue #812: what each override decided, as the preview reported it.
    category_overrides: list[OverrideReport] = []
    category_overrides_unmatched: list[int] = []
    category_overrides_unmatched_detail: list[UnmatchedOverride] = []
    # Issue #985: one-leg rows the auto-link pass left unpaired.
    transfers_unpaired: UnpairedTransfers = UnpairedTransfers()
    # Issue #1008: categorized rows it paired, which became transfers.
    transfers_paired: PairedTransfers = PairedTransfers()
    # Issue #983: the balance-only lines booked, as the preview reported them.
    balance_only: list[BalanceOnlyRow] = []
    balance_only_largest: list[BalanceOnlyLine] = []
    balance_only_pairs: list[BalanceOnlyPair] = []
    balance_only_unused: list[str] = []
