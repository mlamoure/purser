"""Account financial reads from the archived bank payload (#505).

This is not connection discovery: only the requested ledger account is selected,
and the response is an allowlist of financial facts, never provider metadata.
No fetch, import, basis observation or reconciliation is performed by a read.
"""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from purser import appsettings, clearing, clock
from purser.core import ledger as core
from purser.feed import drift, envelope
from purser.feed.service import latest_sync_fetch
from purser.models import Account, Connection


class RegisterBalance(BaseModel):
    """Today's balance and the activity awaiting the bank."""

    ledger_cutoff: Literal["today"] = "today"
    purser_balance: Decimal = Field(
        description="The Purser balance through the ledger day. In an investment account's "
        "comparison it is the cash plus the holdings at the market values the fetch reported "
        "(`holdings_value`), which can differ from the account's balance elsewhere, where "
        "holdings are valued at Purser's prices."
    )
    cleared_balance: Decimal = Field(
        description="The Purser balance less pending and uncleared movements."
    )
    pending_at_bank_count: int
    pending_at_bank_total: Decimal
    uncleared_count: int
    uncleared_total: Decimal
    not_cleared_count: int = Field(description="Rows in the account's unfiltered Not cleared view.")
    not_cleared_total: Decimal = Field(
        description="Movements in the Not cleared view that count in the Purser balance."
    )


class BankComparison(RegisterBalance):
    """Today in the ledger compared with the latest online balance."""

    posted_balance: Decimal
    pending_inclusive_balance: Decimal
    ledger_balance: Decimal
    basis: Literal["posted_only", "pending_inclusive"]
    basis_learned: Literal["posted_only", "pending_inclusive"]
    basis_pinned: bool
    difference: Decimal = Field(description="Purser balance minus online balance.")
    unexplained_difference: Decimal = Field(
        description="The part of the difference no transaction explains."
    )
    matches_either_basis: bool
    cash_balance: Decimal | None = Field(
        default=None,
        description="Investment accounts: the register's cash through the ledger day.",
    )
    holdings_value: Decimal | None = Field(
        default=None,
        description="Investment accounts: the account's holdings valued at the market values "
        "the fetch reported. The Purser balance is the cash plus this, so a price that moved "
        "since the fetch makes no difference; a difference means the cash or the positions "
        "are wrong.",
    )


class BankSnapshot(BaseModel):
    """Latest archived snapshot, even when the enclosing ledger read is historical.

    Null amounts are unknown; zero is a reported or computed zero. Available
    balance is independent (e.g. remaining credit on a card), never ledger cash.
    """

    kind: Literal["latest"] = "latest"
    status: Literal[
        "ok",
        "not_connected",
        "connection_disabled",
        "account_closed",
        "no_snapshot",
        "account_missing",
        "ambiguous_account",
        "balance_missing",
        "balance_invalid",
    ]
    # The bank-feed provider the snapshot came from (#688: SimpleFIN or Plaid).
    source: Literal["simplefin", "plaid"] | None = None
    fetched_at: datetime | None = None
    balance: Decimal | None = None
    available_balance: Decimal | None = None
    available_balance_status: Literal["reported", "missing", "invalid"] = "missing"
    currency: str | None = None
    balance_at: datetime | None = None
    balance_date: date | None = None
    time_precision: Literal["timestamp", "date", "unknown"] = "unknown"
    freshness: Literal["fresh", "stale", "unknown", "future"] = "unknown"
    age_days: int | None = None
    comparison: BankComparison | None = None
    # The same breakdown when the account has no usable online balance, or no
    # bank feed (checking, savings, cash and credit-card accounts).
    register_balance: RegisterBalance | None = None
    comparison_unavailable: (
        Literal[
            "no_bank_balance",
            "currency_mismatch",
            "account_type",
            "no_holdings",
            "unpriced_holdings",
            "not_connected",
            "connection_disabled",
            "account_closed",
            "no_snapshot",
            "account_missing",
            "ambiguous_account",
        ]
        | None
    ) = None


def _money(raw: object) -> Decimal | None:
    # The protocol uses decimal strings. Do not turn a JSON float's lost
    # precision into apparently exact financial data.
    if isinstance(raw, bool) or not isinstance(raw, str | int | Decimal):
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    if not value.is_finite() or value.adjusted() >= 16:
        return None
    # Bank amounts must fit the ledger's NUMERIC(20,4) without rounding.
    if value != value.quantize(Decimal("0.0001")):
        return None
    return value


def _bank_time(raw: object) -> tuple[datetime | None, date | None]:
    """Keep a real instant; a date-only source never gains a midnight time.

    Epochs are rendered in UTC (the bank's original local zone is not known).
    Offset-bearing ISO timestamps retain their offset. Invalid/out-of-range
    data is unknown, not an exception that breaks an ordinary account read.
    """
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None, None
    if isinstance(raw, str):
        try:
            if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
                return None, date.fromisoformat(raw)
        except ValueError:
            pass
        try:
            instant = datetime.fromisoformat(raw)
            if instant.tzinfo is not None:
                return instant, instant.astimezone(UTC).date()
        except ValueError:
            pass
    try:
        timestamp = float(raw)  # timestamp only; never used for money
        if timestamp <= 0:
            return None, None
        instant = datetime.fromtimestamp(timestamp, tz=UTC)
        return instant, instant.date()
    except (ValueError, OverflowError, OSError):
        return None, None


def bank_report(session: Session, account: Account, today: date) -> BankSnapshot:
    """The archived bank facts, without ledger arithmetic."""
    return _report(session, account, today)[0]


def account_matches(payload: dict[str, Any], external_id: str | None) -> list[dict[str, Any]]:
    return [
        item
        for item in payload.get("accounts") or []
        if isinstance(item, dict) and external_id is not None and item.get("id") == external_id
    ]


def _report(session: Session, account: Account, today: date) -> tuple[BankSnapshot, list[Any]]:
    """``bank_report`` and the fetch's holdings for the account, as sent (the
    investment comparison values them, #1456)."""

    if account.closed_at is not None:
        return BankSnapshot(status="account_closed", comparison_unavailable="account_closed"), []
    if account.connection_id is None or account.external_id is None:
        return BankSnapshot(status="not_connected", comparison_unavailable="not_connected"), []
    connection = session.get(Connection, account.connection_id)
    if connection is None or connection.provider not in ("simplefin", "plaid"):
        return BankSnapshot(status="not_connected", comparison_unavailable="not_connected"), []
    source: Literal["simplefin", "plaid"] = (
        "plaid" if connection.provider == "plaid" else "simplefin"
    )
    if connection.status == "disabled":
        return BankSnapshot(
            status="connection_disabled", comparison_unavailable="connection_disabled"
        ), []
    raw = latest_sync_fetch(session, connection.id)
    if raw is None:
        return BankSnapshot(
            status="no_snapshot", source=source, comparison_unavailable="no_snapshot"
        ), []
    result = BankSnapshot(status="ok", source=source, fetched_at=raw.fetched_at)
    payload = envelope.load(raw)
    matches = account_matches(payload, account.external_id)
    if len(matches) != 1:
        state: Literal["account_missing", "ambiguous_account"] = (
            "account_missing" if not matches else "ambiguous_account"
        )
        result.status = state
        result.comparison_unavailable = state
        return result, []
    bank = matches[0]
    result.balance = _money(bank.get("balance"))
    result.available_balance = _money(bank.get("available-balance"))
    if result.available_balance is not None:
        result.available_balance_status = "reported"
    elif bank.get("available-balance") is not None:
        result.available_balance_status = "invalid"
    currency = bank.get("currency")
    if isinstance(currency, str) and len(currency.strip()) == 3 and currency.strip().isalpha():
        result.currency = currency.strip().upper()
    result.balance_at, result.balance_date = _bank_time(bank.get("balance-date"))
    if result.balance_at is not None:
        # An instant's day is the household's ledger day (#1465, decision
        # 402), the day its freshness and age are judged on.
        result.balance_date = clock.ledger_date(result.balance_at)
    if result.balance_date is not None:
        result.time_precision = "timestamp" if result.balance_at else "date"
        result.age_days = (today - result.balance_date).days
        if result.age_days < 0:
            result.freshness = "future"
        elif result.age_days > appsettings.effective().feed_stale_days:
            result.freshness = "stale"
        else:
            result.freshness = "fresh"
    holdings = bank.get("holdings")
    if result.balance is None:
        result.status = "balance_missing" if bank.get("balance") is None else "balance_invalid"
        result.comparison_unavailable = "no_bank_balance"
    elif result.currency is not None and result.currency != account.currency.strip():
        # A feed that sends no currency is in the account's (#1456): some
        # brokerages never send one. ``currency`` stays what the bank sent.
        result.comparison_unavailable = "currency_mismatch"
    elif account.type not in drift.COMPARED_TYPES:
        result.comparison_unavailable = "account_type"
    return result, holdings if isinstance(holdings, list) else []


def _investment(account: Account) -> bool:
    """A brokerage account whose bank balance is its whole value (#1456): its
    cash and its holdings. One whose feed balance is its cash (decision 103)
    is compared as a cash account is."""
    return account.type == "brokerage" and not account.feed_balance_is_cash


def _symbol(symbol: str) -> str:
    return symbol.strip().upper()


def holdings_at_fetch_values(
    session: Session, account: Account, holdings: list[Any], today: date
) -> Decimal | Literal["no_holdings", "unpriced_holdings"]:
    """The account's holdings on the ledger day, each valued at the market
    value the fetch reported for its symbol (#1456, decision 394), so a price
    that moved since the fetch moves nothing. Purser's shares are the ones
    valued: when they differ from the fetch's, the fetch's price per share
    applies to them. A holding the fetch does not price (one it no longer
    lists, or lists with no value or a zero one, decision 409) keeps
    Purser's own value; cash in transit counts as every reader counts it
    (decision 104)."""
    from purser.feed.importer import feed_holding
    from purser.feed.trueup import QUANTITY_PLACES, same
    from purser.holdings import overlay
    from purser.networth import latest_holdings

    # A symbol the fetch repeats is added up here (the true-up refuses such
    # a fetch, ``partial_holdings``), and symbols compare trimmed and in
    # capitals, since a hand-tracked position's symbol was typed by a person.
    fetched: dict[str, tuple[Decimal, Decimal]] = {}
    for raw in holdings:
        if not isinstance(raw, dict):
            continue
        sent = feed_holding(raw, cost_basis_is=account.feed_cost_basis)
        if not sent.quantity or not sent.market_value:
            # No value, or a zero one, is no price: the readers value such a
            # feed row from a stored close (decision 92), and so does this
            # comparison, through Purser's own value below (#1480).
            continue
        key = _symbol(sent.symbol)
        quantity, value = fetched.get(key, (Decimal(0), Decimal(0)))
        fetched[key] = quantity + sent.quantity, value + sent.market_value
    total = Decimal(0)
    for held in latest_holdings(session, account.id, today):
        shares = Decimal(held.quantity or 0)
        priced = fetched.get(_symbol(held.symbol))
        if priced is not None and priced[0] != 0 and shares != 0:
            quantity, value = priced
            if not same(shares, quantity, QUANTITY_PLACES):
                value = shares * value / quantity
            total += value + (held.in_transit or Decimal(0))
        elif shares != 0 and not fetched:
            # The fetch lists no priced holdings: its balance cannot be split.
            return "no_holdings"
        elif shares != 0 and held.market_value is None:
            return "unpriced_holdings"
        else:
            total += overlay.counted(held)
    return core.quantize(total)


def register_basis(
    session: Session,
    account: Account,
    today: date,
    sides: dict[clearing.SideKey, clearing.Side] | None = None,
) -> str:
    """The pending basis also applies when the bank supplied no usable amount.
    ``sides``: the account's ``balance_sides`` when the caller read them."""
    pin = drift.pinned_basis(account)
    if pin is not None:
        return pin
    report, holdings = _report(session, account, today)
    found = _live_comparison(session, account, report, holdings, today, sides)
    return found[0].basis if found is not None else _basis_without_report(session, account)


def _basis_without_report(session: Session, account: Account) -> str:
    assert account.connection_id is not None  # called for mapped accounts
    return drift.pinned_basis(account) or drift.learned_basis(
        drift.recent_blocks(session, account.connection_id), account.id
    )


def _live_comparison(
    session: Session,
    account: Account,
    report: BankSnapshot,
    holdings: list[Any],
    today: date,
    sides: dict[clearing.SideKey, clearing.Side] | None = None,
) -> tuple[drift.DriftComparison, Decimal | None] | None:
    """The register's postings against the bank's figure, and for an
    investment account the holdings value set beside the postings: the
    postings are its cash and are compared with the balance less that value
    (#1456). None when there is nothing to compare; a holdings reason is
    recorded on ``report``."""
    if report.comparison_unavailable is not None or report.balance is None:
        return None
    reported = report.balance
    held: Decimal | None = None
    if _investment(account):
        value = holdings_at_fetch_values(session, account, holdings, today)
        if isinstance(value, str):
            report.comparison_unavailable = value
            return None
        held = value
        reported -= held
    comparison = drift.compare_account(
        session,
        account=account,
        reported=reported,
        balance_date=report.balance_date,
        through=today,
        sides=sides,
    )
    return comparison, held


def account_snapshot(
    session: Session, account: Account, *, today: date | None = None
) -> BankSnapshot:
    """One dated register read under the same authority as the ledger."""
    from purser.ledger.tx_read import register_waiting

    today = today if today is not None else clock.ledger_today()
    result, holdings = _report(session, account, today)
    marking = clearing.keeps_marks(account)
    if not marking and account.type not in drift.COMPARED_TYPES:
        return result

    # One read of the not-cleared set serves the comparison and the
    # breakdown below (#1432).
    sides = clearing.balance_sides(session, [account], today) if marking else {}
    found = _live_comparison(session, account, result, holdings, today, sides)
    if found is None and not marking:
        # A loan or an investment account has no register breakdown of its
        # own (its feed moves it, decisions 119 and 190): the band shows only
        # a comparison.
        return result
    comp, held = found if found is not None else (None, None)
    if comp is None:
        basis = (
            drift.PENDING_INCLUSIVE
            if clearing.kept_by_hand(account)
            else _basis_without_report(session, account)
        )
        _, purser_balance, _ = drift._ledger_sums(session, [account.id], through=today).get(
            account.id, (Decimal(0), Decimal(0), None)
        )
    else:
        basis = comp.basis
        purser_balance = comp.pending
    waiting_ids, split_legs = register_waiting(session, today, account)
    pending = [side for side in sides.values() if side.mark.status == "pending"]
    uncleared = {tx_id for (tx_id, _), side in sides.items() if side.mark.status == "not_cleared"}
    pending_total = sum((side.amount for side in pending), Decimal(0))
    uncleared_total = sum(
        (side.amount for (tx_id, _), side in sides.items() if tx_id in uncleared), Decimal(0)
    )
    # An edited file split can wait for the destination's receipt while
    # keeping its blank clearing mark. Count the waiting legs still on it.
    uncleared_total += sum(
        (amount for tx_id, amount in split_legs.items() if (tx_id, account.id) not in sides),
        Decimal(0),
    )
    not_cleared = {tx_id for (tx_id, _), side in sides.items() if side.in_not_cleared(basis)}
    not_cleared_total = uncleared_total + (
        pending_total if basis == drift.POSTED_ONLY else Decimal(0)
    )
    figures = RegisterBalance(
        purser_balance=purser_balance,
        cleared_balance=purser_balance - pending_total - uncleared_total,
        pending_at_bank_count=len(pending),
        pending_at_bank_total=pending_total,
        uncleared_count=len(uncleared | waiting_ids),
        uncleared_total=uncleared_total,
        not_cleared_count=len(not_cleared | waiting_ids),
        not_cleared_total=not_cleared_total,
    )
    if comp is None:
        result.register_balance = figures
        return result
    difference = purser_balance - comp.reported
    # An investment account's figures are its cash plus its holdings at the
    # fetch's values, set against the whole balance the broker reported.
    shift = held or Decimal(0)
    if held is not None:
        figures.purser_balance += shift
        figures.cleared_balance += shift
    result.comparison = BankComparison(
        **figures.model_dump(),
        posted_balance=comp.posted + shift,
        pending_inclusive_balance=comp.pending + shift,
        ledger_balance=(comp.posted if comp.basis == drift.POSTED_ONLY else comp.pending) + shift,
        basis=comp.basis,
        basis_learned=comp.learned_basis,
        basis_pinned=comp.pinned,
        difference=difference,
        unexplained_difference=difference - not_cleared_total,
        matches_either_basis=comp.reported in (comp.posted, comp.pending),
        cash_balance=purser_balance if held is not None else None,
        holdings_value=held,
    )
    return result
