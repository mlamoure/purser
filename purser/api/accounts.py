"""Accounts & categories API (hybrid ledger: categories are virtual accounts)."""

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import (
    assets,
    balances,
    clearing,
    clearing_open,
    clock,
    ledger,
    networth,
    reconciliation,
    starting_balance,
    transfer_alerts,
)
from purser.admin import grants, security
from purser.admin.auth import AdminToken, ReadToken, WriteToken, require_admin
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.api.positions import LotMethod
from purser.api.spending import BalanceAdjustmentsOut
from purser.db import DbSession, consistent_read
from purser.decimals import PlainDecimal
from purser.feed import envelope, links
from purser.feed.snapshot import BankSnapshot, account_snapshot
from purser.live.topics import FEEDS, FINANCE, LEDGER, SCHEDULES, SETTINGS, live
from purser.models import Account, ApiToken, Connection, RawFetch

router = APIRouter(prefix="/accounts", tags=["accounts"])
categories_router = APIRouter(prefix="/categories", tags=["categories"])


DriftBasis = Literal["pending_inclusive", "posted_only"]


FeedCostBasis = Literal["total", "per_share", "ignore"]  # importer.CostBasisIs


def _feed_cost_basis(value: str) -> FeedCostBasis:
    """The stored setting as the response Literal (the DB CHECK admits only
    these three)."""
    if value == "per_share":
        return "per_share"
    if value == "ignore":
        return "ignore"
    return "total"


def _lot_method(value: str) -> LotMethod:
    """The stored default lot method as the response Literal (the DB CHECK
    admits only these three)."""
    if value == "lifo":
        return "lifo"
    if value == "hifo":
        return "hifo"
    return "fifo"


def _drift_basis(value: str | None) -> DriftBasis | None:
    """The stored pin as the response Literal (the DB CHECK admits only these
    two values; anything else reads as no pin)."""
    if value == "pending_inclusive":
        return "pending_inclusive"
    if value == "posted_only":
        return "posted_only"
    return None


InvestmentKind = Literal[
    "brokerage",
    "stock_plan",
    "traditional_ira",
    "roth_ira",
    "401k",
    "roth_401k",
    "hsa",
    "529",
    "other",
]
InvestmentGroup = Literal["brokerage", "retirement", "other"]
TaxTreatment = Literal["taxable", "tax_deferred", "tax_free"]

_INVESTMENT_KIND_HELP = (
    "A brokerage (investment) account only (422 otherwise): what kind of account it is. "
    "`401k` covers a 403(b) too. Setting it fills `investment_group` and `tax_treatment` "
    "with the kind's own (brokerage and stock_plan: brokerage, taxable; traditional_ira and "
    "401k: retirement, tax_deferred; roth_ira and roth_401k: retirement, tax_free; hsa and "
    "529: other, tax_free; other: other, taxable) unless the same request sets them."
)
_INVESTMENT_GROUP_HELP = (
    "A brokerage account only: the group it is shown under (Brokerage, Retirement, Other). "
    "The kind fills it; set another for an account outside the US, or an HSA kept as "
    "retirement money. Display and scoping only: no balance, value or net worth reads it."
)
_TAX_TREATMENT_HELP = (
    "A brokerage account only: taxable, tax_deferred or tax_free. The kind fills it; set "
    "another where the kind's own does not apply. Display and scoping only."
)

_LOT_METHOD_HELP = (
    "A brokerage account only (422 otherwise): the lots a sale recorded in Purser draws on "
    "when it names neither `lot_method` nor `lots` and every share is in a lot that day: "
    "`fifo` (first in, the default), `lifo` (last in) or `hifo` (highest cost per share). A "
    "sale with shares outside every lot, and a transfer out, still name their lots."
)

AssetKind = Literal["house", "land", "car", "boat", "rv", "jewelry", "art", "equipment", "other"]


class AssetOut(BaseModel):
    """What a hand-valued asset (type property) is (#567)."""

    kind: AssetKind
    acquired_on: date | None
    description: str | None  # narrative (an address, a VIN), encrypted at rest
    # Staleness (#568): how old the value may get (null = never), when it was
    # last stated (a value entry or a recorded value), and whether it is
    # older than the limit now.
    revalue_after_days: int | None = None
    last_valued: date | None = None
    stale: bool = False
    # Money put in (the purchase and transfers in or out) and gain (the sum of
    # its changes in value); together they are its value (#569). Ledger sums,
    # no tax computation.
    money_put_in: PlainDecimal | None = None
    gain: PlainDecimal | None = None


class AccountOut(BaseModel):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    type: str
    is_virtual: bool
    path: str
    description: str | None  # classifier-oriented, for categories (DESIGN §3.2)
    currency: str
    # None for API tokens — external account identifiers never leave the
    # server for agents (DESIGN §9, #437).
    external_id: str | None
    connection_id: uuid.UUID | None
    feed_provider: str | None = Field(
        default=None,
        description="Where the account's transactions come from: the provider of its bank "
        "connection (simplefin, plaid), or null for an account with no bank feed. The "
        "register header reads 'Transactions: <provider>' or 'Manual account'. Where a "
        "brokerage account's holdings come from is holdings_source, separately.",
    )
    min_balance: PlainDecimal | None
    credit_limit: PlainDecimal | None
    # The day a credit card's statement closes (#674, decision 136); null for
    # every other account and for a card without one.
    statement_close_day: int | None = None
    # Lifecycle (DESIGN §3.4): hidden_at drops it from the default listing;
    # closed_at makes it read-only. Both are always null for categories.
    hidden_at: datetime | None
    closed_at: datetime | None
    favorite_at: datetime | None = Field(
        description="When the account was made a favorite; null when it is not one. The apps "
        "list a group's favorites first. The same for everyone who signs in; always null for "
        "categories.",
    )
    # Feed sync-from boundary (§7.1, decision 40) — a date, not an external
    # identifier, so it is not redacted.
    feed_start: date | None = None
    # Feed sign inversion (§7.1, decision 43) — feed configuration, admin-set.
    feed_invert: bool = False
    # Drift-basis pin (§7.3, decision 83) — feed configuration, admin-set; not
    # an external identifier, so not redacted. Null = the basis is learned
    # from the account's sync history (decision 64).
    drift_basis_override: DriftBasis | None = None
    # Where a brokerage account's holdings come from (§8, decision 88): the
    # feed's snapshots, or positions tracked by hand. Admin-set feed
    # configuration; always "feed" off brokerage.
    holdings_source: Literal["feed", "manual"] = "feed"
    # What kind of investment account it is, its group and its tax type
    # (#1343, decision 336): set on every brokerage account, null elsewhere.
    investment_kind: InvestmentKind | None = Field(
        default=None, description="A brokerage account's kind; null on other accounts."
    )
    investment_group: InvestmentGroup | None = Field(
        default=None,
        description="A brokerage account's group (brokerage, retirement, other); null on "
        "other accounts.",
    )
    tax_treatment: TaxTreatment | None = Field(
        default=None,
        description="A brokerage account's tax type (taxable, tax_deferred, tax_free); null "
        "on other accounts.",
    )
    # A manually tracked brokerage account whose feed balance is its cash
    # (§7.3, decision 103): admin opt-in that puts it in the drift check.
    feed_balance_is_cash: bool = False
    # The post-sync balance true-up of a feed-holdings brokerage account
    # (decision 119): on by default there, always false elsewhere.
    balance_true_up: bool = Field(
        default=False,
        description="Brokerage accounts whose holdings come from the feed: after each sync, "
        "post a labelled balance adjustment so cash plus holdings equal the broker's balance. "
        "Always false on other accounts.",
    )
    lot_method: LotMethod = Field(
        default="fifo",
        description=_LOT_METHOD_HELP + " Always `fifo` off brokerage.",
    )
    feed_cost_basis: FeedCostBasis = Field(
        default="total",
        description="What the feed's cost basis is when it is neither shares x purchase price "
        "nor the purchase price itself (decision 339): `total` (the holding's whole basis, "
        "SimpleFIN's convention), `per_share` (Purser multiplies it by the shares) or `ignore` "
        "(the basis is unknown). Always `total` off brokerage. Admin-set feed configuration.",
    )
    balance: PlainDecimal | None = None
    # Holdings overlay (DESIGN §8, decision 50): open brokerage accounts
    # report their postings plus their latest holdings market value
    # (method "postings+holdings", `balance_as_of` = the snapshot date);
    # everything else, loans included (decision 190), reports the postings
    # sum (method "postings"). `postings_balance` carries the postings sum
    # alongside the overlay so flows that operate on postings (the close
    # panel's balancing adjustment) keep seeing it.
    balance_method: str | None = None
    balance_as_of: date | None = None
    postings_balance: PlainDecimal | None = None
    last_reconciled_on: date | None = Field(
        default=None,
        description="The newest date the account was reconciled to, among the "
        "reconciliations that still stand (one whose adjustment was voided, or whose value "
        "change was reversed, no longer counts). Information only (decision 215); null when "
        "the account was never reconciled.",
    )
    # Hand-valued assets (#567): what the asset is, and — with balances — its
    # equity (value plus the open loans it secures, ledger sign) and those
    # loans. On a loan, the asset that secures it.
    asset: AssetOut | None = None
    equity: PlainDecimal | None = None
    secured_loan_ids: list[uuid.UUID] = []
    secured_by_id: uuid.UUID | None = None
    # With include_proposed_feed_start (the bank-account mapping form): the
    # feed start Purser proposes when a bank account is mapped onto this
    # account, the day after its newest posted row (decision 207); None when
    # its own feed start is already later or it has no posted row.
    proposed_feed_start: date | None = None
    transfer_alert: transfer_alerts.TransferAlert | None = None
    created_at: datetime

    @classmethod
    def from_model(
        cls,
        a: Account,
        *,
        redacted: bool,
        feed_provider: str | None = None,
        balance: Decimal | None = None,
        balance_method: str | None = None,
        balance_as_of: date | None = None,
        postings_balance: Decimal | None = None,
        last_reconciled_on: date | None = None,
        asset: AssetOut | None = None,
        equity: Decimal | None = None,
        secured_loan_ids: list[uuid.UUID] | None = None,
        proposed_feed_start: date | None = None,
    ) -> "AccountOut":
        return cls(
            id=a.id,
            parent_id=a.parent_id,
            name=a.name,
            type=a.type,
            is_virtual=a.is_virtual,
            path=a.path,
            description=a.description,
            currency=a.currency.strip(),
            external_id=None if redacted else a.external_id,
            connection_id=None if redacted else a.connection_id,
            feed_provider=feed_provider,
            min_balance=a.min_balance,
            credit_limit=a.credit_limit,
            statement_close_day=a.statement_close_day,
            hidden_at=a.hidden_at,
            closed_at=a.closed_at,
            favorite_at=a.favorite_at,
            feed_start=a.feed_start,
            feed_invert=a.feed_invert,
            drift_basis_override=_drift_basis(a.drift_basis_override),
            holdings_source="manual" if a.holdings_source == "manual" else "feed",
            investment_kind=a.investment_kind,
            investment_group=a.investment_group,
            tax_treatment=a.tax_treatment,
            lot_method=_lot_method(a.lot_method),
            feed_balance_is_cash=a.feed_balance_is_cash,
            balance_true_up=a.balance_true_up,
            feed_cost_basis=_feed_cost_basis(a.feed_cost_basis),
            balance=balance,
            balance_method=balance_method,
            balance_as_of=balance_as_of,
            postings_balance=postings_balance,
            last_reconciled_on=last_reconciled_on,
            asset=asset,
            equity=equity,
            secured_loan_ids=secured_loan_ids or [],
            secured_by_id=a.secured_by_id,
            proposed_feed_start=proposed_feed_start,
            transfer_alert=transfer_alerts.settings(a),
            created_at=a.created_at,
        )


_MIN_BALANCE_HELP = (
    "The account's floor, in ledger sign: the nightly forecast scan emits "
    "`forecast.shortfall` when the 30-day projection drops below it (e.g. `500.00` "
    "to be warned before checking goes under $500). Checking, savings and cash "
    "accounts only (422 otherwise), with at most 4 decimal places."
)


class AccountCreate(BaseModel):
    name: str
    type: str
    parent_id: uuid.UUID | None = None
    path: str | None = None
    currency: str = Field(default="USD", min_length=3, max_length=3)
    external_id: str | None = None
    min_balance: PlainDecimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description=_MIN_BALANCE_HELP,
    )
    description: str | None = None
    asset_kind: AssetKind | None = Field(
        default=None,
        description="A hand-valued asset (type property) only: what it is, a label and an "
        "icon (default `other`).",
    )
    acquired_on: date | None = Field(
        default=None, description="A hand-valued asset only: when it was acquired."
    )
    asset_description: str | None = Field(
        default=None,
        max_length=500,
        description="A hand-valued asset only: an address, a VIN, a note (stored encrypted).",
    )
    revalue_after_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="A hand-valued asset only: how many days its value may go without an "
        "update before Purser calls it stale (`asset.stale`, `whats_new`).",
    )
    investment_kind: InvestmentKind | None = Field(
        default=None, description=_INVESTMENT_KIND_HELP + " Omitted: `brokerage`."
    )
    investment_group: InvestmentGroup | None = Field(
        default=None, description=_INVESTMENT_GROUP_HELP
    )
    tax_treatment: TaxTreatment | None = Field(default=None, description=_TAX_TREATMENT_HELP)
    holdings_source: Literal["feed", "manual"] | None = Field(
        default=None,
        description="A brokerage account only: `manual` creates it as an account whose "
        "positions are entered in Purser, priced daily (the same as creating it and then "
        "setting `holdings_source` with PATCH, in one step and one audit row). Omitted or "
        "`feed`: its holdings come from the feed once one is mapped onto it.",
    )


class CategoryUpdate(BaseModel):
    """Name + description only — no path/re-parenting (ltree cascade and
    schedule templates make that a separate feature)."""

    name: str | None = Field(default=None, min_length=1)
    description: str | None = None


class AccountUpdate(BaseModel):
    """Rename / re-describe / hide / favorite / move a real account (DESIGN
    §3.4). ``hidden`` toggles the display-only ``hidden_at`` timestamp and
    ``favorite`` toggles ``favorite_at`` (#1580, decision 428); ``path``
    moves the account and everything beneath it (decision 72).

    ``feed_start`` (§7.1, decision 40) is admin-only: explicit null clears,
    absent leaves unchanged (model_fields_set distinguishes the two).
    ``feed_invert`` (§7.1, decision 43) is admin-only feed configuration
    too; a plain bool, so absent/None simply leaves it unchanged.
    ``drift_basis_override`` (§7.3, decision 83) is admin-only as well, with
    ``feed_start``'s explicit-null-clears rule. ``holdings_source`` (§8,
    decision 88), ``feed_balance_is_cash`` (§7.3, decision 103) and
    ``feed_cost_basis`` (§8, decision 339) are admin-only too; absent/None
    leaves them unchanged. ``min_balance`` (§3.4,
    #466) and ``credit_limit`` are write scope, with the explicit-null-clears rule."""

    name: str | None = Field(default=None, min_length=1)
    transfer_alert_days: transfer_alerts.AlertInput | SkipJsonSchema[None] = Field(
        default=None,
        description="Days to wait for a recorded transfer. 0 means Never; "
        "the current default value or 'default' follows the account's connection. "
        "Omitted leaves it unchanged.",
    )

    @field_validator("transfer_alert_days", mode="before")
    @classmethod
    def _transfer_alert_days(cls, value: object) -> transfer_alerts.AlertInput:
        return transfer_alerts.validate_setting(value)

    type: Literal["checking", "savings", "cash"] | None = Field(
        default=None,
        description="Change the account's type among `checking`, `savings` and `cash`, which "
        "behave alike: it changes the account's icon and nothing in its register, balances or "
        "forecast. Only a checking, savings or cash account takes it (422 otherwise): a "
        "credit card, loan, property or brokerage account keeps the type it was created with. "
        "Absent leaves it unchanged. Write scope.",
    )
    description: str | None = None
    hidden: bool | None = None
    favorite: bool | None = Field(
        default=None,
        description="Make the account a favorite (true), which the apps list first in its "
        "group, or stop (false); for everyone who signs in. Absent leaves it unchanged. "
        "Write scope.",
    )
    feed_start: date | None = None
    feed_invert: bool | None = None
    drift_basis_override: DriftBasis | None = Field(
        default=None,
        description="Pin the ledger basis the post-sync balance-drift check compares this "
        "account's bank balance on: `posted_only` (the bank leaves pending charges out of "
        "its balance) or `pending_inclusive`. An explicit null clears the pin and the basis "
        "is learned from the account's sync history again; absent leaves it unchanged. "
        "Admin scope; checking, savings, cash and credit-card accounts only (422 otherwise).",
    )
    holdings_source: Literal["feed", "manual"] | None = Field(
        default=None,
        description="Where this brokerage account's holdings come from: `feed` (the "
        "SimpleFIN snapshots) or `manual` (positions entered in Purser, priced daily, and "
        "projected into the same snapshots). Switching to `manual` keeps every feed "
        "snapshot as history; the first manual snapshot is dated the day after the last "
        "feed one. Switching back to `feed` needs a feed mapping (422 without one) and changes "
        "no snapshot: the holdings entered in Purser stay in effect until the first sync after the "
        "switch, which ends them from its own date (a position the feed does not report ends "
        "there); positions stay, read-only. Admin scope; brokerage accounts only (422 "
        "otherwise).",
    )
    min_balance: PlainDecimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description=_MIN_BALANCE_HELP + " An explicit null clears the floor, and the "
        "account leaves the shortfall scan; absent leaves it unchanged. Write scope.",
    )
    credit_limit: PlainDecimal | None = Field(
        default=None,
        gt=0,
        decimal_places=4,
        max_digits=20,
        description="Optional positive credit limit in the account currency. Credit cards "
        "only (422 otherwise). An explicit null clears it. Write scope.",
    )
    statement_close_day: int | None = Field(
        default=None,
        ge=1,
        le=31,
        description="A credit card only (422 otherwise): the day of the month its statement "
        "closes, 1..31 (a day past a month's end means that month's last day). Payments to "
        "the card whose schedule follows its statement are then sized from the statement "
        "cycle (decision 136) and resized at once. GET /accounts/{id}/statement-cycle "
        "suggests a day from the card's history. An explicit null clears it; absent leaves "
        "it unchanged. Write scope.",
    )
    feed_balance_is_cash: bool | None = Field(
        default=None,
        description="Say that this brokerage account's feed balance is its CASH, as for a "
        "cash sweep whose positions are entered in Purser (`holdings_source` `manual`; 422 "
        "otherwise). The post-sync drift check then compares that balance with the "
        "account's transactions, like a checking account's. Off by default because many "
        "brokers report the whole account value instead. Turning it off clears a "
        "drift-basis pin; switching the account back to the feed turns it off. Admin scope.",
    )
    balance_true_up: bool | None = Field(
        default=None,
        description="A brokerage account whose holdings come from the feed only (422 "
        "otherwise): after each sync, Purser compares the balance the broker reported with "
        "the account's cash plus the holdings from the same fetch and, when they differ by a "
        "cent or more, posts one labelled 'Balance adjustment' against Securities trade "
        "(equity.securities) for the difference, so a buy the broker never sent cannot "
        "leave the account overstated. On by default; false stops future adjustments (past "
        "ones stay). Absent leaves it unchanged. Write scope.",
    )
    feed_cost_basis: FeedCostBasis | None = Field(
        default=None,
        description="A brokerage account only (422 otherwise): how its feed sends a holding's "
        "cost basis. A cost basis within cent-rounding of shares x purchase price is the "
        "total, and one equal to the purchase price is per share. Otherwise this says what the "
        "feed's cost basis is: `total` (the default, SimpleFIN's convention), `per_share` "
        "(multiplied by the shares) or `ignore` (stored as unknown, so no gain is shown). "
        "With no cost basis, shares x purchase price is used, except under `ignore`. It "
        "applies from the next sync; `purser admin rederive-feed-basis` re-reads the stored "
        "history. Absent leaves it unchanged. Admin scope.",
    )
    asset_kind: AssetKind | None = Field(
        default=None,
        description="A hand-valued asset (type property) only: what it is, a label and an "
        "icon. Absent leaves it unchanged. Write scope.",
    )
    acquired_on: date | None = Field(
        default=None,
        description="A hand-valued asset only: when it was acquired. An explicit null "
        "clears it; absent leaves it unchanged.",
    )
    asset_description: str | None = Field(
        default=None,
        max_length=500,
        description="A hand-valued asset only: an address, a VIN, a note (stored encrypted). "
        "An explicit null clears it; absent leaves it unchanged.",
    )
    revalue_after_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="A hand-valued asset only: how many days its value may go without an "
        "update before Purser calls it stale (`asset.stale`, `whats_new`). An explicit null "
        "turns the reminder off; absent leaves it unchanged.",
    )
    investment_kind: InvestmentKind | None = Field(
        default=None,
        description=_INVESTMENT_KIND_HELP + " Absent leaves it unchanged. Write scope.",
    )
    investment_group: InvestmentGroup | None = Field(
        default=None,
        description=_INVESTMENT_GROUP_HELP + " Absent leaves it unchanged. Write scope.",
    )
    tax_treatment: TaxTreatment | None = Field(
        default=None, description=_TAX_TREATMENT_HELP + " Absent leaves it unchanged. Write scope."
    )
    lot_method: LotMethod | None = Field(
        default=None,
        description=_LOT_METHOD_HELP + " Absent leaves it unchanged. Write scope.",
    )
    secured_by_id: uuid.UUID | None = Field(
        default=None,
        description="A loan only: the hand-valued asset that secures it (a mortgage's "
        "house, a car loan's car); the asset then reports its equity. An explicit null "
        "clears it; absent leaves it unchanged. Write scope.",
    )
    path: str | None = Field(
        default=None,
        description="Move the account to this ltree path, e.g. `liabilities.card`. "
        "Accounts beneath it move along and keep their relative paths. Refused with 409 "
        "when an account already sits at or under the new path, and with 422 for a "
        "malformed path or a destination under a category root such as `expenses`. "
        "Categories keep their paths.",
    )


class CloseAccount(BaseModel):
    adjustment_category: str | None = Field(
        default=None,
        description=(
            "The category a closing adjustment books to: a path (created if it does not "
            "exist) or an id. Needed when the account still has a balance, and there is no "
            "default: such a close without it is refused. Not used for an asset or a loan, "
            "whose leftover is recorded as a change in its value."
        ),
    )
    as_of: date | None = Field(
        default=None,
        description=(
            "Close the account as of this past ledger day (issue #857), the day it was "
            "really closed: it stops counting in net worth from then, and a closing "
            "adjustment, if one is needed, is dated that day. Refused in the future and "
            "before the account's last transaction. Omitted: today."
        ),
    )


class CloseResult(BaseModel):
    closed_at: datetime
    adjustment_tx_id: uuid.UUID | None = None


class RollupOut(BaseModel):
    path: str
    total: PlainDecimal
    transaction_count: int
    start: date | None
    end: date | None
    balance_adjustments: BalanceAdjustmentsOut | None = Field(
        default=None,
        description="Balance adjustments under the subtree in the same dates, never in "
        "`total` (decision 182); null when the subtree cannot hold them or names them itself.",
    )


def _handle(exc: ledger.LedgerError) -> HTTPException:
    if isinstance(exc, ledger.NotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, ledger.PathConflictError):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return HTTPException(422, str(exc))


def _reconciliation_fields(
    session: Session, accounts: list[Account]
) -> dict[uuid.UUID, dict[str, object]]:
    """`last_reconciled_on` kwargs for reconciled accounts (one query for any
    number of accounts)."""
    real = [a.id for a in accounts if not a.is_virtual]
    return {
        account_id: {"last_reconciled_on": on}
        for account_id, on in reconciliation.last_reconciled(session, real).items()
    }


def _feed_providers(session: Session, accounts: list[Account]) -> dict[uuid.UUID, str]:
    """account id -> the provider of its bank connection, for the accounts
    that have one (one query for any number of accounts)."""
    connections = {a.connection_id for a in accounts if a.connection_id is not None}
    if not connections:
        return {}
    provider_of = dict(
        session.execute(
            select(Connection.id, Connection.provider).where(Connection.id.in_(connections))
        ).all()
    )
    return {
        a.id: provider_of[a.connection_id]
        for a in accounts
        if a.connection_id is not None and a.connection_id in provider_of
    }


def _balance_fields(
    session: Session, accounts: list[Account], *, all_accounts: bool = False
) -> dict[uuid.UUID, dict[str, object]]:
    """Per-account `from_model` balance kwargs: postings sum everywhere,
    plus the latest holdings market value for open brokerage (decision 50).
    `balance_as_of`/`postings_balance` ride along only when an overlay
    actually produced the answer."""
    ids = None if all_accounts else [a.id for a in accounts]
    reported = networth.reported_balances(session, ids)
    fields: dict[uuid.UUID, dict[str, object]] = {}
    for a in accounts:
        row = reported.get(a.id)
        if row is None:
            fields[a.id] = {"balance": Decimal("0"), "balance_method": "postings"}
            continue
        fields[a.id] = {"balance": row.balance, "balance_method": row.method}
        if row.as_of is not None:
            fields[a.id]["balance_as_of"] = row.as_of
            fields[a.id]["postings_balance"] = row.postings
    return fields


def _asset_fields(
    session: Session,
    accounts: list[Account],
    balance_fields: dict[uuid.UUID, dict[str, object]] | None,
) -> dict[uuid.UUID, dict[str, object]]:
    """`asset` for every hand-valued asset, and — when balances were read —
    its `equity` and `secured_loan_ids` (#567)."""
    asset_rows = [a for a in accounts if not a.is_virtual and a.type in assets.ASSET_TYPES]
    if not asset_rows:
        return {}
    found = assets.details_for(session, [a.id for a in asset_rows])
    last = assets.last_valued(session, [a.id for a in asset_rows])
    sums = assets.gains(session, [a.id for a in asset_rows])
    today = clock.ledger_today()
    fields: dict[uuid.UUID, dict[str, object]] = {}
    for a in asset_rows:
        row = found.get(a.id)
        limit = row.revalue_after_days if row else None
        fields[a.id] = {
            "asset": AssetOut(
                kind=row.kind if row else "other",
                acquired_on=row.acquired_on if row else None,
                description=row.description if row else None,
                revalue_after_days=limit,
                last_valued=last.get(a.id),
                stale=a.closed_at is None and assets.is_stale(last.get(a.id), limit, today),
                money_put_in=sums[a.id][0],
                gain=sums[a.id][1],
            )
        }
    if balance_fields is not None:
        balances = {
            account_id: Decimal(str(f["balance"]))
            for account_id, f in balance_fields.items()
            if f.get("balance") is not None
        }
        for asset_id, (equity, loans) in assets.equities(session, asset_rows, balances).items():
            fields[asset_id]["equity"] = equity
            fields[asset_id]["secured_loan_ids"] = loans
    return fields


def _account_out(session: Session, account: Account, token: ApiToken) -> AccountOut:
    """One real account with its balance fields and last reconciled date."""
    fields = _balance_fields(session, [account])
    reconciled = _reconciliation_fields(session, [account])
    asset = _asset_fields(session, [account], fields)
    return AccountOut.from_model(
        account,
        redacted=security.withholds_external_ids(token.kind, token.scopes),
        feed_provider=_feed_providers(session, [account]).get(account.id),
        **fields[account.id],  # type: ignore[arg-type]
        **reconciled.get(account.id, {}),  # type: ignore[arg-type]
        **asset.get(account.id, {}),  # type: ignore[arg-type]
    )


@router.get("", dependencies=[disclose(Emits(amount=("[].credit_limit",)))])
@live(*FINANCE, FEEDS)
def list_accounts(
    token: ReadToken,
    session: DbSession,
    include_balances: Annotated[bool, Query()] = False,
    include_virtual: Annotated[bool, Query()] = False,
    include_hidden: Annotated[bool, Query()] = False,
    include_closed: Annotated[bool, Query()] = False,
    include_proposed_feed_start: Annotated[bool, Query()] = False,
) -> list[AccountOut]:
    # Hidden/closed filtering applies ONLY to this default listing (DESIGN
    # §3.4): every other surface — net worth, sync, single-account GET — still
    # sees hidden and closed accounts.
    redacted = security.withholds_external_ids(token.kind, token.scopes)
    stmt = select(Account).order_by(Account.path)
    if not include_virtual:
        stmt = stmt.where(Account.is_virtual.is_(False))
    if not include_hidden:
        stmt = stmt.where(Account.hidden_at.is_(None))
    if not include_closed:
        stmt = stmt.where(Account.closed_at.is_(None))
    accounts = list(session.execute(stmt).scalars())
    fields = _balance_fields(session, accounts, all_accounts=True) if include_balances else {}
    reconciled = _reconciliation_fields(session, accounts)
    asset = _asset_fields(session, accounts, fields if include_balances else None)
    if include_proposed_feed_start:
        from purser.feed import service as feed_service

        proposed = feed_service.proposed_feed_starts(session, accounts)
    else:
        proposed = {}
    providers = _feed_providers(session, accounts)
    return [
        AccountOut.from_model(
            a,
            redacted=redacted,
            feed_provider=providers.get(a.id),
            **fields.get(a.id, {}),  # type: ignore[arg-type]
            **reconciled.get(a.id, {}),  # type: ignore[arg-type]
            **asset.get(a.id, {}),  # type: ignore[arg-type]
            proposed_feed_start=proposed.get(a.id),
        )
        for a in accounts
    ]


class AccountDetailOut(AccountOut):
    # Detail reads include bank truth under the same scope as transactions.
    # Lists stay compact and do not decrypt a feed once per account.
    bank_snapshot: BankSnapshot
    today_balance: PlainDecimal | None = None
    default_forecast_days: int


@router.get("/{account_id}", dependencies=[disclose(Emits(amount=("credit_limit",)))])
@live(*FINANCE, FEEDS)
def get_account(account_id: uuid.UUID, token: ReadToken, session: DbSession) -> AccountDetailOut:
    from purser.ledger.register import default_forecast_days

    today = clock.ledger_today()
    consistent_read(session)
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    snapshot = account_snapshot(session, account, today=today)
    # The band of a card no bank feeds uses the same cutoff as the synced
    # register's. Its register breakdown is for the Not cleared count.
    today_balance = (
        networth.account_balance_at(session, account, today)[0]
        if account.credit_limit is not None
        and snapshot.comparison is None
        and (snapshot.register_balance is None or clearing.kept_by_hand(account))
        else None
    )
    return AccountDetailOut(
        **_account_out(session, account, token).model_dump(),
        bank_snapshot=snapshot,
        today_balance=today_balance,
        default_forecast_days=default_forecast_days(account),
    )


class BankFeedCandidate(BaseModel):
    connection_id: uuid.UUID
    external_id: str
    provider: str
    institution: str | None
    name: str | None
    mask: str | None


class BankAmountPreview(BaseModel):
    illustration: bool
    currency: str
    bank_amount: PlainDecimal
    keep_amount: PlainDecimal
    reverse_amount: PlainDecimal


class BankCostBasisPreview(BaseModel):
    illustration: bool
    currency: str
    shares: PlainDecimal
    reported_cost: PlainDecimal
    market_value: PlainDecimal
    total_cost: PlainDecimal
    total_gain: PlainDecimal | None
    per_share_cost: PlainDecimal
    per_share_gain: PlainDecimal | None


class BankFeedOut(BaseModel):
    state: Literal["connected", "sync_problem", "manual"]
    provider: str | None
    institution: str | None
    account_name: str | None
    last_success_at: datetime | None
    connection_id: uuid.UUID | None
    cause: Literal["account_missing", "unverified", "provider_failure"] | None
    message: str | None
    recovery: Literal["relink", "simplefin_bridge", "repair", "link_again", "retry"] | None
    can_manage: bool
    feed_start: date | None
    proposed_feed_start: date | None
    feed_invert: bool
    feed_cost_basis: FeedCostBasis | None
    eligible_accounts: list[BankFeedCandidate]
    amount_preview: BankAmountPreview
    cost_basis_preview: BankCostBasisPreview | None


@router.get(
    "/{account_id}/bank-feed",
    dependencies=[
        disclose(
            Emits(
                amount=(
                    "amount_preview.bank_amount",
                    "amount_preview.keep_amount",
                    "amount_preview.reverse_amount",
                    "cost_basis_preview.reported_cost",
                    "cost_basis_preview.market_value",
                    "cost_basis_preview.total_cost",
                    "cost_basis_preview.total_gain",
                    "cost_basis_preview.per_share_cost",
                    "cost_basis_preview.per_share_gain",
                )
            )
        )
    ],
)
@live(FEEDS, LEDGER, SCHEDULES, SETTINGS)
def get_bank_feed(account_id: uuid.UUID, token: ReadToken, session: DbSession) -> BankFeedOut:
    """The account's bank link, settings and server-calculated examples."""
    from purser.feed import service
    from purser.feed.inventory import redact_name

    consistent_read(session)
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.is_virtual:
        raise HTTPException(404, "No bank feed for a category")

    can_manage = account.closed_at is None and grants.acts_as_admin(session, token)
    connection = session.get(Connection, account.connection_id) if account.connection_id else None
    entry, cause, recovery = (
        links.link_status(session, account, connection) if connection else ({}, None, None)
    )
    raw = service.latest_sync_fetch(session, connection.id) if connection else None
    scope_payload = envelope.load(raw) if raw else {}
    row = links.listing(scope_payload, complete=False).accounts.get(account.external_id or "", {})
    if not row and entry.get("raw_id"):
        evidence_raw = session.get(RawFetch, uuid.UUID(entry["raw_id"]))
        if evidence_raw:
            row = links.listing(envelope.load(evidence_raw), complete=False).accounts.get(
                account.external_id or "", {}
            )
    costs_apply = (
        account.type == "brokerage"
        and account.holdings_source == "feed"
        and connection is not None
        and connection.provider == "simplefin"
    )
    name = entry.get("account_name")
    provider = connection.provider if connection else None
    return BankFeedOut(
        state="sync_problem" if cause else "connected" if connection else "manual",
        provider=provider,
        institution=entry.get("institution"),
        account_name=name if token.kind == "session" and can_manage else redact_name(name),
        last_success_at=entry.get("last_success_at"),
        connection_id=connection.id if connection and can_manage else None,
        cause=cause,
        message=links.describe(provider, cause) if provider else None,
        recovery=recovery,
        can_manage=can_manage,
        feed_start=account.feed_start,
        proposed_feed_start=service.proposed_feed_start(session, account) if can_manage else None,
        feed_invert=account.feed_invert,
        feed_cost_basis=_feed_cost_basis(account.feed_cost_basis) if costs_apply else None,
        eligible_accounts=links.eligible_accounts(
            session, account, show_mask=token.kind == "session"
        )
        if can_manage
        else [],
        amount_preview=BankAmountPreview(**links.amount_preview(account.currency, row)),
        cost_basis_preview=BankCostBasisPreview(**links.cost_basis_preview(account.currency, row))
        if costs_apply
        else None,
    )


class BankFeedDisconnect(BaseModel):
    confirm: Literal[True]


@router.post("/{account_id}/bank-feed/disconnect", status_code=204)
def disconnect_bank_feed(
    account_id: uuid.UUID, body: BankFeedDisconnect, token: AdminToken, session: DbSession
) -> None:
    """Disconnect one ledger account while keeping its register."""
    from purser.feed import service

    try:
        service.disconnect_account(session, account_id, actor_token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    except service.FeedConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    session.commit()


class StatementOut(BaseModel):
    close: date = Field(description="the statement's closing date")
    owed: PlainDecimal = Field(description="the balance owed at the close, posted rows only")


class StatementCycleOut(BaseModel):
    """A credit card's statement cycle (#674, decision 136)."""

    account: str
    statement_close_day: int | None = Field(description="the closing day set on the card")
    suggested_close_day: int | None = Field(
        description="the closing day the card's history (or a recorded statement date) "
        "suggests; never applied for you — set statement_close_day with PATCH"
    )
    suggestion_source: Literal["history", "statement", "none"]
    suggestion_detail: str
    statements: list[StatementOut] = Field(
        description="the latest statements on record, newest first (needs a closing day)"
    )


@router.get(
    "/{account_id}/statement-cycle",
    # The same as MCP card_statement_cycle (#698): a statement's balance is
    # an amount the caller can ask to leave out.
    dependencies=[disclose(Emits(amount=("statements[].owed",)))],
)
@live(LEDGER, SCHEDULES)
def statement_cycle(
    account_id: uuid.UUID, token: ReadToken, session: DbSession
) -> StatementCycleOut:
    """A credit card's statement cycle: its closing day, a suggested one (the
    day whose closing balance equals most of the card's full payments, or
    the day of the latest recorded statement), and its latest statements."""
    from purser import cycles

    try:
        account = ledger.get_account(session, account_id)
        out = cycles.describe_card(session, account)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return StatementCycleOut(**out)


class BalanceAsOf(BaseModel):
    """Point-in-time balance from the stored running-balance table
    (decision 37: chain-head pending+posted register semantics), plus the
    latest holdings market value for open brokerage (decision 50)."""

    account_id: uuid.UUID
    path: str
    as_of: date
    balance: PlainDecimal
    method: str  # "postings" | "postings+holdings"
    currency: str
    bank_snapshot: BankSnapshot


@router.get("/{account_id}/balance", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def balance_as_of(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    as_of: Annotated[date | None, Query(description="defaults to the ledger day")] = None,
) -> BalanceAsOf:
    """Balance at end of ``as_of``. Open brokerage accounts add their latest
    holdings market value on top of the postings basis (decision 50);
    everything else, loans included (decision 190), answers from the stored
    running balances (decision 37), never recomputed. 0 before first
    activity; closed accounts answer for their whole history. ``bank_snapshot``
    is the latest archived bank report, not a historical snapshot at ``as_of``;
    its comparison uses live postings dated today or earlier."""
    today = clock.ledger_today()
    consistent_read(session)
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.is_virtual:
        raise HTTPException(422, f"{account.path} is a category; balances apply to real accounts")
    effective = as_of or today
    balance, method, _overlay_as_of = networth.account_balance_at(session, account, effective)
    return BalanceAsOf(
        account_id=account.id,
        path=account.path,
        as_of=effective,
        balance=balance,
        method=method,
        currency=account.currency.strip(),
        bank_snapshot=account_snapshot(session, account, today=today),
    )


class BalancePoint(BaseModel):
    date: date
    balance: PlainDecimal
    # Absent when the request withholds amounts: the series then has one
    # end-of-day point per day (a per-change series gives each amount away).
    delta: PlainDecimal | None = None
    transaction_id: uuid.UUID | None = None


class BalanceSeries(BaseModel):
    """Full-resolution balance history: one point per stored change, which is
    the grain the running-balance store keeps and the register shows. It is
    the postings history for every account type (decision 129): ``opening``
    plus every ``delta`` equals the last point."""

    account_id: uuid.UUID
    path: str
    start: date
    end: date
    currency: str
    # Always "postings": a holdings overlay has no per-change
    # grain. The reported balance over time is /balance/history.
    method: str
    opening: PlainDecimal
    points: list[BalancePoint]
    truncated: bool
    withheld: list[str] | None = None  # ["amount"] when the request withheld amounts


_SERIES_MAX_POINTS = 5000


@router.get(
    "/{account_id}/balance/series",
    dependencies=[disclose(Emits(amount=("points[].delta",)))],
    # A collapsed (withhold=amount) point has no delta or transaction id.
    response_model_exclude_none=True,
)
@live(*FINANCE)
def balance_series(
    request: Request,
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    start: Annotated[date | None, Query(description="defaults to end - 90d")] = None,
    end: Annotated[date | None, Query(description="defaults to the ledger day")] = None,
) -> BalanceSeries:
    """Balance history for one account over ``[start, end]``, one point per
    transaction that moved it, plus the ``opening`` balance carried into the
    window, so ``opening`` plus every ``delta`` equals the last point.

    This is the postings history for every account type (``method`` is
    always ``postings``): a brokerage account's points and opening are its
    cash. A holdings market value has no per-transaction grain; for the
    balance the account reports day by day (holdings added), read
    ``/balance/history``.

    REST is not token-budgeted, so this is the full per-change series.
    ``truncated`` is set rather than silently dropping the tail past 5000
    points.

    ``withhold=amount`` collapses it to one end-of-day balance per day, with
    no deltas or transaction ids: per change, the deltas are the amounts and
    the balances give them away by subtraction (#613)."""
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.is_virtual:
        raise HTTPException(422, f"{account.path} is a category; balances apply to real accounts")
    window_end = end or clock.ledger_today()
    window_start = start or window_end - timedelta(days=90)
    if window_end < window_start:
        raise HTTPException(422, "end must be >= start")

    opening, rows, truncated = balances.change_series(
        session, account.id, start=window_start, end=window_end, limit=_SERIES_MAX_POINTS
    )
    disclosure = getattr(request.state, "disclosure", None)
    amounts_withheld = disclosure is not None and "amount" in disclosure.requested
    if amounts_withheld:
        daily: dict[date, Decimal] = {}
        for row in rows:
            daily[row.date] = Decimal(row.balance)
        points = [BalancePoint(date=d, balance=b) for d, b in daily.items()]
    else:
        points = [
            BalancePoint(
                date=row.date,
                balance=Decimal(row.balance),
                delta=Decimal(row.delta),
                transaction_id=row.transaction_id,
            )
            for row in rows
        ]
    return BalanceSeries(
        account_id=account.id,
        path=account.path,
        start=window_start,
        end=window_end,
        currency=account.currency.strip(),
        method="postings",
        opening=opening,
        points=points,
        truncated=truncated,
        withheld=["amount"] if amounts_withheld else None,
    )


class HistoryPoint(BaseModel):
    date: date
    balance: PlainDecimal


ChartRange = Literal["1m", "3m", "6m", "ytd", "1y", "5y", "10y", "all"]


class BalanceHistoryOut(BaseModel):
    """One account's reported end-of-day balance over a window, sampled for
    a chart (#594). Unlike ``/balance/series`` (postings, per change), every
    point here is the overlay-aware balance the account header shows."""

    account_id: uuid.UUID
    path: str
    currency: str
    range: str | None
    start: date
    end: date
    method: str  # "postings" | "postings+holdings"
    interval_days: int
    points: list[HistoryPoint]
    current: PlainDecimal
    change: PlainDecimal
    change_pct: PlainDecimal | None
    low: HistoryPoint | None
    low_before_end: HistoryPoint | None = Field(
        default=None,
        description="Earlier low when the last balance is the low of a sampled series.",
    )
    high: HistoryPoint | None
    first_activity: date | None
    # The named windows the account's history covers on `end`, shortest
    # first (#1208); empty when it has none.
    ranges: list[ChartRange]


@router.get("/{account_id}/balance/history", dependencies=[disclose(NOTHING)])
@live(*FINANCE)
def balance_history(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    range_: Annotated[
        ChartRange,
        Query(alias="range", description="named window ending today; start/end override it"),
    ] = "1y",
    start: Annotated[date | None, Query()] = None,
    end: Annotated[date | None, Query(description="defaults to the ledger day")] = None,
    max_points: Annotated[int, Query(ge=2, le=1000)] = networth.CHART_MAX_POINTS,
) -> BalanceHistoryOut:
    """Balance history for a chart: the account's reported end-of-day
    balance (holdings added for brokerage) on dates
    sampled across the window — daily for a year at the default cap,
    weekly for five. ``start`` clamps forward to the account's first
    activity. ``change``, ``change_pct`` and the extremes are computed
    server-side. For every stored change of the postings basis, use
    ``/balance/series``."""
    consistent_read(session)
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.is_virtual:
        raise HTTPException(422, f"{account.path} is a category; balances apply to real accounts")
    try:
        chart = networth.account_chart_history(
            session, account, range_=range_, start=start, end=end, max_points=max_points
        )
    except ledger.LedgerError as exc:
        raise HTTPException(422, str(exc)) from exc
    history = chart.history

    def point(p: tuple[date, Decimal] | None) -> HistoryPoint | None:
        return HistoryPoint(date=p[0], balance=p[1]) if p is not None else None

    return BalanceHistoryOut(
        account_id=account.id,
        path=account.path,
        currency=account.currency.strip(),
        range=chart.label,
        start=history.start,
        end=history.end,
        method=history.method,
        interval_days=history.interval_days,
        points=[HistoryPoint(date=d, balance=b) for d, b in history.points],
        current=history.current,
        change=history.change,
        change_pct=history.change_pct,
        low=point(history.low),
        low_before_end=point(chart.low_before_end),
        high=point(history.high),
        first_activity=history.first_activity,
        ranges=chart.ranges,
    )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_account(body: AccountCreate, token: WriteToken, session: DbSession) -> AccountOut:
    asset_fields = {
        "asset_kind",
        "acquired_on",
        "asset_description",
        "revalue_after_days",
    } & body.model_fields_set
    if asset_fields and body.type not in assets.ASSET_TYPES:
        raise HTTPException(
            422,
            f"{', '.join(sorted(asset_fields))} apply to hand-valued assets (type property) only",
        )
    try:
        account = ledger.create_account(
            session,
            name=body.name,
            type_=body.type,
            parent_id=body.parent_id,
            path=body.path,
            currency=body.currency,
            external_id=body.external_id,
            min_balance=body.min_balance,
            description=body.description,
            investment_kind=body.investment_kind,
            investment_group=body.investment_group,
            tax_treatment=body.tax_treatment,
            holdings_source=body.holdings_source,
            actor_token_id=token.id,
        )
        if account.type in assets.ASSET_TYPES and asset_fields:
            assets.update_details(
                session,
                account=account,
                kind=body.asset_kind,
                acquired_on=body.acquired_on,
                acquired_on_set="acquired_on" in asset_fields,
                description=body.asset_description,
                description_set="asset_description" in asset_fields,
                revalue_after_days=body.revalue_after_days,
                revalue_after_days_set="revalue_after_days" in asset_fields,
                actor_token_id=token.id,
            )
        # A new card/loan is a strong signal its payments already sit in the
        # other accounts' history: suggest them, never activate (#234).
        from purser import schedules as schedules_service

        schedules_service.detect_for_new_liability(session, account, actor_token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return AccountOut.from_model(
        account,
        redacted=security.withholds_external_ids(token.kind, token.scopes),
        **_asset_fields(session, [account], None).get(account.id, {}),  # type: ignore[arg-type]
    )


_PATH_CONFLICT = {
    "description": "The new `path` is taken: an account already sits at it or beneath it."
}


@router.patch(
    "/{account_id}",
    responses={409: _PATH_CONFLICT},
    dependencies=[disclose(Emits(amount=("credit_limit",)))],
)
def update_account(
    account_id: uuid.UUID,
    body: AccountUpdate,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> AccountOut:
    """Rename / re-describe / hide / favorite / move a real account, change its thresholds,
    or change its type among checking, savings and cash.

    ``min_balance`` sets (or, with null, clears) the floor the nightly
    forecast scan checks. ``credit_limit`` sets or clears a card's limit. A new ``path`` moves the
    account and every account beneath it, keeping their relative paths; the
    move is audited (`account.move`) and emits `account.moved`. Balances and
    history are unaffected: transactions point at accounts by id."""
    # feed_start/feed_invert/drift_basis_override/holdings_source/feed_cost_basis are feed
    # configuration — admin, like connect/discovered/map (§7.1); rename/
    # describe/hide/favorite stay write-scope. Field-conditional check because they
    # ride the existing account-update surface (#154). holdings_source changes
    # what the importer writes (decision 88), exactly like feed_start.
    feed_start_set = "feed_start" in body.model_fields_set
    feed_invert_set = "feed_invert" in body.model_fields_set
    drift_basis_set = "drift_basis_override" in body.model_fields_set
    holdings_source_set = "holdings_source" in body.model_fields_set
    min_balance_set = "min_balance" in body.model_fields_set
    cash_flag_set = "feed_balance_is_cash" in body.model_fields_set
    cost_basis_set = "feed_cost_basis" in body.model_fields_set
    if (
        feed_start_set
        or feed_invert_set
        or drift_basis_set
        or holdings_source_set
        or cash_flag_set
        or cost_basis_set
    ):
        require_admin(token, session)
    try:
        account = ledger.update_account(
            session,
            account_id=account_id,
            name=body.name,
            description=body.description,
            hidden=body.hidden,
            favorite=body.favorite,
            feed_start=body.feed_start,
            feed_start_set=feed_start_set,
            feed_invert=body.feed_invert,
            drift_basis_override=body.drift_basis_override,
            drift_basis_override_set=drift_basis_set,
            holdings_source=body.holdings_source,
            min_balance=body.min_balance,
            min_balance_set=min_balance_set,
            credit_limit=body.credit_limit,
            credit_limit_set="credit_limit" in body.model_fields_set,
            feed_balance_is_cash=body.feed_balance_is_cash,
            balance_true_up=body.balance_true_up,
            feed_cost_basis=body.feed_cost_basis,
            path=body.path,
            statement_close_day=body.statement_close_day,
            statement_close_day_set="statement_close_day" in body.model_fields_set,
            investment_kind=body.investment_kind,
            investment_group=body.investment_group,
            tax_treatment=body.tax_treatment,
            lot_method=body.lot_method,
            account_type=body.type,
            transfer_alert_days=body.transfer_alert_days,
            actor_token_id=token.id,
        )
        asset_set = {
            "asset_kind",
            "acquired_on",
            "asset_description",
            "revalue_after_days",
        } & body.model_fields_set
        if asset_set:
            assets.update_details(
                session,
                account=account,
                kind=body.asset_kind,
                acquired_on=body.acquired_on,
                acquired_on_set="acquired_on" in asset_set,
                description=body.asset_description,
                description_set="asset_description" in asset_set,
                revalue_after_days=body.revalue_after_days,
                revalue_after_days_set="revalue_after_days" in asset_set,
                actor_token_id=token.id,
            )
        if "secured_by_id" in body.model_fields_set:
            assets.secure_loan(
                session, loan=account, asset_id=body.secured_by_id, actor_token_id=token.id
            )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    if holdings_source_set:
        # A switch can rewrite snapshot rows; heal net worth now, like the
        # other balance-moving writes (decision 38).
        background_tasks.add_task(networth.consume_watermark)
    return _account_out(session, account, token)


@router.post("/{account_id}/close")
def close_account(
    account_id: uuid.UUID,
    body: CloseAccount,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> CloseResult:
    """Close a real account: void expected instances, post a guided balancing
    adjustment (when nonzero), unmap any feed link, then make it read-only.
    `as_of` closes it as of a past day (the adjustment, if any, is dated
    that day), never in the future or before its last transaction."""
    try:
        result = ledger.close_account(
            session,
            account_id=account_id,
            adjustment_category=body.adjustment_category,
            token=token,
            closed_on=body.as_of,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return CloseResult(closed_at=result["closed_at"], adjustment_tx_id=result["adjustment_tx_id"])


@router.post("/{account_id}/reopen", dependencies=[disclose(Emits(amount=("credit_limit",)))])
def reopen_account(
    account_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> AccountOut:
    """Reopen a closed account so it accepts writes (and corrections) again."""
    try:
        account = ledger.reopen_account(session, account_id=account_id, token=token)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return _account_out(session, account, token)


class ReconcileRequest(BaseModel):
    component: Literal["balance", "cash"] = Field(
        default="balance",
        description="Use cash explicitly for a manual brokerage account: statement_balance "
        "must be cash only, excluding securities and unvested awards. Other eligible "
        "account types use balance. Holdings and prices are never adjusted.",
    )
    as_of: date = Field(
        description="The statement date: the balance is the one at the end of this day. "
        "Today (household time zone) or earlier; a future date is rejected."
    )
    statement_balance: PlainDecimal = Field(
        decimal_places=4,
        max_digits=20,
        description="The balance AS THE STATEMENT SHOWS IT. Checking, savings and cash: "
        "positive = money in the account. Credit card: positive = the amount owed "
        "(a credit balance is negative). Purser converts it to ledger sign, where a card "
        "is negative when owed. A hand-valued asset (property): its value on as_of.",
    )
    basis: Literal["posted", "pending_inclusive"] = Field(
        default="posted",
        description="Which balance the statement reports: `posted` (cleared rows only, "
        "the usual statement balance) or `pending_inclusive` (posted plus pending, the "
        "'current balance' many banks show). With `included_ids` the list says which pending "
        "transactions count. A checking, savings, cash or credit-card account without a feed "
        "and a loan or property with or without a feed use the whole balance regardless of basis.",
    )
    included_ids: list[uuid.UUID] | None = Field(
        default=None,
        description="The account's not cleared transactions that the statement figure includes "
        "(ids from `GET /accounts/{id}/not-cleared`), posted or pending. The figure is then "
        "compared with the account's cleared balance plus these, and committing marks these "
        "cleared, except one the bank still lists as pending. An empty list includes none of "
        "them. Omitted: the figure is compared with the whole balance in `basis`.",
    )
    dry_run: bool = Field(
        default=False,
        description="Return exactly what the call would do — the same computation — without "
        "writing anything.",
    )
    note: str | None = Field(
        default=None,
        max_length=500,
        description="Where the figure came from (a statement, an appraisal, an estimate). "
        "Kept on the adjustment row (encrypted) and the audit entry.",
    )


class ReconcileResult(BaseModel):
    """What the reconcile did (or, with ``dry_run``, would do). Amounts are in
    ledger sign except ``statement_balance``, which echoes the input."""

    reconciliation_id: uuid.UUID | None  # null on a dry run
    account_id: uuid.UUID
    as_of: date
    basis: Literal["posted", "pending_inclusive"]
    component: Literal["balance", "cash"]
    statement_balance: PlainDecimal
    target_balance: PlainDecimal
    ledger_balance: PlainDecimal = Field(
        description="The balance on as_of the figure is compared with, before the adjustment: "
        "the one in `basis` (the whole balance for a loan or property or a "
        "checking, savings, cash or credit-card account without a feed), or with "
        "`included_ids` cleared_balance plus included_total."
    )
    adjustment: PlainDecimal  # target_balance - ledger_balance; 0 = already in balance
    adjustment_tx_id: uuid.UUID | None  # null when nothing was (or would be) posted
    category: str | None  # where the adjustment posts; null when it is 0
    balance_today: PlainDecimal = Field(
        description="The account's balance today in the chosen `basis` (posted by default, so "
        "it can differ from the pending-inclusive balance the account shows), with the "
        "adjustment: an earlier date reconciled after a later one moves today too. With "
        "`included_ids`, today's cleared balance with the included transactions. Ledger sign."
    )
    last_reconciled_on: date = Field(
        description="The account's last reconciled date once this commits (information only)."
    )
    rows_cleared: int = Field(
        description="Transactions the reconcile marks cleared (or, with dry_run, would mark): "
        "the posted rows dated on or before as_of that no bank transaction backs (on an account no "
        "bank feeds the pending ones too), or with `included_ids` the included ones less those the "
        "bank lists as pending."
    )
    cleared_balance: PlainDecimal | None = Field(
        default=None,
        description="With `included_ids`: the account's cleared balance on as_of, before the "
        "included transactions. Ledger sign; null without a list.",
    )
    included_total: PlainDecimal | None = Field(
        default=None,
        description="With `included_ids`: the sum of the included transactions on this account. "
        "Ledger sign; null without a list.",
    )
    included_count: int | None = Field(
        default=None,
        description="With `included_ids`: how many transactions are included; null without a list.",
    )
    dry_run: bool


@router.post("/{account_id}/reconcile")
def reconcile_account(
    account_id: uuid.UUID,
    body: ReconcileRequest,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> ReconcileResult:
    """Reconcile a checking, savings, cash or credit-card account to a statement
    balance, or explicitly reconcile only a manual brokerage account's cash
    with ``component="cash"``. Never pass total brokerage value as cash.
    Holdings, awards and prices are unchanged; readbacks identify the component.

    A hand-valued asset (type ``property``) or a loan reconciles to its value
    or balance on ``as_of``: the difference posts against the system account
    ``equity.revaluation`` as a change in value (decisions 113 and 190).

    Purser compares the statement figure with its own balance on ``as_of`` in
    the chosen ``basis`` and posts ONE adjustment for the difference, dated
    ``as_of``, to the system category ``expenses.reconciliation_adjustments``
    (decision 215). The adjustment needs review until it is recategorized,
    split or accepted (``POST /transactions/{id}/accept-adjustment``), so a
    person sees it. When the register already matches, nothing is posted and
    the reconcile is still recorded. Either way an ``account.reconciled``
    event is emitted. Every posted row on the account dated on or before
    ``as_of`` that no bank transaction backs is marked cleared (``rows_cleared``);
    unmark one with ``PUT /transactions/{tx_id}/cleared``. On a checking,
    savings, cash or credit-card account no bank feeds, the figure is compared
    with the whole balance whatever ``basis`` says, and pending rows are
    marked too (decision 461). Loans and property also compare the whole
    balance, with or without a feed.

    With ``included_ids`` the caller chooses instead: the figure is compared
    with the account's cleared balance plus the transactions named, and only
    those are marked cleared (one the bank lists as pending counts and is not
    marked: it clears when the bank posts it). A dry run answers
    ``cleared_balance``, ``included_total``, ``included_count`` and the
    difference (``adjustment``) and takes no lock. An id that is not one of
    the account's not cleared transactions dated on or before ``as_of`` is a
    422 that names it, with the reason ``PUT /transactions/{id}/cleared``
    gives when it cannot be marked at all. A loan, a property or an
    investment account has no such transactions: its whole balance is
    cleared, and an empty list is the only one it takes. Naming a row still
    ``expected`` enters it, or posts one a file left uncleared.

    Any date, any number of times: the same date again posts whatever
    difference remains, so a retry of the same figure posts nothing. An
    entry dated ``as_of`` moves every later day, so reconcile oldest first;
    ``balance_today`` shows the effect. To undo one, void its adjustment (a
    property's or a loan's value change: reverse it). Refused (422) only for
    bad input, a future date or a closed account."""
    if body.dry_run:
        consistent_read(session)
    try:
        outcome = reconciliation.reconcile(
            session,
            account_id=account_id,
            as_of=body.as_of,
            statement_balance=body.statement_balance,
            component=body.component,
            basis=body.basis,
            included_ids=body.included_ids,
            dry_run=body.dry_run,
            token=token,
            note=body.note,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if not outcome.dry_run:
        session.commit()
        if outcome.cleared:
            # What it marked leaves the open sides now, not tonight: a first
            # reconcile can mark an account's whole history.
            background_tasks.add_task(clearing_open.settle)
    included = outcome.included
    return ReconcileResult(
        reconciliation_id=outcome.reconciliation_id,
        account_id=outcome.account_id,
        as_of=outcome.as_of,
        basis=outcome.basis,
        component=outcome.component,
        statement_balance=outcome.statement_balance,
        target_balance=outcome.target_balance,
        ledger_balance=outcome.ledger_balance,
        adjustment=outcome.adjustment,
        adjustment_tx_id=outcome.adjustment_tx_id,
        category=outcome.category_path,
        balance_today=outcome.balance_today,
        last_reconciled_on=outcome.last_reconciled_on,
        rows_cleared=len(outcome.cleared),
        cleared_balance=included.cleared_balance if included else None,
        included_total=included.total if included else None,
        included_count=len(included.items) if included else None,
        dry_run=outcome.dry_run,
    )


class OnlineBalanceOut(BaseModel):
    """The bank's latest balance for the account, ready to reconcile to."""

    balance: PlainDecimal = Field(description="In ledger sign: a card is negative when owed.")
    statement_balance: PlainDecimal = Field(
        description="The same figure as a statement shows it (a card: the amount owed): what "
        "`statement_balance` of `POST /accounts/{id}/reconcile` takes."
    )
    balance_date: date = Field(
        description="The ledger day of the balance, today at the latest: the `as_of` to use."
    )
    includes_pending: bool = Field(
        description="Whether the bank's balance counts its pending transactions, by the "
        "account's setting or, without one, its sync history."
    )


class NotClearedItemOut(BaseModel):
    transaction_id: uuid.UUID
    date: date
    amount: PlainDecimal = Field(description="The movement on this account, in ledger sign.")
    kind: Literal[
        "pending_at_bank", "transfer", "split", "scheduled", "manual_transaction", "transaction"
    ]
    kind_label: str = Field(
        description="The kind in words: Pending at the bank, Transfer, Split, Scheduled "
        "transaction, Manual transaction or Transaction."
    )
    payee: str | None
    transfer_account: str | None = Field(
        description="A transfer's other account, by name; null for anything else."
    )
    memo: str | None = Field(description="The person's own note.")
    description: str | None = Field(description="The bank's text.")


class NotClearedOut(BaseModel):
    """An account's not cleared transactions, for a reconcile that chooses
    among them. Amounts are in ledger sign."""

    account_id: uuid.UUID
    currency: str
    as_of: date
    cleared_balance: PlainDecimal = Field(
        description="The account's balance on as_of without the transactions listed."
    )
    online_balance: OnlineBalanceOut | None = Field(
        description="Null when the account has no bank feed or its latest sync has no usable "
        "balance; reconcile to a statement then."
    )
    items: list[NotClearedItemOut] = Field(description="Newest first, all of them.")


@router.get(
    "/{account_id}/not-cleared",
    dependencies=[
        disclose(
            Emits(
                payee=True,
                description=("items[].memo", "items[].description"),
                amount=("items[].amount",),
            )
        )
    ],
)
@live(*FINANCE, FEEDS)
def not_cleared(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    as_of: Annotated[
        date | None,
        Query(
            description="only transactions dated on or before this day; defaults to the online "
            "balance's date, or to today without one; a future day is refused"
        ),
    ] = None,
) -> NotClearedOut:
    """What a reconcile can include (decision 457): the account's not cleared
    transactions dated on or before ``as_of``, the cleared balance without
    them, and the bank's latest balance. The transactions are the register's
    Not cleared view and every transaction the bank lists as pending, whether
    or not its balance counts pendings. On a checking, savings, cash or
    credit-card account no bank feeds they are all that nobody has marked
    cleared, and the rows a file left uncleared (decision 461). A loan, a
    property or an investment account lists none. Pass the ids the bank's
    figure includes to ``POST /accounts/{id}/reconcile`` as ``included_ids``.
    An account never reconciled has a null ``last_reconciled_on``
    (``GET /accounts/{id}``)."""
    consistent_read(session)
    try:
        found = reconciliation.not_cleared(session, account_id, as_of)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    online = found.online
    return NotClearedOut(
        account_id=found.account.id,
        currency=found.account.currency.strip(),
        as_of=found.as_of,
        cleared_balance=found.cleared_balance,
        online_balance=OnlineBalanceOut(
            balance=online.balance,
            statement_balance=reconciliation.to_statement_sign(found.account.type, online.balance),
            balance_date=online.on,
            includes_pending=online.includes_pending,
        )
        if online is not None
        else None,
        items=[
            NotClearedItemOut(
                transaction_id=item.row.stable_id,
                date=item.row.date,
                amount=item.amount,
                kind=item.kind,
                kind_label=reconciliation.KIND_LABELS[item.kind],
                payee=item.row.payee.name if item.row.payee else None,
                transfer_account=item.transfer_account,
                memo=item.memo,
                description=item.row.description,
            )
            for item in found.items
        ],
    )


class StartingBalanceRequest(BaseModel):
    dry_run: bool = Field(
        default=False,
        description="Return exactly what the call would do, refusals included, without "
        "writing anything.",
    )
    reset: bool = Field(
        default=False,
        description="Set an existing starting balance again in place, counting the ledger as "
        "it is now (what a void Purser could not judge asks for).",
    )


class StartingBalanceResult(BaseModel):
    """An account's starting balance from the bank, after the call (or, with
    ``dry_run``, what it would be). Amounts are in ledger sign: a card is
    negative when money is owed."""

    account_id: uuid.UUID
    # set: this call gave the account one. unchanged: it already had this one.
    # removed: this call took it out. none: there was none to remove.
    status: Literal["set", "unchanged", "removed", "none"]
    amount: PlainDecimal  # the entry's amount; 0 = the ledger already agreed, nothing posted
    entry_date: date | None  # the day before the account's earliest row; null = nothing posted
    basis: Literal["posted_only", "pending_inclusive"] | None
    bank_balance: PlainDecimal | None  # the bank's reported balance it is derived from
    bank_balance_date: date | None
    transaction_id: uuid.UUID | None
    dry_run: bool

    @classmethod
    def from_outcome(cls, outcome: starting_balance.Outcome) -> "StartingBalanceResult":
        return cls(
            account_id=outcome.account.id,
            status=outcome.status,
            amount=outcome.amount,
            entry_date=outcome.entry_date,
            basis=outcome.basis,
            bank_balance=outcome.reported,
            bank_balance_date=outcome.balance_date,
            transaction_id=outcome.transaction_id,
            dry_run=outcome.dry_run,
        )


_STARTING_BALANCE_REFUSED = {
    "description": "The bank's balance cannot be used. `detail.code` names why: "
    "`account_type` (not a checking, savings, cash or credit-card account), `not_connected`, "
    "`connection_disabled`, `account_closed`, `no_snapshot`, `account_missing`, "
    "`ambiguous_account`, `no_bank_balance`, `currency_mismatch`, "
    "`stale_balance` (sync the connection first)."
}


def _starting_balance_refusal(exc: starting_balance.StartingBalanceError) -> HTTPException:
    return HTTPException(422, detail={"code": exc.code, "message": str(exc)})


@router.post("/{account_id}/starting-balance", responses={422: _STARTING_BALANCE_REFUSED})
def set_starting_balance(
    account_id: uuid.UUID, body: StartingBalanceRequest, token: WriteToken, session: DbSession
) -> StartingBalanceResult:
    """Start a bank-fed checking, savings, cash or credit-card account from
    the balance its bank reported in the latest sync (decision 123).

    A bank feed delivers about three months of transactions and no balance
    from before them. Purser posts ONE entry for the difference between the
    bank's balance and the account's ledger, against the system account
    ``equity.opening_balances`` (neither income nor spending), dated the day
    before the account's earliest transaction. It chooses the date, the sign
    and the basis; the caller passes none of them.

    Purser then keeps the entry in step: when older history arrives (an
    import, a backfill), it gives way by exactly those rows, so no balance on
    or after the account's first feed transaction changes. It is not a
    reconciliation: none is recorded.

    Safe to repeat: an account that has one is answered with it (``status:
    unchanged``). Mapping a new account in the UI does this by default.

    ``reset: true`` sets an existing one again in place, from the bank's
    latest balance and the ledger as it is now (decision 174): the remedy a
    void names when it cannot tell what the starting balance counted."""
    try:
        call = starting_balance.reset_from_bank if body.reset else starting_balance.set_from_bank
        outcome = call(
            session, account_id=account_id, actor_token_id=token.id, dry_run=body.dry_run
        )
    except starting_balance.StartingBalanceError as exc:
        raise _starting_balance_refusal(exc) from exc
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if not outcome.dry_run:
        session.commit()
    return StartingBalanceResult.from_outcome(outcome)


@router.delete("/{account_id}/starting-balance")
def remove_starting_balance(
    account_id: uuid.UUID,
    token: WriteToken,
    session: DbSession,
    dry_run: Annotated[bool, Query()] = False,
) -> StartingBalanceResult:
    """Take an account's starting balance out again: the entry is reversed to
    zero and Purser stops keeping it. ``status: none`` when there was none."""
    try:
        outcome = starting_balance.remove(
            session,
            account_id=account_id,
            actor_token_id=token.id,
            dry_run=dry_run,
        )
    except starting_balance.StartingBalanceError as exc:
        raise _starting_balance_refusal(exc) from exc
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if not outcome.dry_run:
        session.commit()
    return StartingBalanceResult.from_outcome(outcome)


@categories_router.get("", dependencies=[disclose(NOTHING)])
@live(LEDGER)
def list_categories(token: ReadToken, session: DbSession) -> list[AccountOut]:
    # Categories only: a system virtual account (equity.securities, the other
    # side of a trade's cash, decision 103) is not one anyone picks.
    accounts = session.execute(
        select(Account)
        .where(Account.is_virtual.is_(True), Account.type.in_(ledger.CATEGORY_TYPES))
        .order_by(Account.path)
    ).scalars()
    redacted = security.withholds_external_ids(token.kind, token.scopes)
    return [AccountOut.from_model(a, redacted=redacted) for a in accounts]


@categories_router.post("", status_code=status.HTTP_201_CREATED)
def create_category(body: AccountCreate, token: WriteToken, session: DbSession) -> AccountOut:
    if body.type not in ledger.CATEGORY_TYPES:
        raise HTTPException(422, "type must be category_expense | category_income")
    try:
        account = ledger.create_account(
            session,
            name=body.name,
            type_=body.type,
            parent_id=body.parent_id,
            path=body.path,
            currency=body.currency,
            description=body.description,
            actor_token_id=token.id,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return AccountOut.from_model(account, redacted=False)


@categories_router.patch("/{category_id}")
def update_category(
    category_id: uuid.UUID, body: CategoryUpdate, token: WriteToken, session: DbSession
) -> AccountOut:
    """Rename or re-describe a category (descriptions steer the classifier)."""
    try:
        account = ledger.update_category(
            session,
            category_id=category_id,
            name=body.name,
            description=body.description,
            actor_token_id=token.id,
        )
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()
    return AccountOut.from_model(account, redacted=False)


@categories_router.delete("/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_category(category_id: uuid.UUID, token: WriteToken, session: DbSession) -> None:
    """Delete an UNUSED category (no children, postings, schedule templates,
    budget lines or rules). 422 says what uses it, naming the budgets or the
    rules. A deleted rule does not count: it loses its category. Used
    categories are ledger history — rename instead."""
    try:
        ledger.delete_category(session, category_id=category_id, actor_token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()


@categories_router.get("/{subtree}/rollup", dependencies=[disclose(NOTHING)])
@live(LEDGER, SCHEDULES)
def category_rollup(
    subtree: str,
    token: ReadToken,
    session: DbSession,
    start: Annotated[date | None, Query()] = None,
    end: Annotated[date | None, Query()] = None,
) -> RollupOut:
    """Spending rollup over a category subtree — a single indexed ltree query."""
    try:
        result = ledger.category_rollup(session, subtree=subtree, start=start, end=end)
    except ledger.LedgerError as exc:  # a malformed subtree path (#214)
        raise _handle(exc) from exc
    return RollupOut(
        path=result["path"],
        total=result["total"],
        transaction_count=result["transaction_count"],
        start=start,
        end=end,
        balance_adjustments=result["balance_adjustments"],
    )
