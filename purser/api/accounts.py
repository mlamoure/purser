"""Accounts & categories API (hybrid ledger: categories are virtual accounts)."""

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import assets, balances, clock, ledger, networth, reconciliation, starting_balance
from purser.admin import security
from purser.admin.auth import ReadToken, WriteToken
from purser.api.disclosure import NOTHING, Emits, disclose
from purser.api.spending import BalanceAdjustmentsOut
from purser.db import get_session
from purser.feed.snapshot import BankSnapshot, account_snapshot
from purser.models import Account, ApiToken

DbSession = Annotated[Session, Depends(get_session)]

router = APIRouter(prefix="/accounts", tags=["accounts"])
categories_router = APIRouter(prefix="/categories", tags=["categories"])


class ReconciliationOut(BaseModel):
    """A recorded reconciliation (issue #268), re-checked against the ledger
    when it is read — so a backdated import, edit or replay that moved the
    balance on ``as_of`` shows up here as a nonzero ``difference`` instead of
    leaving the reconciled-through marker silently wrong.

    ``statement_balance`` is the figure as the statement shows it (positive =
    money held; for a credit card, the amount owed). Every other amount is in
    ledger sign (a card is negative when owed)."""

    id: uuid.UUID
    as_of: date
    basis: Literal["posted", "pending_inclusive"]
    component: Literal["balance", "cash"]
    statement_balance: Decimal
    target_balance: Decimal  # the statement figure in ledger sign
    adjustment: Decimal  # what Purser posted to reach the target; 0 = it already matched
    adjustment_tx_id: uuid.UUID | None
    # Its acceptance (decision 141): until then, while the adjustment still
    # books to expenses.reconciliation_adjustments, it needs review.
    adjustment_accepted_at: datetime | None = None
    adjustment_accepted_by: uuid.UUID | None = None
    created_at: datetime
    # Live check, computed on read:
    ledger_balance: Decimal  # the balance on as_of in this basis NOW
    difference: Decimal  # ledger_balance - target_balance; 0 = still reconciled
    in_balance: bool

    @classmethod
    def from_check(cls, c: reconciliation.Check) -> "ReconciliationOut":
        row = c.reconciliation
        return cls(
            id=row.id,
            as_of=row.as_of,
            basis=row.basis,
            component=c.component,
            statement_balance=c.statement_balance,
            target_balance=row.target_balance,
            adjustment=row.adjustment,
            adjustment_tx_id=row.adjustment_tx_id,
            adjustment_accepted_at=row.adjustment_accepted_at,
            adjustment_accepted_by=row.adjustment_accepted_by,
            created_at=row.created_at,
            ledger_balance=c.ledger_balance,
            difference=c.difference,
            in_balance=c.in_balance,
        )


DriftBasis = Literal["pending_inclusive", "posted_only"]


def _drift_basis(value: str | None) -> DriftBasis | None:
    """The stored pin as the response Literal (the DB CHECK admits only these
    two values; anything else reads as no pin)."""
    if value == "pending_inclusive":
        return "pending_inclusive"
    if value == "posted_only":
        return "posted_only"
    return None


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
    money_put_in: Decimal | None = None
    gain: Decimal | None = None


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
    min_balance: Decimal | None
    # The day a credit card's statement closes (#674, decision 136); null for
    # every other account and for a card without one.
    statement_close_day: int | None = None
    # Lifecycle (DESIGN §3.4): hidden_at drops it from the default listing;
    # closed_at makes it read-only. Both are always null for categories.
    hidden_at: datetime | None
    closed_at: datetime | None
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
    balance: Decimal | None = None
    # Valuation overlay (DESIGN §8, decision 42): open loan accounts
    # report their latest valuation as `balance` (method "valuation",
    # `balance_as_of` = the valuation date); everything else reports the
    # postings sum (method "postings"). `postings_balance` carries the
    # postings sum alongside a valuation so flows that operate on postings
    # (the close panel's balancing adjustment) keep seeing it.
    balance_method: str | None = None
    balance_as_of: date | None = None
    postings_balance: Decimal | None = None
    # Reconciliation (issue #268): the latest reconciled date, and that
    # reconciliation re-checked against the ledger now. Never one without the
    # other — a marker shown without its check could be silently stale.
    reconciled_through: date | None = None
    reconciliation: ReconciliationOut | None = None
    # Hand-valued assets (#567): what the asset is, and — with balances — its
    # equity (value plus the open loans it secures, ledger sign) and those
    # loans. On a loan, the asset that secures it.
    asset: AssetOut | None = None
    equity: Decimal | None = None
    secured_loan_ids: list[uuid.UUID] = []
    secured_by_id: uuid.UUID | None = None
    created_at: datetime

    @classmethod
    def from_model(
        cls,
        a: Account,
        *,
        redacted: bool,
        balance: Decimal | None = None,
        balance_method: str | None = None,
        balance_as_of: date | None = None,
        postings_balance: Decimal | None = None,
        reconciliation: ReconciliationOut | None = None,
        asset: AssetOut | None = None,
        equity: Decimal | None = None,
        secured_loan_ids: list[uuid.UUID] | None = None,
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
            min_balance=a.min_balance,
            statement_close_day=a.statement_close_day,
            hidden_at=a.hidden_at,
            closed_at=a.closed_at,
            feed_start=a.feed_start,
            feed_invert=a.feed_invert,
            drift_basis_override=_drift_basis(a.drift_basis_override),
            holdings_source="manual" if a.holdings_source == "manual" else "feed",
            feed_balance_is_cash=a.feed_balance_is_cash,
            balance_true_up=a.balance_true_up,
            balance=balance,
            balance_method=balance_method,
            balance_as_of=balance_as_of,
            postings_balance=postings_balance,
            reconciled_through=a.reconciled_through,
            reconciliation=reconciliation,
            asset=asset,
            equity=equity,
            secured_loan_ids=secured_loan_ids or [],
            secured_by_id=a.secured_by_id,
            created_at=a.created_at,
        )


_MIN_BALANCE_HELP = (
    "The account's floor, in ledger sign: the nightly forecast scan emits "
    "`forecast.shortfall` when the 30-day projection drops below it (e.g. `500.00` "
    "to be warned before checking goes under $500; a credit card, negative when "
    "owed, takes a negative floor such as `-4500.00`). Checking, savings, cash and "
    "credit-card accounts only (422 otherwise); at most 4 decimal places."
)


class AccountCreate(BaseModel):
    name: str
    type: str
    parent_id: uuid.UUID | None = None
    path: str | None = None
    currency: str = Field(default="USD", min_length=3, max_length=3)
    external_id: str | None = None
    min_balance: Decimal | None = Field(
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


class CategoryUpdate(BaseModel):
    """Name + description only — no path/re-parenting (ltree cascade and
    schedule templates make that a separate feature)."""

    name: str | None = Field(default=None, min_length=1)
    description: str | None = None


class AccountUpdate(BaseModel):
    """Rename / re-describe / hide / move a real account (DESIGN §3.4).
    ``hidden`` toggles the display-only ``hidden_at`` timestamp; ``path``
    moves the account and everything beneath it (decision 72).

    ``feed_start`` (§7.1, decision 40) is admin-only: explicit null clears,
    absent leaves unchanged (model_fields_set distinguishes the two).
    ``feed_invert`` (§7.1, decision 43) is admin-only feed configuration
    too; a plain bool, so absent/None simply leaves it unchanged.
    ``drift_basis_override`` (§7.3, decision 83) is admin-only as well, with
    ``feed_start``'s explicit-null-clears rule. ``holdings_source`` (§8,
    decision 88) and ``feed_balance_is_cash`` (§7.3, decision 103) are
    admin-only too; absent/None leaves them unchanged. ``min_balance`` (§3.4,
    #466) is write scope, with the explicit-null-clears rule."""

    name: str | None = Field(default=None, min_length=1)
    description: str | None = None
    hidden: bool | None = None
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
    min_balance: Decimal | None = Field(
        default=None,
        decimal_places=4,
        max_digits=20,
        description=_MIN_BALANCE_HELP + " An explicit null clears the floor, and the "
        "account leaves the shortfall scan; absent leaves it unchanged. Write scope.",
    )
    statement_close_day: int | None = Field(
        default=None,
        ge=1,
        le=31,
        description="A credit card only (422 otherwise): the day of the month its statement "
        "closes, 1..31 (a day past a month's end means that month's last day). Payments to "
        "the card whose schedule sets payment_amount are then sized from the statement "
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
        "(equity.securities) for the difference, so a buy row the broker never sent cannot "
        "leave the account overstated. On by default; false stops future adjustments (past "
        "ones stay). Absent leaves it unchanged. Write scope.",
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
    # Optional: only needed when the account carries a nonzero live balance.
    # Path or UUID of a category; the default path is auto-created if absent.
    adjustment_category: str | None = None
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
    total: Decimal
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
    """`reconciliation` kwargs for reconciled accounts: the latest one, re-checked
    against the ledger (one batched query for any number of accounts)."""
    return {
        account_id: {"reconciliation": ReconciliationOut.from_check(c)}
        for account_id, c in reconciliation.latest_checks(session, accounts).items()
    }


def _balance_fields(
    session: Session, accounts: list[Account], *, all_accounts: bool = False
) -> dict[uuid.UUID, dict[str, object]]:
    """Per-account `from_model` balance kwargs: postings sum everywhere,
    replaced by the latest valuation for open loans (decision 42),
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
    """One real account with its balance fields and reconciliation check."""
    fields = _balance_fields(session, [account])
    reconciled = _reconciliation_fields(session, [account])
    asset = _asset_fields(session, [account], fields)
    return AccountOut.from_model(
        account,
        redacted=security.withholds_external_ids(token.kind, token.scopes),
        **fields[account.id],  # type: ignore[arg-type]
        **reconciled.get(account.id, {}),  # type: ignore[arg-type]
        **asset.get(account.id, {}),  # type: ignore[arg-type]
    )


@router.get("", dependencies=[disclose(NOTHING)])
def list_accounts(
    token: ReadToken,
    session: DbSession,
    include_balances: Annotated[bool, Query()] = False,
    include_virtual: Annotated[bool, Query()] = False,
    include_hidden: Annotated[bool, Query()] = False,
    include_closed: Annotated[bool, Query()] = False,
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
    return [
        AccountOut.from_model(
            a,
            redacted=redacted,
            **fields.get(a.id, {}),  # type: ignore[arg-type]
            **reconciled.get(a.id, {}),  # type: ignore[arg-type]
            **asset.get(a.id, {}),  # type: ignore[arg-type]
        )
        for a in accounts
    ]


class AccountDetailOut(AccountOut):
    # Detail reads include bank truth under the same scope as transactions.
    # Lists stay compact and do not decrypt a feed once per account.
    bank_snapshot: BankSnapshot


@router.get("/{account_id}", dependencies=[disclose(NOTHING)])
def get_account(account_id: uuid.UUID, token: ReadToken, session: DbSession) -> AccountDetailOut:
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return AccountDetailOut(
        **_account_out(session, account, token).model_dump(),
        bank_snapshot=account_snapshot(session, account),
    )


class StatementOut(BaseModel):
    close: date = Field(description="the statement's closing date")
    owed: Decimal = Field(description="the balance owed at the close, posted rows only")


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
    (decision 37: chain-head pending+posted register semantics), or the
    latest valuation for open loan accounts (decision 42)."""

    account_id: uuid.UUID
    path: str
    as_of: date
    balance: Decimal
    method: str  # "postings" | "valuation" | "postings+holdings"
    currency: str
    bank_snapshot: BankSnapshot


@router.get("/{account_id}/balance", dependencies=[disclose(NOTHING)])
def balance_as_of(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    as_of: Annotated[date | None, Query(description="defaults to the ledger day")] = None,
) -> BalanceAsOf:
    """Balance at end of ``as_of``. Open loan accounts answer with
    their latest valuation at or before that date (decision 42); open
    brokerage accounts add their latest holdings market value on top of the
    postings basis (decision 50); everything else answers from the stored
    running balances (decision 37), never recomputed. 0 before first
    activity; closed accounts answer for their whole history. ``bank_snapshot``
    is the latest archived bank report, not a historical snapshot at ``as_of``;
    its comparison uses live postings over all recorded dates."""
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.is_virtual:
        raise HTTPException(422, f"{account.path} is a category; balances apply to real accounts")
    effective = as_of or clock.ledger_today()
    balance, method, _overlay_as_of = networth.account_balance_at(session, account, effective)
    return BalanceAsOf(
        account_id=account.id,
        path=account.path,
        as_of=effective,
        balance=balance,
        method=method,
        currency=account.currency.strip(),
        bank_snapshot=account_snapshot(session, account),
    )


class BalancePoint(BaseModel):
    date: date
    balance: Decimal
    # Absent when the request withholds amounts: the series then has one
    # end-of-day point per day (a per-change series gives each amount away).
    delta: Decimal | None = None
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
    # Always "postings": a holdings or valuation overlay has no per-change
    # grain. The reported balance over time is /balance/history.
    method: str
    opening: Decimal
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
    cash, a loan's its postings. A holdings market value or a valuation has
    no per-transaction grain; for the balance the account reports day by
    day (holdings added, valuations used), read ``/balance/history``.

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
    balance: Decimal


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
    method: str  # "postings" | "valuation" | "postings+holdings"
    interval_days: int
    points: list[HistoryPoint]
    current: Decimal
    change: Decimal
    change_pct: Decimal | None
    low: HistoryPoint | None
    high: HistoryPoint | None
    first_activity: date | None


ChartRange = Literal["1m", "3m", "6m", "ytd", "1y", "5y", "all"]
_RANGE_DAYS: dict[str, int] = {"1m": 30, "3m": 91, "6m": 182, "1y": 365, "5y": 1826}


@router.get("/{account_id}/balance/history", dependencies=[disclose(NOTHING)])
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
    balance (holdings added for brokerage, valuations for loans) on dates
    sampled across the window — daily for a year at the default cap,
    weekly for five. ``start`` clamps forward to the account's first
    activity. ``change``, ``change_pct`` and the extremes are computed
    server-side. For every stored change of the postings basis, use
    ``/balance/series``."""
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if account.is_virtual:
        raise HTTPException(422, f"{account.path} is a category; balances apply to real accounts")
    window_end = end or clock.ledger_today()
    label: str | None = None if start is not None else range_
    if start is not None:
        window_start = start
    elif range_ == "ytd":
        window_start = window_end.replace(month=1, day=1)
    elif range_ == "all":
        first = networth.account_first_activity(session, account)
        window_start = min(first, window_end) if first else window_end
    else:
        window_start = window_end - timedelta(days=_RANGE_DAYS[range_])
    if window_end < window_start:
        raise HTTPException(422, "end must be >= start")

    history = networth.account_balance_history(
        session, account, start=window_start, end=window_end, max_points=max_points
    )

    def point(p: tuple[date, Decimal] | None) -> HistoryPoint | None:
        return HistoryPoint(date=p[0], balance=p[1]) if p is not None else None

    return BalanceHistoryOut(
        account_id=account.id,
        path=account.path,
        currency=account.currency.strip(),
        range=label,
        start=history.start,
        end=history.end,
        method=history.method,
        interval_days=history.interval_days,
        points=[HistoryPoint(date=d, balance=b) for d, b in history.points],
        current=history.current,
        change=history.change,
        change_pct=history.change_pct,
        low=point(history.low),
        high=point(history.high),
        first_activity=history.first_activity,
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


@router.patch("/{account_id}", responses={409: _PATH_CONFLICT})
def update_account(
    account_id: uuid.UUID,
    body: AccountUpdate,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> AccountOut:
    """Rename / re-describe / hide / move a real account, or set its floor.

    ``min_balance`` sets (or, with null, clears) the floor the nightly
    forecast scan checks; the next scan uses it. A new ``path`` moves the
    account and every account beneath it, keeping their relative paths; the
    move is audited (`account.move`) and emits `account.moved`. Balances and
    history are unaffected: transactions point at accounts by id."""
    # feed_start/feed_invert/drift_basis_override/holdings_source are feed
    # configuration — admin, like connect/discovered/map (§7.1); rename/
    # describe/hide stay write-scope. Field-conditional check because they
    # ride the existing account-update surface (#154). holdings_source changes
    # what the importer writes (decision 88), exactly like feed_start.
    feed_start_set = "feed_start" in body.model_fields_set
    feed_invert_set = "feed_invert" in body.model_fields_set
    drift_basis_set = "drift_basis_override" in body.model_fields_set
    holdings_source_set = "holdings_source" in body.model_fields_set
    min_balance_set = "min_balance" in body.model_fields_set
    cash_flag_set = "feed_balance_is_cash" in body.model_fields_set
    if (
        feed_start_set or feed_invert_set or drift_basis_set or holdings_source_set or cash_flag_set
    ) and not security.is_admin(token.scopes):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "requires scope: admin")
    try:
        account = ledger.update_account(
            session,
            account_id=account_id,
            name=body.name,
            description=body.description,
            hidden=body.hidden,
            feed_start=body.feed_start,
            feed_start_set=feed_start_set,
            feed_invert=body.feed_invert,
            drift_basis_override=body.drift_basis_override,
            drift_basis_override_set=drift_basis_set,
            holdings_source=body.holdings_source,
            min_balance=body.min_balance,
            min_balance_set=min_balance_set,
            feed_balance_is_cash=body.feed_balance_is_cash,
            balance_true_up=body.balance_true_up,
            path=body.path,
            statement_close_day=body.statement_close_day,
            statement_close_day_set="statement_close_day" in body.model_fields_set,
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


@router.post("/{account_id}/reopen")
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
    statement_balance: Decimal = Field(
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
        "'current balance' many banks show).",
    )
    dry_run: bool = Field(
        default=False,
        description="Return exactly what the call would do — the same computation, "
        "conflicts included — without writing anything.",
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

    reconciliation_id: uuid.UUID | None  # null on a dry run of a new reconciliation
    account_id: uuid.UUID
    as_of: date
    basis: Literal["posted", "pending_inclusive"]
    component: Literal["balance", "cash"]
    statement_balance: Decimal
    target_balance: Decimal
    ledger_balance: Decimal  # the balance on as_of in this basis before the adjustment
    adjustment: Decimal  # target_balance - ledger_balance; 0 = already in balance
    adjustment_tx_id: uuid.UUID | None  # null when nothing was (or would be) posted
    category: str | None  # where the adjustment posts; null when it is 0
    reconciled_through: date | None
    created: bool  # this call recorded a new reconciliation
    dry_run: bool


_RECONCILE_CONFLICT = {
    "description": "The request contradicts a recorded reconciliation. `detail.code` is "
    "`reconciliation_moved` (this exact reconciliation is recorded, but the ledger balance "
    "on that date has changed since — `detail.difference` = ledger minus target), "
    "`reconciliation_conflict` (a different balance or basis is recorded for that date), or "
    "`reconciliation_out_of_order` (the date is before the account's latest reconciliation)."
}


@router.post("/{account_id}/reconcile", responses={409: _RECONCILE_CONFLICT})
def reconcile_account(
    account_id: uuid.UUID, body: ReconcileRequest, token: WriteToken, session: DbSession
) -> ReconcileResult:
    """Reconcile a checking, savings, cash or credit-card account to a statement
    balance, or explicitly reconcile only a manual brokerage account's cash
    with ``component="cash"``. Never pass total brokerage value as cash.
    Holdings, awards and prices are unchanged; readbacks identify the component.

    A hand-valued asset (type ``property``) reconciles to its value on
    ``as_of``: the difference posts against the system account
    ``equity.revaluation`` as a change in value (decision 113).

    Purser compares the statement figure with its own balance on ``as_of`` in
    the chosen ``basis`` and posts ONE adjustment for the difference, dated
    ``as_of``, to the system category ``expenses.reconciliation_adjustments``.
    The adjustment needs review until it is recategorized, split or accepted
    (``POST /transactions/{id}/accept-adjustment``), so a person sees it. When the ledger
    already matches, nothing is posted and the clean reconcile is still
    recorded. Either way ``reconciled_through`` advances and an
    ``account.reconciled`` event is emitted.

    Safe to retry: the same date, balance and basis returns ``created: false``
    while the ledger still matches, and 409 ``reconciliation_moved`` with the
    difference once a backdated change has moved it. ``GET /accounts/{id}``
    and ``GET /accounts/{id}/reconciliations`` re-check recorded
    reconciliations the same way on every read."""
    try:
        outcome = reconciliation.reconcile(
            session,
            account_id=account_id,
            as_of=body.as_of,
            statement_balance=body.statement_balance,
            component=body.component,
            basis=body.basis,
            dry_run=body.dry_run,
            token=token,
            note=body.note,
        )
    except reconciliation.ReconciliationConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail) from exc
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if not outcome.dry_run:
        session.commit()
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
        reconciled_through=outcome.reconciled_through,
        created=outcome.created,
        dry_run=outcome.dry_run,
    )


@router.get("/{account_id}/reconciliations", dependencies=[disclose(NOTHING)])
def list_reconciliations(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
) -> list[ReconciliationOut]:
    """An account's reconciliations, newest first, each re-checked against the
    ledger now: ``in_balance`` is false (and ``difference`` nonzero) when a
    later write changed the balance on that date."""
    try:
        account = ledger.get_account(session, account_id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    return [
        ReconciliationOut.from_check(c)
        for c in reconciliation.history(session, account.id, limit=limit)
    ]


class StartingBalanceRequest(BaseModel):
    dry_run: bool = Field(
        default=False,
        description="Return exactly what the call would do, refusals included, without "
        "writing anything.",
    )
    reset: bool = Field(
        default=False,
        description="Set an existing starting balance again in place, counting the ledger as "
        "it is now (what a void Purser could not judge asks for). Refused, changing nothing, on "
        "a reconciled account when the figure would move.",
    )


class StartingBalanceResult(BaseModel):
    """An account's starting balance from the bank, after the call (or, with
    ``dry_run``, what it would be). Amounts are in ledger sign: a card is
    negative when money is owed."""

    account_id: uuid.UUID
    # set: this call gave the account one. unchanged: it already had this one.
    # removed: this call took it out. none: there was none to remove.
    status: Literal["set", "unchanged", "removed", "none"]
    amount: Decimal  # the entry's amount; 0 = the ledger already agreed, nothing posted
    entry_date: date | None  # the day before the account's earliest row; null = nothing posted
    basis: Literal["posted_only", "pending_inclusive"] | None
    bank_balance: Decimal | None  # the bank's reported balance it is derived from
    bank_balance_date: date | None
    transaction_id: uuid.UUID | None
    dry_run: bool
    # A forced removal on a reconciled account (``force=true``): the balance
    # that reconciliation recorded moved, so it now reads stale.
    reconciliation_affected: bool = False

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
            reconciliation_affected=outcome.reconciliation_affected,
        )


_STARTING_BALANCE_REFUSED = {
    "description": "The bank's balance cannot be used. `detail.code` names why: "
    "`account_type` (not a checking, savings, cash or credit-card account), `not_connected`, "
    "`connection_disabled`, `account_closed`, `no_snapshot`, `account_missing`, "
    "`ambiguous_account`, `no_bank_balance`, `currency_unknown`, `currency_mismatch`, "
    "`stale_balance` (sync the connection first) or `reconciled` (the account is reconciled "
    "to a statement and differs from the bank; reconcile a later statement instead)."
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
    reconciliation: no claim is recorded and ``reconciled_through`` does not
    move.

    Safe to repeat: an account that has one is answered with it (``status:
    unchanged``). Mapping a new account in the UI does this by default.

    ``reset: true`` sets an existing one again in place, from the bank's
    latest balance and the ledger as it is now (decision 174): the remedy a
    void names when it cannot tell what the starting balance counted. It is
    checked first and refused (422 ``reconciled``) before anything changes
    on a reconciled account when the figure would move."""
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
    force: Annotated[bool, Query()] = False,
) -> StartingBalanceResult:
    """Take an account's starting balance out again: the entry is reversed to
    zero and Purser stops keeping it. ``status: none`` when there was none.
    Refused (422 ``reconciled``), changing nothing, on a reconciled account:
    removing it would move the reconciled balance and a new one could not be
    set; ``POST`` with ``reset: true`` sets it again in place instead.
    ``force=true`` removes it anyway (decision 61) and answers
    ``reconciliation_affected: true``: that reconciliation now reads stale."""
    try:
        outcome = starting_balance.remove(
            session,
            account_id=account_id,
            actor_token_id=token.id,
            dry_run=dry_run,
            force=force,
        )
    except starting_balance.StartingBalanceError as exc:
        raise _starting_balance_refusal(exc) from exc
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    if not outcome.dry_run:
        session.commit()
    return StartingBalanceResult.from_outcome(outcome)


@categories_router.get("", dependencies=[disclose(NOTHING)])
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
    """Delete an UNUSED category (no children, postings, schedule templates
    or budget lines). Used categories are ledger history — rename instead."""
    try:
        ledger.delete_category(session, category_id=category_id, actor_token_id=token.id)
    except ledger.LedgerError as exc:
        raise _handle(exc) from exc
    session.commit()


@categories_router.get("/{subtree}/rollup", dependencies=[disclose(NOTHING)])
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


# ---------------------------------------------------------------------------
# Share movements held for review (#688 slice 2, decision 183)
# ---------------------------------------------------------------------------


class ShareMovementBriefOut(BaseModel):
    """A share movement a provider stated (Plaid's investment transactions)."""

    id: uuid.UUID
    kind: str
    occurred_on: date
    posted_on: date
    symbol: str
    quantity: Decimal
    amount: Decimal | None = Field(
        default=None, description="The provider's cash amount, ledger sign, as stated."
    )
    provider_type: str | None = None
    provider_subtype: str | None = None


class ShareMovementResolutionOut(BaseModel):
    action: str
    cancels_id: uuid.UUID | None = None


class ShareMovementReviewOut(ShareMovementBriefOut):
    """A movement held for a person: `review` says why (`unresolved_cancel`,
    `type_missing`, `type_unknown`, `no_security`, `amount_sign`); `actions`
    what it may be resolved as; `candidates`, for a cancellation, the
    movements it may name."""

    review: str
    actions: list[str]
    candidates: list[ShareMovementBriefOut] = []
    # Resolved already (listed with `include_resolved`): the current
    # resolution, which a person may change (`change: true`).
    resolution: ShareMovementResolutionOut | None = None


class ShareMovementReviewList(BaseModel):
    items: list[ShareMovementReviewOut]


class ShareMovementResolveRequest(BaseModel):
    action: Literal["cancels", "cash_only", "acknowledged"]
    cancels_id: uuid.UUID | None = Field(
        default=None, description="With `cancels`: the movement the cancellation takes back."
    )
    note: str | None = Field(default=None, max_length=500)
    change: bool = Field(
        default=False,
        description="The movement is resolved already: this resolution supersedes the current "
        "one. Nothing in the ledger moves.",
    )


class ShareMovementResolveOut(BaseModel):
    movement_id: uuid.UUID
    action: str
    cancels_id: uuid.UUID | None = None
    supersedes_id: uuid.UUID | None = None
    cash_rows_imported: int = 0


@router.get(
    "/{account_id}/share-movements/review",
    dependencies=[disclose(Emits(amount=("items[].amount", "items[].candidates[].amount")))],
)
def share_movements_to_review(
    account_id: uuid.UUID,
    token: ReadToken,
    session: DbSession,
    include_resolved: Annotated[bool, Query()] = False,
) -> ShareMovementReviewList:
    """The share movements of a brokerage account linked through Plaid that a
    person should look at (#688 slice 2): an unresolved cancellation (Plaid
    named no movement it cancels, or none that agrees), an adjustment with no
    type or no security, a trade whose cash sign disagrees with its type.
    Each says what it may be resolved as; a cancellation lists the movements
    it may name."""
    from purser.feed import movements

    account = ledger.get_account(session, account_id)
    return ShareMovementReviewList(
        items=[
            ShareMovementReviewOut(**item)
            for item in movements.to_review(session, account.id, include_resolved=include_resolved)
        ]
    )


@router.post("/{account_id}/share-movements/{movement_id}/resolve")
def resolve_share_movement(
    account_id: uuid.UUID,
    movement_id: uuid.UUID,
    body: ShareMovementResolveRequest,
    token: WriteToken,
    session: DbSession,
    background_tasks: BackgroundTasks,
) -> ShareMovementResolveOut:
    """Resolve a share movement held for review (write scope, audited
    `share_movement.resolve`). An unresolved cancellation either names the
    movement it cancels (`cancels` with `cancels_id`: neither counts, and its
    cash row imports as the opposite-sign row) or is accepted as cash only
    (`cash_only`: its cash row imports as stated, no movement is cancelled).
    Any other movement held for review is `acknowledged`. A resolution is a
    new record, never an edit of the movement; `change: true` records one
    that supersedes the current resolution (a person changed their mind),
    which moves nothing in the ledger."""
    from purser.feed import movements

    ledger.get_account(session, account_id)
    try:
        out = movements.resolve(
            session,
            account_id=account_id,
            movement_id=movement_id,
            action=body.action,
            cancels_id=body.cancels_id,
            note=body.note,
            actor_token_id=token.id,
            change=body.change,
        )
    except movements.ResolutionError as exc:
        raise HTTPException(422, str(exc)) from exc
    session.commit()
    background_tasks.add_task(networth.consume_watermark)
    return ShareMovementResolveOut(**out)
