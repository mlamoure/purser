"""Request and response models of the Quicken for Mac investment import
(issues #811 and #841, decision 170). In their own module so that both the
investment routes (``purser.api.quicken_investments``) and the register
import's routes (``purser.api.quicken``), which take the investment half in
the same request, can use them.
"""

from datetime import date
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from purser import quicken_investments
from purser.admin import grants, security
from purser.admin.auth import browser_only
from purser.api.import_models import (
    BALANCE_ONLY_DOC,
    BalanceOnlyLine,
    BalanceOnlyRow,
    CategoryOverride,
)
from purser.core import quicken_mac_investments
from purser.models import ApiToken


class InvestmentCreateAccount(BaseModel):
    """A brokerage account the import creates, its holdings entered in Purser."""

    name: str | None = Field(
        default=None, min_length=1, max_length=200, description="Default: the Quicken name."
    )
    path: str | None = Field(
        default=None, description="Its account path; default `assets.<name as a label>`."
    )


class InvestmentCreateTarget(BaseModel):
    create: InvestmentCreateAccount


class InvestmentAccountOptions(BaseModel):
    """``cutoff``: record only what the account held on days strictly before
    this date (null = the whole history). Required, at the feed's first
    holdings date or earlier, for an account whose holdings come from the
    feed. Of two file accounts mapped to one Purser account, the earlier
    cutoff is the account's."""

    cutoff: date | None = None
    cash_cutoff: date | None = Field(
        default=None,
        description="The same for the account's cash rows; default `cutoff`. For an account "
        "a feed already covers, the preview suggests one (`default_cash_cutoff`).",
    )


_ACCOUNT_MAP_DOC = (
    "Quicken investment account name -> a Purser brokerage account (id or path), "
    '`{"create": {"name": ...}}` to create one, or null to leave the account out. An account '
    "that is not named is left out. Two Quicken accounts may name the same Purser account: "
    "their holdings and cash add up."
)
_CATEGORY_MAP_DOC = (
    "Quicken category (`Parent:Child`) -> category path, for the accounts' cash rows. "
    "Unmapped: Quicken's dividend and interest categories go to `income.dividends` and "
    "`income.interest`, any other to its own name under `income` or `expenses`."
)
_REPLACE_CLOSES_DOC = (
    "Replace a close already recorded by hand for the same symbol and date when the file's "
    "differs. Without it such a close is kept, and the preview counts it in `to_keep`."
)
_SKIP_PROVIDERS_DOC = (
    "Symbols the price providers are never asked for: their closes are entered by hand (a plan "
    "fund, a token, a private holding). Set before the first price fetch, so a listed security "
    "that shares the ticker never prices the holding. Each must be a symbol a security of the "
    "file is recorded under. The same setting as `PUT /prices/symbols/{symbol}`."
)
_SECURITY_MAP_DOC = (
    "Quicken security name -> the ticker symbol its position is recorded under. Needed for a "
    "security the file gives no usable ticker (a plan's own fund); optional otherwise, where "
    "it replaces the file's ticker."
)


class InvestmentPreviewRequest(BaseModel):
    account_map: dict[str, str | InvestmentCreateTarget | None] = Field(
        default={}, description=_ACCOUNT_MAP_DOC
    )
    security_map: dict[str, str] = Field(default={}, description=_SECURITY_MAP_DOC)
    category_map: dict[str, str | None] = Field(default={}, description=_CATEGORY_MAP_DOC)
    category_overrides: list[CategoryOverride] | None = Field(
        default=None,
        description="Payee-level overrides for the accounts' income and cash rows, first match "
        "wins, exactly as the register import takes them (#894). An `[Account]` target marks a "
        "row as the other side of a transfer the register import writes; alone, this import "
        "pairs nothing and the row keeps its category (`unpaired`).",
    )
    balance_only_categories: list[str] | None = Field(default=None, description=BALANCE_ONLY_DOC)
    account_options: dict[str, InvestmentAccountOptions] = {}
    price_dates: Literal["all", "month_end"] = Field(
        default="all",
        description="`all`: every close the file has for a day an account held the security. "
        "`month_end`: of those, each month's last close and the close in effect on every day "
        "a share count changed.",
    )
    replace_closes: bool = Field(default=False, description=_REPLACE_CLOSES_DOC)
    skip_providers: list[str] = Field(default=[], description=_SKIP_PROVIDERS_DOC)


class InvestmentImportRequest(InvestmentPreviewRequest):
    close_closed: bool = Field(
        default=False,
        description="Close each mapped account the file marks closed, on the file's closing "
        "date, when its cash in Purser is zero.",
    )


class InvestmentWillCreate(BaseModel):
    name: str
    type: str
    path: str


class InvestmentConflict(BaseModel):
    """A security left out of an account's history. ``reason``: ``unverified``
    (the file's own lots do not add up to its transactions) or ``position``
    (the Purser position cannot take the history: ``detail`` says why)."""

    security: str
    reason: str
    detail: str


class InvestmentCashPlan(BaseModel):
    """The account's cash rows. ``securities_days``: days whose trades' cash
    is booked as one row against ``equity.securities``. ``register_transfers``
    counts the file's transfers with bank, card and loan accounts, which the
    register import brings (their sum is ``register_transfers_total``);
    ``internal_transfers`` transfers between two file accounts mapped to this
    one account, which move nothing. ``changed_days``: days whose securities
    row is already booked with another amount, left as it is. ``handover``:
    what the commit posts on the cash cutoff of an account whose feed keeps
    its balance true, so the cash from before the feed does not carry into
    the feed's days."""

    rows_to_record: int
    already_recorded: int
    securities_days: int
    income_rows: int
    other_rows: int
    transfers: int
    one_leg_transfers: int
    internal_transfers: int
    register_transfers: int
    register_transfers_total: str
    changed_days: list[date]
    future_rows: int
    handover: str | None
    register_planned: "InvestmentRows | None" = Field(
        default=None,
        description="In a one-request preview: the pending and posted rows the register half "
        "adds on this account in the same commit, which `handover` and `closing` count "
        "(#889, #901). Null otherwise.",
    )
    carries: "InvestmentCarries | None" = None


class InvestmentRows(BaseModel):
    rows: int
    total: str


class InvestmentCarries(BaseModel):
    """An account with no handover that holds cash rows of its own
    (``held_rows``) after the file's cash ends (#898): the file's cash on
    ``as_of`` (the day before the cash cutoff, or the file's last cash day)
    carries into every later balance of the account, on top of those rows."""

    as_of: date
    file_cash: str
    held_rows: int


class InvestmentLaterCount(BaseModel):
    """A share count Purser holds for a day after the file's last count of
    the security, that differs from it (#898): after the import the position
    reads the file's count until the day before ``purser_on`` and Purser's
    from then on."""

    security: str
    symbol: str
    file_on: date
    file_quantity: str
    purser_on: date
    purser_quantity: str


class InvestmentCutoffNote(BaseModel):
    """Where the account's ``cutoff`` joins the file's counts to Purser's
    (#1219): the file's count of the security on the day before the cutoff
    (``file_on``) beside Purser's first count from the cutoff on (the
    feed's first holdings on a feed account, symbols read as the import
    reads one; else the position's first event from the cutoff, when it is
    a count: a buy or sell first continues from the file's count, with no
    note). ``no_later_count``: the file still holds shares there and Purser
    has no count of the symbol from the cutoff (``purser_on`` and
    ``purser_quantity`` null): if Purser holds it under another symbol, map
    it in ``security_map``. A feed row with no share count gives no note. ``count_differs``: the
    two counts are not equal, so the value steps at the join; not when
    Purser's first count is a 0 on the cutoff day (the position was ended
    there, as ``no_later_count`` suggests). A note, never a
    refusal: the commit writes the same with or without it."""

    security: str
    symbol: str
    note: Literal["no_later_count", "count_differs"]
    file_on: date
    file_quantity: str
    purser_on: date | None
    purser_quantity: str | None
    detail: str


class InvestmentCutoffChoice(BaseModel):
    """One candidate cash cutoff: the file's cash before it; ``left_out``,
    the file's lines from it to the first feed row that neither the import
    nor the feed books; ``overlap``, the lines from the first feed row up to
    it that the import books beside the feed's; ``held``, the rows Purser
    already holds before it, which stay (the handover takes out only the
    file's)."""

    cutoff: date
    suggested: bool
    requested: bool
    file_balance: str
    left_out: InvestmentRows
    overlap: InvestmentRows
    held: InvestmentRows


class InvestmentCutoffCheck(BaseModel):
    """For a mapped account with a feed (#896, as the register half's
    ``cutoff_check``): the file's cash on the day before the first feed row
    beside the ledger's that day, before this import. The suggested cutoff
    is the first row Purser holds on the account from any source."""

    first_feed_date: date
    file_balance: str
    ledger_balance: str
    choices: list[InvestmentCutoffChoice]


class InvestmentClosing(BaseModel):
    """What `close_closed` does with an account the file marks closed
    (#889), after both halves of the commit: it ``closes`` on ``closed_on``,
    or it stays open for ``reason`` (``cutoff``, ``balance``: its cash would
    not be zero, ``uncleared_rows``, ``refused``) with ``detail``.
    ``balance`` is its cash after the commit."""

    closes: bool
    closed_on: date | None
    reason: str | None
    detail: str | None
    balance: str | None


class InvestmentAccountPlan(BaseModel):
    """What the request does to one Purser account, from the file accounts
    mapped to it. ``refusal`` is why the whole request would be refused over
    this account. ``negative_days`` counts days the file shows a count below
    zero, recorded as zero; ``splits_folded`` splits recorded as a new share
    count instead of a split event; ``future_days`` days after today, left
    out."""

    file_accounts: list[str]
    account: str | None
    will_create: InvestmentWillCreate | None
    holdings_source: str
    switch_to_manual: bool
    default_cutoff: date | None
    cutoff: date | None
    default_cash_cutoff: date | None
    cash_cutoff: date | None
    refusal: str | None
    positions: int
    first_day: date | None
    last_day: date | None
    quantities_to_record: int
    splits_to_record: int
    already_recorded: int
    splits_folded: int
    negative_days: int
    future_days: int
    needs_symbol: list[str]
    conflicts: list[InvestmentConflict]
    cash: InvestmentCashPlan
    cutoff_check: InvestmentCutoffCheck | None = None
    later_counts: list[InvestmentLaterCount] = Field(default_factory=list)
    cutoff_notes: list[InvestmentCutoffNote] = Field(default_factory=list)
    closing: InvestmentClosing | None = None


class InvestmentFileAccount(BaseModel):
    """An investment account of the file. ``plan`` is null while the request
    does not map it."""

    file_account: str
    quicken_type: str
    closed: bool
    closed_on: date | None
    currency: str
    securities: int
    share_changes: int
    cash_lines: int
    first_day: date | None
    last_day: date | None
    suggested_path: str | None
    plan: InvestmentAccountPlan | None


class InvestmentCloseCounts(BaseModel):
    to_record: int
    to_replace: int
    # Closes recorded by hand that differ from the file's and stay, as the
    # request does not ask to replace them (#926).
    to_keep: int
    already: int


class InvestmentSecurity(BaseModel):
    """A security some file account holds or held. ``symbol`` is what its
    position is recorded under; ``needs_symbol`` asks for a ``security_map``
    entry. ``closes`` counts the file's closes this request records.
    ``skip_providers``: the price providers are never asked for the symbol
    after this request (#1017)."""

    security: str
    ticker: str | None
    symbol: str | None
    needs_symbol: bool
    accounts: int
    mapped: bool
    quotes_in_file: int
    first_quote: date | None
    last_quote: date | None
    closes: InvestmentCloseCounts | None
    close_disagreements: int
    skip_providers: bool = False


class InvestmentBalance(BaseModel):
    """One day of one account: the file's securities value and cash against
    Purser's now, and their totals. Money as decimal strings.
    ``file_register_transfers`` is the part of the file's cash that its
    transfers with register accounts make up, which the register import
    brings. ``booked_by_overrides`` is the running total of the legs the
    register half booked on the account from lines a category override sent
    to it (``[Account]``) that no row of the file's own account pairs: cash
    Purser holds that the file's account does not (#949).
    ``cash_unexplained`` is ``cash_difference`` less that. On a day outside
    the cash history of an account whose feed keeps its cash true, the
    handover took that cash out with the file's other rows, so it is 0 there
    and ``cash_unexplained`` is ``cash_difference`` (#986). ``in_history`` is
    false for a day on or after the account's cutoff, where Purser's holdings
    are the feed's; ``in_cash_history`` the same for its cash cutoff."""

    as_of: date
    file_value: str
    purser_value: str
    value_difference: str
    file_cash: str
    purser_cash: str
    cash_difference: str
    booked_by_overrides: str
    cash_unexplained: str
    file_register_transfers: str
    file_total: str
    purser_total: str
    unpriced_in_file: int
    in_history: bool
    in_cash_history: bool


class InvestmentAccountReconciliation(BaseModel):
    """``cash_reproduced`` is true when the account's cash in Purser equals
    the file's plus ``booked_by_overrides`` on every reported day of its cash
    history (``cash_unexplained`` is zero). Two file accounts
    mapped to one Purser account are compared as their sum.
    ``cutoff_notes`` repeats the plan's notes on the join at the account's
    cutoff (#1219)."""

    file_accounts: list[str]
    account: str | None
    balances: list[InvestmentBalance]
    cash_reproduced: bool
    cutoff_notes: list[InvestmentCutoffNote] = Field(default_factory=list)


class InvestmentCategory(BaseModel):
    """A Quicken category the mapped accounts' cash rows use, the category
    path it resolves to (null: uncategorized) and whether that exists yet."""

    file_category: str | None
    path: str | None
    exists: bool
    rows: int
    total: str


class InvestmentDownloadedSplit(BaseModel):
    """A split Quicken downloaded with a security's quotes, dated while the
    account held the security, with no split entered in the file. ``ratio``
    is new shares to old (`2:1`). Quicken applied nothing: the file's share
    counts across that date are what was typed."""

    file_account: str
    security: str
    symbol: str | None
    on: date
    ratio: str
    shares_before: str
    mapped: bool


class InvestmentNetWorth(BaseModel):
    """The file's net worth beside Purser's. ``file_left_out`` is what the
    file accounts the request leaves out held in the file that day (#899);
    ``file_net_worth_without_left_out`` and ``difference_without_left_out``
    are the comparison without them."""

    as_of: date
    file_net_worth: str
    purser_net_worth: str
    difference: str
    file_left_out: str
    file_net_worth_without_left_out: str
    difference_without_left_out: str


class InvestmentReconciliation(BaseModel):
    """At every year end since the mapped accounts' history starts, and
    today. ``left_out_file_accounts``: the file accounts the request leaves
    out (mapped to null, or investment accounts it does not name)."""

    accounts: list[InvestmentAccountReconciliation]
    net_worth: list[InvestmentNetWorth]
    left_out_file_accounts: list[str]


class InvestmentOverride(BaseModel):
    """A category override that decided investment cash rows (#894), by its
    position in the request: ``rows`` written under its category and their
    total (``amount``), ``already_imported`` rows an earlier run booked;
    for an ``[Account]`` target, ``paired`` rows that are the register
    half's transfer (not booked here) and ``unpaired`` rows that keep the
    file's category, no such transfer being there. A row pairs with a
    register leg dated up to ``within_days`` away (the smaller of the two
    entries'), nearest date first, then file order, each once (#893):
    ``most_days_apart`` is the widest gap of a pair, ``unpaired_dates`` the
    first 20 unpaired rows' dates. ``left_out_by_amount`` and
    ``left_out_by_dates`` count the rows its other conditions take that its
    amount or dates leave out (#892); an entry listed only for those decided
    no row here."""

    index: int
    category: str
    rows: int
    amount: str
    already_imported: int
    paired: int
    unpaired: int
    left_out_by_amount: int = 0
    left_out_by_dates: int = 0
    within_days: int | None = None
    most_days_apart: int | None = None
    unpaired_dates: list[str] | None = None


class InvestmentRevalued(BaseModel):
    """A feed holding whose value today changes because the import records
    closes for its symbol (#897): the feed sends it with no value, so Purser
    values it from the stored close in effect on ``as_of``. Values null:
    none."""

    account: str
    symbol: str
    as_of: date
    quantity: str
    value_before: str | None
    value_after: str | None
    change: str


class InvestmentFileSummary(BaseModel):
    """What the reader met. ``positions_checked`` positions whose share count
    equals the file's own lots; ``positions_unverified`` the ones that do
    not, which are left out."""

    model_version: str | None
    investment_accounts: int
    securities: int
    investment_rows: int
    share_rows: int
    split_rows: int
    income_rows: int
    unknown_action_rows: int
    quotes: int
    quotes_skipped: int
    positions_checked: int
    positions_unverified: int


class InvestmentFileWarning(BaseModel):
    """Something the reader met that a person should know before trusting the
    import. The import goes ahead; the message says where to look."""

    code: str
    count: int
    message: str


class InvestmentPreviewResponse(BaseModel):
    file: InvestmentFileSummary
    warnings: list[InvestmentFileWarning]
    accounts: list[InvestmentFileAccount]
    securities: list[InvestmentSecurity]
    categories: list[InvestmentCategory]
    category_errors: list[str] = Field(
        default=[],
        description="Each `category_map` target the commit refuses before it starts (#984).",
    )
    # The cash rows booked as balance-only entries (#983).
    balance_only: list[BalanceOnlyRow] = []
    balance_only_largest: list[BalanceOnlyLine] = []
    balance_only_unused: list[str] = []
    category_overrides: list[InvestmentOverride]
    revalued_holdings: list[InvestmentRevalued]
    downloaded_splits: list[InvestmentDownloadedSplit]
    reconciliation: InvestmentReconciliation
    requires_admin: bool
    not_imported: str


class InvestmentImportConflict(InvestmentConflict):
    file_accounts: list[str]


class InvestmentClosedAccount(BaseModel):
    file_accounts: list[str]
    account: str
    closed_on: date


class InvestmentLeftOpen(BaseModel):
    """A closed file account whose Purser account stays open. ``reason``:
    ``cutoff`` (the account continues past its cutoff), ``balance`` (its
    cash, ``balance``, is not zero), ``uncleared_rows`` (rows still expected)
    or ``refused`` (the close said no: ``detail``)."""

    file_accounts: list[str]
    account: str
    reason: str
    detail: str
    balance: str | None = None


class InvestmentImportResult(BaseModel):
    accounts_created: list[str]
    accounts_switched_to_manual: list[str]
    positions_created: int
    quantities_recorded: int
    splits_recorded: int
    closes_recorded: int
    closes_replaced: int
    closes_kept: int = 0  # recorded by hand, differing from the file's, left alone (#926)
    closes_unchanged: int
    skip_providers_set: list[str] = []  # symbols this import marked priced by hand (#1017)
    cash_rows_recorded: int
    securities_days_recorded: int
    income_rows_recorded: int
    other_cash_rows_recorded: int
    transfers_recorded: int
    handovers_recorded: int
    conflicts: list[InvestmentImportConflict]
    closed: list[InvestmentClosedAccount]
    left_open: list[InvestmentLeftOpen]
    revalued_holdings: list[InvestmentRevalued]
    category_overrides: list[InvestmentOverride]
    balance_only: list[BalanceOnlyRow] = []
    balance_only_largest: list[BalanceOnlyLine] = []
    balance_only_unused: list[str] = []
    file: InvestmentFileSummary
    warnings: list[InvestmentFileWarning]
    accounts: list[InvestmentFileAccount]
    securities: list[InvestmentSecurity]
    categories: list[InvestmentCategory]
    reconciliation: InvestmentReconciliation
    not_imported: str


class InvestmentOptions(BaseModel):
    """The investment half inside the register import's request: with it,
    the same request also records what the investment accounts named in
    `account_map` held, the file's closes and their cash. `category_map`
    and each account's `cutoff` (for its cash) are the request's own;
    `account_options` here gives an investment account its holdings
    `cutoff`, which an account whose holdings come from the feed needs."""

    security_map: dict[str, str] = Field(default={}, description=_SECURITY_MAP_DOC)
    account_options: dict[str, InvestmentAccountOptions] = {}
    price_dates: Literal["all", "month_end"] = "all"
    replace_closes: bool = Field(default=False, description=_REPLACE_CLOSES_DOC)
    skip_providers: list[str] = Field(default=[], description=_SKIP_PROVIDERS_DOC)


def _targets(
    account_map: dict[str, str | InvestmentCreateTarget | None],
) -> dict[str, quicken_investments.Target]:
    out: dict[str, quicken_investments.Target] = {}
    for name, target in account_map.items():
        if isinstance(target, InvestmentCreateTarget):
            out[name] = quicken_investments.CreateAccount(
                name=target.create.name, path=target.create.path
            )
        else:
            out[name] = target
    return out


def _options(
    options: dict[str, InvestmentAccountOptions],
) -> dict[str, quicken_investments.AccountOptions]:
    return {
        name: quicken_investments.AccountOptions(
            cutoff=option.cutoff, cash_cutoff=option.cash_cutoff
        )
        for name, option in options.items()
    }


def needs_admin(session: Session, token: ApiToken | None, accounts: list[str]) -> HTTPException:
    """The refusal of an import that would give accounts hand-tracked
    holdings (decision 88): the admin scope is missing, or it comes from a
    device other than the browser (decision 378)."""
    what = (
        "This import would create or switch these accounts with holdings entered in "
        f"Purser: {', '.join(accounts)}"
    )
    if token is not None and security.is_admin(token.scopes):
        return browser_only(session, token, f". {what}")
    return HTTPException(status.HTTP_403_FORBIDDEN, f"requires scope: admin. {what}")


def investment_half(
    session: Session,
    path: Path,
    body: Any,
    *,
    token: ApiToken | None,
    apply: bool,
    standalone: bool = True,
    operator: bool = False,
    register_source: Any = None,
) -> dict[str, Any] | None:
    """The investment half of a register request (``body`` is the register
    import's request model), or None when it asks for none. A preview writes
    nothing and counts what the register half adds in the same commit
    (``register_source``: the register reader's file, #889, #901); a commit
    runs after the register half, in its transaction, closes the investment
    accounts the register half left to it, and is refused with 403 (nothing
    of either half is then committed) when it would choose an account's
    holdings source without the admin scope. ``operator`` is the command
    line's: no token, nothing to refuse."""
    from purser.api.import_models import service_options

    wanted: InvestmentOptions | None = body.investments
    if wanted is None:
        return None
    from purser.api.import_models import service_targets as register_targets
    from purser.api.quicken import service_request

    source = quicken_mac_investments.read(path, standalone=standalone)
    options = quicken_investments.WholeFileOptions(
        security_map=wanted.security_map,
        account_options=_options(wanted.account_options),
        price_dates=wanted.price_dates,
        replace_closes=wanted.replace_closes,
        skip_providers=wanted.skip_providers,
    )
    cutoffs = {
        name: option.cutoff for name, option in service_options(body.account_options).items()
    }
    account_map = register_targets(body.account_map)
    register_request = service_request(body)
    if not apply:
        return quicken_investments.preview_whole_file(
            session,
            source,
            account_map=account_map,
            cutoffs=cutoffs,
            category_map=body.category_map,
            options=options,
            register_source=register_source,
            register_request=register_request,
        )
    try:
        return quicken_investments.commit_whole_file(
            session,
            source,
            account_map=account_map,
            cutoffs=cutoffs,
            category_map=body.category_map,
            options=options,
            close_closed=body.close_closed,
            token=token,
            admin=operator or (token is not None and grants.acts_as_admin(session, token)),
            register_source=register_source,
            register_request=register_request,
        )
    except quicken_investments.NeedsAdmin as exc:
        raise needs_admin(session, token, exc.accounts) from exc
