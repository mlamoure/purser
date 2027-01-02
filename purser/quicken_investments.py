"""Value history and cash for investment accounts from a Quicken for Mac data
file (issues #811 and #841, decision 170).

The register import of the same file brings the bank, card and loan rows.
This one brings the investment accounts: for each account a person maps, the
shares it held of each security on every day the count changed, the file's
closes for those securities, and the account's cash. No trade is recorded as
a trade, and no lot or realized gain: Purser tracks holdings, and cost basis
comes from the broker's own file.

Holdings are recorded through the manual-holdings model (DESIGN §8):

* a share count is a ``set_quantity`` event, what ``record_position`` writes,
  and a split the file records as a split is a ``split`` event
  (``purser.holdings.history``);
* a close is a manual close, what ``record_price`` writes
  (``prices.record_closes``): it wins over a provider's close of the same
  date, and a provider completes the dates the file has none for;
* the projection then values every day, and net worth heals through the
  watermark.

Cash is recorded as ordinary posted rows (§7.6), so an account's cash is the
file's and its total is cash plus holdings, never the same money twice:

* the cash side of the share-moving rows of a day is ONE row against the
  system account ``equity.securities`` (never spending, never income);
* a dividend or interest row is income, one row per file row; a reinvested
  dividend is income and, in that day's securities row, its opposite;
* any other cash row goes to the category the file gives it, through the
  request's ``category_map``;
* a transfer between two investment accounts is a transfer; a transfer with
  a register account is the register import's and is never written here, so
  the two imports add up to the file's cash exactly.

Preview then commit, mapping first: ``preview`` writes nothing and reports
exactly what ``commit`` would do for the same request, and a second commit of
the same file writes nothing.

Whose history it is. An account whose holdings are tracked by hand takes the
whole history. An account whose holdings come from the feed takes only the
days before the feed's first snapshot, and only when the request says so
(``cutoff``): the file owns the past, the feed owns the present. An account
with no feed at all that is still set to feed holdings is switched to
hand-tracked holdings by the commit, and an account the commit creates is
created hand-tracked: either makes the commit an admin's, as choosing an
account's holdings source is everywhere.
"""

import uuid
from collections import deque
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date as date_type
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import (
    audit,
    balances,
    clock,
    crypto,
    import_mapping,
    lineage,
    networth,
    qif_import,
    quicken_import,
    transfers,
)
from purser import ledger as ledger_service
from purser.config import get_settings
from purser.core import holdings as core
from purser.core import import_overrides as core_overrides
from purser.core import ledger as core_ledger
from purser.core import quicken_mac_investments as quicken
from purser.core.numkey import number_key
from purser.db import id_in
from purser.decimals import plain
from purser.holdings import history, overlay, prices, projection
from purser.ledger import LedgerError
from purser.ledger.errors import closed_account
from purser.models import Account, ApiToken, HoldingsSnapshot, Posting, Schedule, Transaction

SOURCE_NOTE = "Quicken for Mac data file"
CENT = Decimal("0.01")
ZERO = Decimal(0)

PRICE_DATES = ("all", "month_end")

# Quicken's own income categories for investment rows -> Purser's.
_INCOME_CATEGORIES = {
    "Dividend Income": "income.dividends",
    "Interest Income": "income.interest",
}
# Content-hash namespaces: one per file account, apart from the register
# import's ``qif:`` namespace, so neither import can take the other's rows.
_NAMESPACE = "quicken-investments"
SECURITIES_DESCRIPTION = "Securities trades"
HANDOVER_DESCRIPTION = "Cash before the feed"
OPENING_DESCRIPTION = "Opening balance"
TRANSFER_DESCRIPTION = "Transfer"

# Cash entry kinds: the file's (quicken.SECURITIES, CASH_INCOME, CASH_ROW,
# OPENING) and the two shapes a transfer between investment accounts takes.
TRANSFER = "transfer"
ONE_LEG_TRANSFER = "one_leg_transfer"


@dataclass(frozen=True)
class CreateAccount:
    """A brokerage account the commit creates for a file account: closed
    accounts among them, which Purser never had."""

    name: str | None = None  # default: the file account's name
    path: str | None = None


Target = str | CreateAccount | None


@dataclass(frozen=True)
class AccountOptions:
    """``cutoff``: record only what the account held on days strictly before
    this date (None = the whole history). ``cash_cutoff``: the same for its
    cash rows (None = ``cutoff``)."""

    cutoff: date_type | None = None
    cash_cutoff: date_type | None = None


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_EVEN))


def suggested_path(name: str) -> str | None:
    """Where a new account for a file account would go: its name as a label
    under ``assets``. None when the name has nothing a path label can be made
    from; the caller then names a path."""
    try:
        return f"assets.{core_ledger.path_label(name)}"
    except ValueError:
        return None


def suggested_symbol(security: quicken.Security) -> str | None:
    """The file's ticker when it is one Purser can store, else None: a
    security without one (a plan's own fund) is given a symbol by the
    person."""
    if security.ticker is None:
        return None
    try:
        return core.normalize_symbol(security.ticker)
    except ValueError:
        return None


def category_path(
    file_category: str | None, amount: Decimal, category_map: dict[str, str | None]
) -> str | None:
    """The category path a file category resolves to for a row of ``amount``:
    its ``category_map`` entry, else Purser's own for Quicken's dividend and
    interest categories, else its name under ``income`` (a row that brings
    money in) or ``expenses``. None for no category: the uncategorized
    placeholder."""
    if file_category is None:
        return None
    if file_category in category_map:
        return category_map[file_category]
    if file_category in _INCOME_CATEGORIES:
        return _INCOME_CATEGORIES[file_category]
    root = "income" if amount > 0 else "expenses"
    try:
        labels = [core_ledger.path_label(part) for part in file_category.split(":")]
    except ValueError as exc:
        raise LedgerError(
            f"file category {file_category!r} yields no path ({exc}); "
            "map it to a category path with category_map"
        ) from exc
    return ".".join([root, *labels])


def _hash(namespace: str, when: date_type, amount: Decimal, description: str, n: int = 1) -> str:
    return crypto.keyed_hash(
        core_ledger.content_hash(
            external_account_id=namespace,
            date=when,
            amount=amount,
            description=description,
            occurrence=n,
        )
    )


# ---------------------------------------------------------------------------
# The request, resolved
# ---------------------------------------------------------------------------


@dataclass
class _Mapped:
    """One Purser account and the file accounts mapped to it: usually one,
    several when a person kept one real account as two in Quicken."""

    files: list[quicken.InvestmentAccount]
    account: Account | None  # None: created by the commit
    create: CreateAccount | None
    cutoff: date_type | None = None
    cash_cutoff: date_type | None = None

    @property
    def names(self) -> list[str]:
        return [f.name for f in self.files]

    @property
    def label(self) -> str:
        return " + ".join(self.names)

    @property
    def currency(self) -> str:
        return self.files[0].currency

    @property
    def closed(self) -> bool:
        return all(f.closed for f in self.files)

    @property
    def closed_on(self) -> date_type | None:
        """The day the last of its file accounts closed, when all are."""
        if not self.closed:
            return None
        return max((f.closed_on for f in self.files if f.closed_on is not None), default=None)

    def in_cash_history(self, day: date_type) -> bool:
        return self.cash_cutoff is None or day < self.cash_cutoff


def _earliest(*days: date_type | None) -> date_type | None:
    given = [d for d in days if d is not None]
    return min(given) if given else None


def _mapping(
    session: Session,
    source: quicken.InvestmentFile,
    account_map: dict[str, Target],
    options: dict[str, AccountOptions],
) -> list[_Mapped]:
    qif_import.check_request_accounts(account_map, options)
    qif_import.check_file_accounts(len(source.accounts))
    known = {a.name: a for a in source.accounts}
    for name in list(account_map) + list(options):
        if name not in known:
            raise LedgerError(f"the file has no investment account named {name!r}")
    out: list[_Mapped] = []
    by_account: dict[uuid.UUID, _Mapped] = {}
    paths: dict[str, str] = {}
    for name, target in account_map.items():
        if target is None:
            continue
        option = options.get(name, AccountOptions())
        cutoff = option.cutoff
        cash_cutoff = option.cash_cutoff if option.cash_cutoff is not None else option.cutoff
        if isinstance(target, CreateAccount):
            label = target.name or name
            path = target.path or suggested_path(label)
            if path is None:
                raise LedgerError(
                    f"no account path can be made from the name {label!r}; "
                    "give the account to create a path"
                )
            if path in paths:
                raise LedgerError(f"{name!r} and {paths[path]!r} would both be created at {path}")
            paths[path] = name
            exists = session.execute(
                select(Account.id).where(Account.path == path)
            ).scalar_one_or_none()
            if exists is not None:
                raise LedgerError(
                    f"cannot create {name!r} at {path}: an account is already there. "
                    "Map the file account to it, or give another path"
                )
            out.append(
                _Mapped(
                    [known[name]], None, CreateAccount(name=label, path=path), cutoff, cash_cutoff
                )
            )
            continue
        account = ledger_service.resolve_account(session, target)
        if account.is_virtual or account.type != "brokerage":
            raise LedgerError(
                f"{name!r} is mapped to {account.path}, which is not a brokerage account; "
                "holdings belong to brokerage accounts"
            )
        group = by_account.get(account.id)
        if group is None:
            group = _Mapped([known[name]], account, None, cutoff, cash_cutoff)
            by_account[account.id] = group
            out.append(group)
        else:
            # Two file accounts, one Purser account: their histories add up,
            # and a cutoff on either is the account's.
            group.files.append(known[name])
            group.cutoff = _earliest(group.cutoff, cutoff)
            group.cash_cutoff = _earliest(group.cash_cutoff, cash_cutoff)
    return out


def _symbols(source: quicken.InvestmentFile, security_map: dict[str, str]) -> dict[str, str | None]:
    """Security name -> the symbol it is recorded under: the request's, else
    the file's ticker when Purser can store it, else None."""
    for name in security_map:
        if name not in source.securities:
            raise LedgerError(f"the file has no security named {name!r}")
    out: dict[str, str | None] = {}
    for name, security in source.securities.items():
        if name in security_map:
            try:
                out[name] = core.normalize_symbol(security_map[name])
            except ValueError as exc:
                raise LedgerError(f"{name!r}: {exc}") from exc
        else:
            out[name] = suggested_symbol(security)
    return out


def _skip_providers(
    session: Session, symbols: dict[str, str | None], wanted: Collection[str]
) -> tuple[set[str], list[str]]:
    """The request's ``skip_providers`` (#1017): symbols whose closes the
    person enters by hand, marked so before the first price fetch, so a
    listed security that shares the ticker never prices the holding. Each
    must be a symbol a security of the file is recorded under. Returns every
    symbol of the file the providers skip after this request, and the ones
    the request marks that were not marked yet."""
    recorded = {symbol for symbol in symbols.values() if symbol is not None}
    marked: set[str] = set()
    for raw in wanted:
        try:
            symbol = core.normalize_symbol(raw)
        except ValueError as exc:
            raise LedgerError(f"skip_providers {raw!r}: {exc}") from exc
        if symbol not in recorded:
            raise LedgerError(
                f"skip_providers: no security of the file is recorded under {symbol!r}"
            )
        marked.add(symbol)
    already = {
        symbol
        for symbol, setting in prices.symbol_settings(session).items()
        if setting.price_by_hand and symbol in recorded
    }
    return already | marked, sorted(marked - already)


# ---------------------------------------------------------------------------
# Planning one account: holdings
# ---------------------------------------------------------------------------


def _whole_ratio(ratio: Fraction) -> tuple[int, int] | None:
    """A split ratio as the whole numbers a ``split`` event stores, or None
    when it has none within their range."""
    top, bottom = int(ratio.numerator), int(ratio.denominator)
    if not (1 <= top <= core.MAX_SPLIT_TERM and 1 <= bottom <= core.MAX_SPLIT_TERM):
        return None
    return (top, bottom) if top != bottom else None


@dataclass
class _SymbolHistory:
    symbol: str
    name: str
    steps: list[history.Step]
    securities: list[str]
    negative_days: int = 0
    folded_splits: int = 0


@dataclass
class _CashEntry:
    """One row the import books on an account. ``category`` is a category
    path, None for the uncategorized placeholder; a ``securities`` or
    ``handover`` entry books against ``equity.securities`` and a ``transfer``
    against ``to``'s account."""

    on: date_type
    amount: Decimal
    kind: str
    description: str
    content_hash: str
    payee: str | None = None
    category: str | None = None
    file_category: str | None = None
    to: "_Mapped | None" = None
    exists: bool = False
    override: int | None = None  # the category override that decided it (#894)


@dataclass
class _OverrideTally:
    """What one category override decided among the investment accounts'
    cash rows (#894): rows this run writes under its category and their
    total, rows an earlier run booked (left as booked), and rows it sends to
    an account: ``paired`` when the register half writes that transfer, both
    sides (the row is then not booked here), ``unpaired`` when there is no
    such transfer within the entry's ``within_days`` (the row keeps the
    file's category), with ``days_apart`` the widest gap of a pair and
    ``unpaired_dates`` (#893). ``by_amount`` and ``by_dates`` count the rows
    the entry's other conditions take that its amount or dates leave out
    (#892)."""

    rows: int = 0
    amount: Decimal = ZERO
    already: int = 0
    paired: int = 0
    unpaired: int = 0
    days_apart: int = 0
    unpaired_dates: list[date_type] = field(default_factory=list)
    by_amount: int = 0
    by_dates: int = 0


@dataclass
class _CashPlan:
    """An account's cash rows. ``register_rows`` / ``register_total`` are the
    file's transfers with register accounts, which the register import
    brings; ``changed_days`` are days whose securities row is already booked
    with another amount (left as it is); ``handover`` is what the commit
    posts on the cash cutoff so the cash from before a feed with a balance
    true-up does not carry into the feed's days. ``carries`` is set on an
    account without a handover that holds cash rows of its own after the
    file's cash ends (#898): the file's cash then carries into every later
    balance. ``overrides`` tallies, per category override, the lines it
    decided (#894)."""

    entries: list[_CashEntry] = field(default_factory=list)
    register_rows: int = 0
    register_total: Decimal = ZERO
    internal_transfers: int = 0
    changed_days: list[date_type] = field(default_factory=list)
    future_rows: int = 0
    handover: Decimal | None = None
    carries: dict[str, Any] | None = None
    overrides: dict[int, "_OverrideTally"] = field(default_factory=dict)

    @property
    def new(self) -> list[_CashEntry]:
        return [e for e in self.entries if not e.exists]


@dataclass
class _AccountPlan:
    mapped: _Mapped
    holdings_source: str
    first_feed: date_type | None
    first_feed_row: date_type | None = None
    switch_to_manual: bool = False
    refusal: str | None = None
    histories: list[_SymbolHistory] = field(default_factory=list)
    plans: list[history.SymbolPlan] = field(default_factory=list)
    conflicts: list[dict[str, str]] = field(default_factory=list)
    needs_symbol: list[str] = field(default_factory=list)
    future_days: int = 0
    cash: _CashPlan = field(default_factory=_CashPlan)
    # What the register half of the same request adds on this account, when
    # it has not written yet (a one-request preview, #889 and #901).
    register_rows: list[quicken_import.PlannedRow] = field(default_factory=list)
    # A count Purser holds for a later day than the file's last, that differs
    # from it (#898).
    later_counts: list[dict[str, Any]] = field(default_factory=list)
    # Where the cutoff joins the file's counts to Purser's (#1219): a
    # position the file still holds that Purser has no count of from the
    # cutoff, and a count that differs across the join.
    cutoff_notes: list[dict[str, Any]] = field(default_factory=list)
    # The first row Purser holds on the account from any source (#896).
    first_held_row: date_type | None = None
    cutoff_check: dict[str, Any] | None = None
    closing: dict[str, Any] | None = None
    # The legs the register half books here from lines an override sends to
    # this account that no row of the file's own register pairs (#949): cash
    # Purser holds that the file's account does not.
    booked_by_overrides: list[tuple[date_type, Decimal]] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        return self.mapped.names

    @property
    def last_day(self) -> date_type | None:
        """The last day this account's history covers, when it has an end."""
        if self.mapped.cutoff is not None:
            return self.mapped.cutoff - timedelta(days=1)
        return None

    @property
    def true_up(self) -> bool:
        """Whether the feed keeps this account's cash in step with the
        broker's balance (decision 119): its own days then start from
        nothing the file left."""
        account = self.mapped.account
        return account is not None and account.balance_true_up and not self.switch_to_manual


def _steps(
    positions: Sequence[quicken.FilePosition],
    *,
    cutoff: date_type | None,
    today: date_type,
) -> tuple[list[history.Step], int, int, int]:
    """One symbol's steps on one account from the file positions recorded
    under it: the sum of what they held at the end of every day any of them
    changed, a count below zero read as zero. Returns the steps, the days the
    file shows a count below zero, the splits folded into a share count and
    the days after today left out.

    A step carries the day's shares added or removed with no cash (#1344),
    a removal at most what the day began with after its split event, so the
    count never goes below zero on its way to the day's."""
    series = [p.holdings() for p in positions]
    in_kind: dict[date_type, Decimal] = {}
    for position in positions:
        for day, units in position.in_kind().items():
            in_kind[day] = in_kind.get(day, ZERO) + units
    days = sorted({point.on for one in series for point in one} | set(in_kind))
    negative = sum(1 for one in series for point in one if point.quantity < 0)
    steps: list[history.Step] = []
    folded = future = 0
    previous = ZERO
    for day in days:
        if day > today:
            future += 1
            continue
        if cutoff is not None and day >= cutoff:
            break
        quantity = sum((max(quicken.quantity_on(one, day), ZERO) for one in series), ZERO)
        split: tuple[int, int] | None = None
        ratios = [
            point.split
            for one in series
            for point in one
            if point.on == day and point.split is not None
        ]
        if ratios:
            whole = _whole_ratio(ratios[0]) if len(series) == 1 and len(ratios) == 1 else None
            if whole is None:
                folded += 1
            split = whole
        # The day's split event applies before its removal (#624, #1705).
        start = previous if split is None else core.split_quantity(previous, *split)
        moved = max(in_kind.get(day, ZERO), -start)
        if quantity == previous and split is None and not moved:
            continue
        if not steps and quantity == 0 and split is None and not moved:
            continue  # a history never starts by holding nothing
        steps.append(
            history.Step(day, quantity.quantize(core.QUANTITY_QUANT), split, in_kind=moved)
        )
        previous = quantity
    return steps, negative, folded, future


def _first_feed_row(session: Session, account_id: uuid.UUID) -> date_type | None:
    """The date of the account's earliest feed-sourced transaction."""
    first: date_type | None = session.execute(
        select(func.min(Transaction.date))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(Posting.account_id == account_id, Transaction.source_fetch_id.is_not(None))
    ).scalar_one_or_none()
    return first


def _plan_account(
    session: Session,
    source: quicken.InvestmentFile,
    mapped: _Mapped,
    symbols: dict[str, str | None],
    *,
    today: date_type,
) -> _AccountPlan:
    account = mapped.account
    source_kind = "manual" if account is None else account.holdings_source
    first_feed = (
        projection.first_feed_snapshot(session, account.id) if account is not None else None
    )
    plan = _AccountPlan(
        mapped=mapped,
        holdings_source=source_kind,
        first_feed=first_feed,
        first_feed_row=_first_feed_row(session, account.id) if account is not None else None,
        first_held_row=(
            quicken_import.first_held_row(session, account.id) if account is not None else None
        ),
    )
    if account is not None and source_kind == "feed":
        if first_feed is not None:
            if mapped.cutoff is None or mapped.cutoff > first_feed:
                plan.refusal = (
                    f"{account.path} takes its holdings from the feed since "
                    f"{first_feed.isoformat()}: set this account's cutoff to that date or "
                    "earlier, so the file gives only the days before the feed's"
                )
        elif account.connection_id is not None:
            plan.refusal = (
                f"{account.path} is mapped to a feed that has sent no holdings yet: wait for "
                "its first sync and import with a cutoff, or have an admin set the account to "
                "holdings entered in Purser first"
            )
        elif account.closed_at is not None:
            plan.refusal = closed_account(account.path)
        else:
            plan.switch_to_manual = True
            plan.holdings_source = "manual"

    by_symbol: dict[str, list[quicken.FilePosition]] = {}
    for name in mapped.names:
        for position in source.positions_of(name):
            if not position.changes:
                continue
            if position.lots_agree() is False:
                plan.conflicts.append(
                    {
                        "security": position.security,
                        "reason": "unverified",
                        "detail": "the file's own lots do not add up to its transactions for "
                        "this security, so its share counts cannot be trusted; enter the "
                        "position yourself",
                    }
                )
                continue
            symbol = symbols.get(position.security)
            if symbol is None:
                plan.needs_symbol.append(position.security)
                continue
            by_symbol.setdefault(symbol, []).append(position)
    feed = (
        _feed_holdings(session, account.id, first_feed, claimed=set(by_symbol))
        if account is not None and source_kind == "feed" and first_feed is not None
        else None
    )
    for symbol in sorted(by_symbol):
        positions = by_symbol[symbol]
        steps, negative, folded, future = _steps(positions, cutoff=mapped.cutoff, today=today)
        plan.future_days += future
        item = _SymbolHistory(
            symbol=symbol,
            name=positions[0].security,
            steps=steps,
            securities=[p.security for p in positions],
            negative_days=negative,
            folded_splits=folded,
        )
        plan.histories.append(item)
        if plan.refusal is not None:
            continue
        planned = history.plan(session, account, symbol, item.name, steps)
        if planned.conflict is not None:
            plan.conflicts.append(
                {"security": item.name, "reason": "position", "detail": planned.conflict}
            )
        else:
            note = None
            if steps and mapped.cutoff is not None and account is not None:
                note = _cutoff_note(session, plan, item, planned.position, feed)
                if note is not None:
                    plan.cutoff_notes.append(note)
            later = (
                _later_count(session, planned.position, steps[-1])
                if planned.position is not None and steps and source_kind == "manual"
                else None
            )
            # The join at the cutoff is the cutoff note's to report (or, for a
            # 0 on the cutoff day, to leave unsaid): never twice.
            joined = later is not None and (
                (note is not None and note["purser_on"] == later[0])
                or later == (mapped.cutoff, ZERO)
            )
            if later is not None and not joined:
                plan.later_counts.append(
                    {
                        "security": item.name,
                        "symbol": symbol,
                        "file_on": steps[-1].on,
                        "file_quantity": plain(steps[-1].quantity),
                        "purser_on": later[0],
                        "purser_quantity": plain(later[1]),
                    }
                )
        plan.plans.append(planned)
    return plan


@dataclass
class _FeedHoldings:
    """The feed's first holdings on an account (#1219): per identifier, read
    as the import reads a symbol (``core.normalize_symbol``; an identifier
    that is no ticker, a fund's description say, is kept as sent), its share
    count, None when a row of it has none. ``unclaimed_tickers`` and
    ``unclaimed_names`` are the identifiers no symbol of the file takes that
    a hint may offer: neither a line with no share count (cash, or a value
    alone) nor the feed's ``UNKNOWN`` fallback for a holding it could not
    name."""

    day: date_type
    counts: dict[str, Decimal | None]
    unclaimed_tickers: list[str]
    unclaimed_names: list[str]


def _feed_holdings(
    session: Session, account_id: uuid.UUID, day: date_type, *, claimed: Collection[str]
) -> _FeedHoldings:
    counts: dict[str, Decimal | None] = {}
    names: set[str] = set()
    for raw, quantity, missing in session.execute(
        select(
            HoldingsSnapshot.symbol,
            func.sum(HoldingsSnapshot.quantity),
            func.count() - func.count(HoldingsSnapshot.quantity),
        )
        .where(
            HoldingsSnapshot.account_id == account_id,
            HoldingsSnapshot.as_of == day,
            HoldingsSnapshot.source == "feed",
        )
        .group_by(HoldingsSnapshot.symbol)
    ):
        try:
            key = core.normalize_symbol(raw)
        except ValueError:
            key = raw.strip()
            names.add(key)
        count = Decimal(quantity) if quantity is not None and not missing else None
        if key in counts:
            before = counts[key]
            count = None if before is None or count is None else before + count
        counts[key] = count
    from purser.feed.providers.plaid import UNKNOWN_SYMBOL

    unclaimed = sorted(
        key
        for key in set(counts) - set(claimed)
        if counts[key] is not None
        and key != UNKNOWN_SYMBOL
        and not key.startswith(f"{UNKNOWN_SYMBOL} ")
    )
    return _FeedHoldings(
        day=day,
        counts=counts,
        unclaimed_tickers=[k for k in unclaimed if k not in names],
        unclaimed_names=[k for k in unclaimed if k in names],
    )


def _cutoff_note(
    session: Session,
    plan: _AccountPlan,
    item: _SymbolHistory,
    position: Any,
    feed: _FeedHoldings | None,
) -> dict[str, Any] | None:
    """What the join at the account's cutoff says of one symbol (#1219):
    the file's count on the day before the cutoff beside Purser's first
    count from the cutoff on: the feed's first holdings on a feed account,
    else the position's first event on or after the cutoff when it is a
    ``set_quantity`` (a buy, sell or split first continues from the file's
    count: no note). ``no_later_count`` when the file still holds shares
    there and Purser has nothing of the symbol from the cutoff (on an
    account with holdings entered in Purser, no event at all);
    ``count_differs`` when the two counts are not equal. None when they
    agree, when neither holds any, when the feed holds the symbol with no
    share count, and when Purser's first count is a 0 on the cutoff day:
    the person ended the position there, as ``no_later_count`` says to."""
    cutoff = plan.mapped.cutoff
    assert cutoff is not None
    held = item.steps[-1].quantity
    later: tuple[date_type, Decimal] | None = None
    if feed is not None:
        if item.symbol in feed.counts:
            count = feed.counts[item.symbol]
            if count is None:
                return None  # held, with no count to compare
            later = feed.day, count
    elif position is not None:
        rows = projection.position_events(session, [position.id]).get(position.id, [])
        events = [
            event
            for event in core.effective_events([projection.event_fact(r) for r in rows])
            if event.occurred_on >= cutoff
        ]
        if events:
            if events[0].kind != core.SET_QUANTITY:
                return None  # Purser carries on from the file's count
            later = events[0].occurred_on, events[0].quantity
    day_before = cutoff - timedelta(days=1)
    note = {
        "security": item.name,
        "symbol": item.symbol,
        "file_on": day_before,
        "file_quantity": plain(held),
        "purser_on": None,
        "purser_quantity": None,
    }
    if later is None:
        if held == 0:
            return None
        if feed is not None:
            where = f"the feed's first holdings ({feed.day.isoformat()}) do not hold it"
            if feed.unclaimed_tickers:
                what = (
                    f"if it is one of {', '.join(feed.unclaimed_tickers)} there, map it to "
                    "that symbol in investments.security_map"
                )
            else:
                what = "the feed's holdings replace it from that day"
                if feed.unclaimed_names:
                    what += (
                        f" (the feed names {', '.join(feed.unclaimed_names)} by description, "
                        "not by a ticker investments.security_map can take)"
                    )
        else:
            where = (
                f"Purser has no count of it from {cutoff.isoformat()}, so this count carries "
                "into every later day"
            )
            what = (
                "if Purser holds it under another symbol, map it to that symbol in "
                "investments.security_map; if you no longer hold it, end it with a count of 0 "
                f"on the cutoff day ({cutoff.isoformat()})"
            )
        return {
            **note,
            "note": "no_later_count",
            "detail": f"{item.symbol} holds {_shares(held)} shares on {day_before.isoformat()} "
            f"and {where}: {what}",
        }
    if later[1] == held or later == (cutoff, ZERO):
        return None  # the counts agree, or the person ended it on the cutoff
    return {
        **note,
        "note": "count_differs",
        "purser_on": later[0],
        "purser_quantity": plain(later[1]),
        "detail": f"{item.symbol}: the file counts {_shares(held)} shares on "
        f"{day_before.isoformat()} and Purser {_shares(later[1])} from "
        f"{later[0].isoformat()}, so its value steps by the difference there",
    }


def _shares(quantity: Decimal) -> str:
    """A share count as a sentence says it: no trailing zeros."""
    return plain(quantity.normalize())


def _later_count(
    session: Session, position: Any, last: history.Step
) -> tuple[date_type, Decimal] | None:
    """The first share count Purser holds for the position on a day after the
    file's last step, when it differs from the file's last count (#898): the
    series steps from one to the other on that day. None when there is no
    later count, it agrees, or a buy, sell or split comes first (Purser
    carries on from the file's count, #1219)."""
    rows = projection.position_events(session, [position.id]).get(position.id, [])
    later = [
        event
        for event in core.effective_events([projection.event_fact(r) for r in rows])
        if event.occurred_on > last.on
    ]
    if not later or later[0].kind != core.SET_QUANTITY or later[0].quantity == last.quantity:
        return None
    return later[0].occurred_on, later[0].quantity


# ---------------------------------------------------------------------------
# Planning one account: cash
# ---------------------------------------------------------------------------


def _label(file_category: str | None) -> str | None:
    return file_category.split(":")[-1] if file_category else None


def _stored_amounts(
    session: Session, account_id: uuid.UUID | None, hashes: Sequence[str]
) -> dict[str, Decimal]:
    """Of ``hashes``, the ones a transaction already carries, with what the
    row that carries it now posts on ``account_id`` (zero when nothing, and
    for an account not created yet, None): a
    row a person corrected is read at its correction, a void one at zero
    (``lineage.current_rows``, #925)."""
    carried: dict[str, uuid.UUID] = {}
    wanted = list(hashes)
    for start in range(0, len(wanted), 1000):
        chunk = wanted[start : start + 1000]
        for content_hash, row_id in session.execute(
            select(Transaction.content_hash, Transaction.id).where(
                Transaction.content_hash.in_(chunk)
            )
        ):
            if content_hash is not None:
                carried[content_hash] = row_id
    if not carried:
        return {}
    heads = lineage.current_rows(session, set(carried.values()))
    posted: dict[uuid.UUID, Decimal] = {}
    head_ids = sorted(set(heads.values()))
    for start in range(0, len(head_ids), 1000):
        for row_id, amount in session.execute(
            select(Posting.transaction_id, func.sum(Posting.amount))
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.transaction_id.in_(head_ids[start : start + 1000]),
                Posting.account_id == account_id,
                Transaction.status.in_(["pending", "posted"]),
            )
            .group_by(Posting.transaction_id)
        ):
            posted[row_id] = Decimal(amount)
    return {h: posted.get(heads[row_id], ZERO) for h, row_id in carried.items()}


def _balance_before(session: Session, account_id: uuid.UUID, day: date_type) -> Decimal:
    """The account's cash from every pending or posted row dated before
    ``day``."""
    total = session.execute(
        select(func.coalesce(func.sum(Posting.amount), 0))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id == account_id,
            Transaction.status.in_(["pending", "posted"]),
            Transaction.date < day,
        )
    ).scalar_one()
    return Decimal(total)


def _handover_hashes(account_id: uuid.UUID, cutoff: date_type) -> list[str]:
    """The identities a handover row of this account and cutoff can carry:
    the first, and one more for each later correction of it."""
    return [
        _hash(f"{_NAMESPACE}-handover:{account_id}", cutoff, ZERO, HANDOVER_DESCRIPTION, n)
        for n in range(1, 33)
    ]


def _plan_cash(
    session: Session,
    source: quicken.InvestmentFile,
    plan: _AccountPlan,
    groups: dict[str, _Mapped],
    category_map: dict[str, str | None],
    *,
    today: date_type,
    matcher: core_overrides.Matcher | None = None,
    sent: dict[str, list[tuple[str, date_type, Decimal, int]]] | None = None,
) -> None:
    """The cash rows of one account, from its file accounts' lines.

    The request's ``category_overrides`` (``matcher``) decide an income or
    cash row as they decide a register row (#894): a category target books
    the row there; an ``[Account]`` target says the row is the other side of
    a transfer, and when the register half writes that transfer from a line
    it sends here (``sent``: per file account, the register account, day,
    amount and ``within_days`` of each such leg) the row is that transfer
    and is not booked here, else it keeps the file's category and is counted
    ``unpaired``. A row and a leg pair as the register half pairs two
    registers' sides (#893, ``_pair_with_register``): dated up to the
    smaller of the two entries' ``within_days`` apart, nearest date first,
    then file order, each once. The transfer stays on the register side's
    date, where the register half books it.

    A transfer with a register account is counted and left to the register
    import. A transfer between two investment accounts is a transfer when
    both are mapped and both sides fall inside their histories (written
    once, from the sending side), nothing at all when both are the same
    Purser account, and otherwise one uncategorized row on this side.
    Identities are content hashes in this import's own namespace, per file
    account, with an ordinal among identical rows; a day's securities row is
    identified by its day alone, so a changed day is seen, not doubled."""
    mapped = plan.mapped
    account = mapped.account
    cash = plan.cash
    for name in mapped.names:
        namespace = f"{_NAMESPACE}:{name}"
        # The amount as text (core.numkey, #1006): never a key a file can
        # make collide.
        seen: dict[tuple[date_type, str, str], int] = {}

        def identity(
            when: date_type,
            amount: Decimal,
            description: str,
            seen: dict[tuple[date_type, str, str], int] = seen,
            namespace: str = namespace,
        ) -> str:
            key = (when, number_key(amount), description)
            seen[key] = seen.get(key, 0) + 1
            return _hash(namespace, when, amount, description, seen[key])

        lines = source.cash_lines.get(name, [])
        # What the overrides decide for each income or other cash row, and
        # which rows an [Account] target pairs with a register leg.
        decided: dict[int, core_overrides.Override | None] = {}
        if matcher is not None:
            for position, line in enumerate(lines):
                if (
                    line.on <= today
                    and mapped.in_cash_history(line.on)
                    and line.kind not in _NOT_ASKED
                ):
                    decided[position] = matcher.decide(
                        file_account=name,
                        payee=line.payee,
                        amount=line.amount,
                        date=line.on,
                        file_category=line.category,
                    )
        paired_with = _pair_with_register(lines, decided, (sent or {}).get(name, []))
        securities: dict[date_type, Decimal] = {}
        for position, line in enumerate(lines):
            if line.on > today:
                cash.future_rows += 1
                continue
            if not mapped.in_cash_history(line.on):
                continue
            if line.kind == quicken.REGISTER_TRANSFER:
                cash.register_rows += 1
                cash.register_total += line.amount
            elif line.kind == quicken.SECURITIES:
                securities[line.on] = securities.get(line.on, ZERO) + line.amount
            elif line.kind == quicken.INVESTMENT_TRANSFER:
                peer = groups.get(line.peer) if line.peer is not None else None
                if peer is mapped:
                    cash.internal_transfers += 1
                    continue
                two_leg = (
                    peer is not None
                    and line.peer_on is not None
                    and line.peer_on <= today
                    and peer.in_cash_history(line.peer_on)
                )
                if two_leg and line.amount > 0:
                    continue  # written from the sending side
                if two_leg:
                    pair = f"{_NAMESPACE}-transfer:{name}>{line.peer}"
                    key = (line.on, number_key(line.amount), pair)
                    seen[key] = seen.get(key, 0) + 1
                    cash.entries.append(
                        _CashEntry(
                            line.on,
                            line.amount,
                            TRANSFER,
                            TRANSFER_DESCRIPTION,
                            _hash(pair, line.on, -line.amount, TRANSFER_DESCRIPTION, seen[key]),
                            to=peer,
                        )
                    )
                else:
                    description = f"{TRANSFER_DESCRIPTION}: {line.peer}"
                    cash.entries.append(
                        _CashEntry(
                            line.on,
                            line.amount,
                            ONE_LEG_TRANSFER,
                            description,
                            identity(line.on, line.amount, description),
                        )
                    )
            elif line.kind == quicken.OPENING:
                cash.entries.append(
                    _CashEntry(
                        line.on,
                        line.amount,
                        quicken.OPENING,
                        OPENING_DESCRIPTION,
                        identity(line.on, line.amount, OPENING_DESCRIPTION),
                    )
                )
            else:  # income, or any other cash row
                label = _label(line.category)
                if line.kind == quicken.CASH_INCOME:
                    parts = [label or "Income", line.security]
                    description = ": ".join(p for p in parts if p)
                    if line.reinvested:
                        description += " (reinvested)"
                else:
                    description = line.payee or label or "Cash"
                # The identity first: an override never moves another row's.
                content_hash = identity(line.on, line.amount, description)
                override = decided.get(position)
                if matcher is not None:
                    for missed, by_amount, by_dates in matcher.misses(
                        file_account=name,
                        payee=line.payee,
                        amount=line.amount,
                        date=line.on,
                        file_category=line.category,
                    ):
                        miss = cash.overrides.setdefault(missed.index, _OverrideTally())
                        miss.by_amount += by_amount
                        miss.by_dates += by_dates
                target = (
                    qif_import.account_target(override.category) if override is not None else None
                )
                if override is not None and target is not None:
                    tally = cash.overrides.setdefault(override.index, _OverrideTally())
                    if position in paired_with:
                        tally.paired += 1
                        tally.days_apart = max(tally.days_apart, paired_with[position])
                        continue  # the register half writes this transfer, both sides
                    tally.unpaired += 1
                    tally.unpaired_dates.append(line.on)
                    override = None
                cash.entries.append(
                    _CashEntry(
                        line.on,
                        line.amount,
                        line.kind,
                        description,
                        content_hash,
                        payee=line.payee,
                        category=(
                            override.category
                            if override is not None
                            else category_path(line.category, line.amount, category_map)
                        ),
                        file_category=line.category,
                        override=override.index if override is not None else None,
                    )
                )
        for day, amount in sorted(securities.items()):
            if amount == 0:
                continue
            cash.entries.append(
                _CashEntry(
                    day,
                    amount,
                    quicken.SECURITIES,
                    SECURITIES_DESCRIPTION,
                    _hash(namespace, day, ZERO, SECURITIES_DESCRIPTION),
                )
            )
    cash.entries.sort(key=lambda e: (e.on, e.kind, e.description))
    # A row is recorded when a transaction carries its hash, on whichever
    # account: an account the commit creates included, so the preview counts
    # what the commit writes (#1127 review: an earlier import booked the
    # rows into another account).
    stored = _stored_amounts(
        session, account.id if account is not None else None, [e.content_hash for e in cash.entries]
    )
    for entry in cash.entries:
        if entry.content_hash not in stored:
            continue
        entry.exists = True
        if entry.kind == quicken.SECURITIES and stored[entry.content_hash] != entry.amount:
            cash.changed_days.append(entry.on)


# Cash rows the category overrides are never asked about: their own kinds of
# row, booked as they are (transfers, the day's securities row, opening cash).
_NOT_ASKED = frozenset(
    {quicken.REGISTER_TRANSFER, quicken.SECURITIES, quicken.INVESTMENT_TRANSFER, quicken.OPENING}
)


def _pair_with_register(
    lines: Sequence[Any],
    decided: dict[int, core_overrides.Override | None],
    legs: Sequence[tuple[str, date_type, Decimal, int]],
) -> dict[int, int]:
    """Which cash rows an ``[Account]`` entry sends are the register half's
    transfer (#893, #894), as {row position: days apart}. A row and a leg
    the register half books into this account pair when the leg comes from
    the row's target account with the same amount on this side, dated up to
    the smaller of the two entries' ``within_days`` apart; nearest date
    first, then file order (the row's, then the leg's), each once: the
    choice the register half makes between two registers
    (``qif_import._pair_across_days``)."""
    # The pairs a greedy pass over every candidate (days apart, row, leg)
    # sorted takes, found without listing the candidates (#960: N rows and N
    # legs of one amount held N² of them). For one distance, a row still free
    # takes the free leg with the smallest position among those at that
    # distance; the legs are queued per (account, day, amount) in file order.
    rows_asked: list[tuple[int, str, Any, int]] = []
    for position, override in sorted(decided.items()):
        target = qif_import.account_target(override.category) if override is not None else None
        if override is None or target is None:
            continue
        rows_asked.append((position, target, lines[position], override.window))
    reach = min(
        max((window for *_, window in rows_asked), default=-1),
        max((window for *_, window in legs), default=-1),
    )
    # The amount as text (core.numkey, #1006).
    queues: dict[tuple[str, date_type, str], deque[tuple[int, int]]] = {}
    for leg_at, (peer, when, amount, window) in enumerate(legs):
        queues.setdefault((peer, when, number_key(amount)), deque()).append((leg_at, window))
    chosen: list[tuple[int, int, int]] = []
    used: set[int] = set()
    for gap in range(reach + 1):
        apart = timedelta(days=gap)
        # A row paired, or whose window is narrower than ``gap``, is out for
        # good: distances only grow. So is such a leg.
        rows_asked = [r for r in rows_asked if r[3] >= gap]
        still: list[tuple[int, str, Any, int]] = []
        for row in rows_asked:
            position, target, line, _window = row
            best: int | None = None
            wanted = number_key(line.amount)
            for day in qif_import._days_around(line.on, apart) if gap else [line.on]:
                queue = queues.get((target, day, wanted))
                while queue and (queue[0][0] in used or queue[0][1] < gap):
                    queue.popleft()
                if queue and (best is None or queue[0][0] < best):
                    best = queue[0][0]
            if best is None:
                still.append(row)
                continue
            used.add(best)
            chosen.append((gap, position, best))
        rows_asked = still
    chosen.sort()
    return {position: gap for gap, position, _leg_at in chosen}


def _tally_overrides(plan: _AccountPlan) -> None:
    """Count each override's category decisions once the plan knows which
    rows are new (#894)."""
    for entry in plan.cash.entries:
        if entry.override is None:
            continue
        tally = plan.cash.overrides.setdefault(entry.override, _OverrideTally())
        if entry.exists:
            tally.already += 1
        else:
            tally.rows += 1
            tally.amount += entry.amount


def _file_import_clause() -> Any:
    """SQL: the enclosing ``transactions`` row is a file import's (origin
    ``import`` with no source fetch): either half of this import, in this run
    or an earlier one, or another file import. Every other row is one Purser
    held: the feed's, a row entered by hand, by an agent or a rule, a
    true-up, a starting balance."""
    return (Transaction.origin == core_ledger.Origin.IMPORT.value) & (
        Transaction.source_fetch_id.is_(None)
    )


def _file_rows_before(session: Session, account_id: uuid.UUID, day: date_type) -> Decimal:
    """What the file imports' rows dated before ``day`` brought the account:
    the cash a handover takes out (#896). Each row counts once, at the amount
    the file gave it, whatever was done to it since (#1220): a corrected or
    voided posted row stays posted under its correction, an unlinked one is
    its clone, and a linked one is void (``_linked_file_cash``)."""
    total = session.execute(
        select(func.coalesce(func.sum(Posting.amount), 0))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id == account_id,
            Transaction.status.in_(["pending", "posted"]),
            Transaction.date < day,
            _file_import_clause(),
        )
    ).scalar_one()
    return Decimal(total) + _linked_file_cash(session, account_id, day)


def _linked_file_cash(session: Session, account_id: uuid.UUID, day: date_type) -> Decimal:
    """What the sum over live file rows is off by because rows were linked
    into transfers (#1220). Linking voids a row, or the correction that
    replaced it, and the transfer's leg stands for it.

    A transfer has one leg on the account, for the cash of every row of the
    account linked into it. Whose cash that is, the oldest record of it
    says: of those rows and of the leg, each followed back to the row it
    began as. The file brought it when that is the file's row, which then
    counts although it is void. Otherwise the account had the cash before
    the file's row came: a person's entry or the feed's row linked into the
    same transfer, or the other side made a transfer to this account
    earlier. The file's row was a second record of it and the link took it
    out of the account, so it does not count, not even through a posted
    original under a correction. Nor does it when a file import wrote the
    leg itself, which the sum already counts.

    The transfer's own age says nothing: a link writes a new one for cash
    the account may have had for years."""
    linked = {
        row_id: into
        for row_id, into in session.execute(
            select(Transaction.id, Transaction.superseded_by)
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account_id,
                Transaction.status == "void",
                Transaction.superseded_by.is_not(None),
                transfers.linked_original_clause(),
            )
        )
        if into is not None
    }
    if not linked:
        return ZERO
    earlier = lineage.ancestry(session, {*linked, *linked.values()})
    history_ids = {*earlier, *(row_id for ids in earlier.values() for row_id in ids)}
    # Of all those rows, the ones with a leg on the account.
    here = {
        row.id: row
        for row in session.execute(
            select(
                Transaction.id,
                Transaction.status,
                Transaction.date,
                Transaction.created_at,
                _file_import_clause().label("from_file"),
                func.sum(Posting.amount).label("amount"),
            )
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(id_in(Transaction.id, history_ids), Posting.account_id == account_id)
            .group_by(Transaction.id)
        )
    }

    def line(row_id: uuid.UUID) -> list[Any]:
        """The row and what it was before, newest first, on the account."""
        return [here[i] for i in (row_id, *earlier[row_id]) if i in here]

    # Per transfer, the lines of the rows linked into it. A row that came
    # back from a link is its own clone's history, no link.
    joined: dict[uuid.UUID, list[list[Any]]] = {}
    for row_id, into in linked.items():
        if row_id not in earlier[into]:
            joined.setdefault(into, []).append(line(row_id))
    total = ZERO
    for into, lines in joined.items():
        leg = line(into)
        counts = (
            bool(leg)
            and here[into].status in ("pending", "posted")
            and not leg[-1].from_file  # the sum has it
        )
        # Rows written in one transaction share a time: the file's come first.
        oldest = min(
            (rows[-1] for rows in (*lines, leg) if rows),
            key=lambda row: (row.created_at, not row.from_file),
        )
        for rows in lines:
            file_row = next((row for row in rows if row.from_file), None)
            if file_row is None or file_row.date >= day:
                continue
            brought = counts and rows[-1] is oldest
            summed = file_row.status in ("pending", "posted")
            total += (int(brought) - int(summed)) * Decimal(file_row.amount)
    return total


def _live(rows: Sequence[quicken_import.PlannedRow]) -> list[quicken_import.PlannedRow]:
    """The planned rows a balance counts: pending and posted."""
    return [r for r in rows if r.status in ("pending", "posted")]


def _incoming(plans: Sequence[_AccountPlan]) -> dict[int, list[tuple[date_type, Decimal]]]:
    """Per receiving account (``id`` of its ``_Mapped``), the new transfers
    other investment accounts of the request write to it: day and amount."""
    incoming: dict[int, list[tuple[date_type, Decimal]]] = {}
    for plan in plans:
        for entry in plan.cash.new:
            if entry.kind == TRANSFER and entry.to is not None:
                incoming.setdefault(id(entry.to), []).append((entry.on, -entry.amount))
    return incoming


def _plan_handovers(session: Session, plans: Sequence[_AccountPlan]) -> None:
    """For an account whose feed keeps its balance true and whose cash stops
    at a cutoff: what must be posted ON the cutoff so that the file's cash
    before it sums to nothing from then on. The feed's own true-ups made its
    days right against the rows Purser held; the file's rows carried into
    them would count twice until the next sync. So the handover takes out
    what file imports booked before the cutoff (this run's rows of both
    halves, the register half's planned ones in a one-request preview, and
    earlier runs'), less what earlier handovers took out, and leaves every
    row Purser held alone (#896, #901)."""
    incoming = _incoming(plans)
    for plan in plans:
        mapped = plan.mapped
        account = mapped.account
        if account is None or mapped.cash_cutoff is None or not plan.true_up:
            continue
        if plan.refusal is not None:
            continue
        cutoff = mapped.cash_cutoff
        booked = _stored_amounts(session, account.id, _handover_hashes(account.id, cutoff))
        after = (
            _file_rows_before(session, account.id, cutoff)
            + sum((e.amount for e in plan.cash.new if e.on < cutoff), ZERO)
            + sum((a for d, a in incoming.get(id(mapped), []) if d < cutoff), ZERO)
            + sum((r.amount for r in _live(plan.register_rows) if r.on < cutoff), ZERO)
        )
        needed = -after - sum(booked.values(), ZERO)
        plan.cash.handover = needed if needed != 0 else None


def _plan_carries(session: Session, source: quicken.InvestmentFile, plan: _AccountPlan) -> None:
    """An account without a handover that holds cash rows of its own after
    the file's cash ends (#898): the file's cash at its end then carries
    into every later balance, on top of Purser's own rows. Said, never
    changed."""
    account = plan.mapped.account
    if account is None or plan.refusal is not None or plan.cash.handover is not None:
        return
    if plan.true_up and plan.mapped.cash_cutoff is not None:
        return  # a handover takes the file's cash out on the cutoff
    cutoff = plan.mapped.cash_cutoff
    if cutoff is not None:
        last = cutoff - timedelta(days=1)
    else:
        days = [day for name in plan.names for day, _a in source.cash.get(name, [])]
        if not days:
            return
        last = max(days)
    held = session.execute(
        select(func.count(func.distinct(Transaction.id)))
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(
            Posting.account_id == account.id,
            Transaction.status.in_(["pending", "posted"]),
            Transaction.date > last,
            ~_file_import_clause(),
        )
    ).scalar_one()
    if not held:
        return
    in_file = sum((file_cash(source, name, last) for name in plan.names), ZERO)
    plan.cash.carries = {"as_of": last, "file_cash": in_file, "held_rows": int(held)}


def _plan_cutoff_check(
    session: Session, source: quicken.InvestmentFile, plan: _AccountPlan
) -> None:
    """For a mapped account with a feed (#896, as the register half's
    ``cutoff_check``): the file's cash on the day before the first feed row
    beside the ledger's that day, and per candidate cash cutoff (the
    suggested one, the first row Purser holds from any source; the first
    feed row's date; three days before it, the old suggestion; the
    request's) the file's cash before it, the file's lines between it and
    the first feed row that neither the import nor the feed books
    (``left_out``), the ones from the first feed row up to it that the
    import books beside the feed's (``overlap``), and the rows Purser held
    before it, which stay (``held``)."""
    account = plan.mapped.account
    first_feed = plan.first_feed_row
    if account is None or first_feed is None:
        return
    suggested = plan.first_held_row or first_feed
    lines = sorted(
        (line.on, line.amount)
        for name in plan.names
        for line in source.cash_lines.get(name, [])
        if line.amount != 0
    )

    def block(selected: list[tuple[date_type, Decimal]]) -> dict[str, Any]:
        return {"rows": len(selected), "total": _money(sum((a for _d, a in selected), ZERO))}

    held_rows = list(
        session.execute(
            select(Transaction.date, func.sum(Posting.amount))
            .join(Posting, Posting.transaction_id == Transaction.id)
            .where(
                Posting.account_id == account.id,
                Transaction.status.in_(["pending", "posted"]),
                Transaction.date < max(suggested, first_feed, plan.mapped.cash_cutoff or suggested),
                ~_file_import_clause(),
            )
            .group_by(Transaction.id, Transaction.date)
        )
    )
    candidates: list[date_type] = [suggested]
    for candidate in (
        first_feed,
        first_feed - qif_import.DEFAULT_CUTOFF_MARGIN,
        plan.mapped.cash_cutoff,
    ):
        if candidate is not None and candidate not in candidates:
            candidates.append(candidate)
    plan.cutoff_check = {
        "first_feed_date": first_feed,
        "file_balance": _money(sum((a for d, a in lines if d < first_feed), ZERO)),
        "ledger_balance": _money(_balance_before(session, account.id, first_feed)),
        "choices": [
            {
                "cutoff": cutoff,
                "suggested": cutoff == suggested,
                "requested": cutoff == plan.mapped.cash_cutoff,
                "file_balance": _money(sum((a for d, a in lines if d < cutoff), ZERO)),
                "left_out": block([(d, a) for d, a in lines if cutoff <= d < first_feed]),
                "overlap": block([(d, a) for d, a in lines if first_feed <= d < cutoff]),
                "held": block([(d, Decimal(a)) for d, a in held_rows if d < cutoff]),
            }
            for cutoff in candidates
        ],
    }


# ---------------------------------------------------------------------------
# Closes
# ---------------------------------------------------------------------------


def _held_ranges(
    steps: Sequence[history.Step], last: date_type
) -> list[tuple[date_type, date_type]]:
    """The inclusive day ranges a symbol is held on one account, the open
    last one ending on ``last``."""
    out: list[tuple[date_type, date_type]] = []
    for index, step in enumerate(steps):
        if step.quantity <= 0:
            continue
        end = steps[index + 1].on - timedelta(days=1) if index + 1 < len(steps) else last
        if end >= step.on:
            out.append((step.on, end))
    return out


def _merged_quotes(
    source: quicken.InvestmentFile, securities: Sequence[str]
) -> tuple[list[tuple[date_type, Decimal]], int]:
    """The closes of the file securities recorded under one symbol, one per
    day: where two of them disagree on a day the one with the longer price
    history wins. Returns the closes and the days they disagreed."""
    ranked = sorted(set(securities), key=lambda name: (-len(source.quotes.get(name, [])), name))
    merged: dict[date_type, Decimal] = {}
    disagreements = 0
    for name in ranked:
        for day, close in source.quotes.get(name, []):
            if day not in merged:
                merged[day] = close
            elif merged[day] != close:
                disagreements += 1
    return sorted(merged.items()), disagreements


def _planned_closes(
    source: quicken.InvestmentFile,
    plans: Sequence[_AccountPlan],
    *,
    price_dates: str,
    today: date_type,
) -> tuple[dict[str, dict[date_type, Decimal]], dict[str, int]]:
    """Per symbol, the file's closes this import records: every close dated
    while a mapped account holds the symbol, and the one in effect on the
    first such day. ``month_end`` keeps of those the last close of each month,
    the close in effect on every day a share count changed, and the newest."""
    ranges: dict[str, list[tuple[date_type, date_type]]] = {}
    change_days: dict[str, set[date_type]] = {}
    securities: dict[str, set[str]] = {}
    for plan in plans:
        if plan.refusal is not None:
            continue
        last = plan.last_day or today
        closed_on = plan.mapped.closed_on
        if closed_on is not None and closed_on < last:
            last = closed_on
        conflicted = {p.symbol for p in plan.plans if p.conflict is not None}
        for item in plan.histories:
            if item.symbol in conflicted:
                continue
            held = _held_ranges(item.steps, last)
            if not held:
                continue
            ranges.setdefault(item.symbol, []).extend(held)
            change_days.setdefault(item.symbol, set()).update(s.on for s in item.steps)
            securities.setdefault(item.symbol, set()).update(item.securities)
    out: dict[str, dict[date_type, Decimal]] = {}
    disagreements: dict[str, int] = {}
    for symbol, held in ranges.items():
        quotes, disagreed = _merged_quotes(source, sorted(securities[symbol]))
        if disagreed:
            disagreements[symbol] = disagreed
        chosen: dict[date_type, Decimal] = {}
        for start, end in held:
            first = quicken.close_on(quotes, start)
            if first is not None:
                chosen[first[0]] = first[1]
            for day, close in quotes:
                if start <= day <= end and day <= today:
                    chosen[day] = close
        if price_dates == "month_end" and chosen:
            keep: set[date_type] = {max(chosen)}
            by_month: dict[tuple[int, int], date_type] = {}
            for day, _close in quotes:
                key = (day.year, day.month)
                if key not in by_month or day > by_month[key]:
                    by_month[key] = day
            keep.update(day for day in by_month.values() if day in chosen)
            for day in change_days[symbol]:
                effective = quicken.close_on(quotes, day)
                if effective is not None and effective[0] in chosen:
                    keep.add(effective[0])
            chosen = {day: close for day, close in chosen.items() if day in keep}
        if chosen:
            out[symbol] = chosen
    return out, disagreements


def _unreplaced(
    session: Session, planned: dict[str, dict[date_type, Decimal]], *, replace: bool
) -> tuple[dict[str, dict[date_type, Decimal]], dict[str, int]]:
    """The planned closes less the ones that would replace a different
    manual close already stored for the same symbol and date (#926), and
    per symbol how many those are. A close entered by hand is left alone
    unless the request asks to replace it (``replace_closes``): the audit
    trail says how many closes an import replaced, not their old values."""
    if replace:
        return planned, {}
    stored = prices.manual_closes(session, planned)
    out: dict[str, dict[date_type, Decimal]] = {}
    kept: dict[str, int] = {}
    for symbol, by_date in planned.items():
        have = stored.get(symbol, {})
        rest = {day: close for day, close in by_date.items() if have.get(day, close) == close}
        if len(rest) < len(by_date):
            kept[symbol] = len(by_date) - len(rest)
        if rest:
            out[symbol] = rest
    return out, kept


def _close_counts(
    session: Session, planned: dict[str, dict[date_type, Decimal]], kept: dict[str, int]
) -> dict[str, dict[str, int]]:
    stored = prices.manual_closes(session, planned)
    out: dict[str, dict[str, int]] = {}
    for symbol in sorted({*planned, *kept}):
        by_date = planned.get(symbol, {})
        have = stored.get(symbol, {})
        new = sum(1 for day in by_date if day not in have)
        changed = sum(1 for day, close in by_date.items() if day in have and have[day] != close)
        out[symbol] = {
            "to_record": new,
            "to_replace": changed,
            "to_keep": kept.get(symbol, 0),
            "already": len(by_date) - new - changed,
        }
    return out


# ---------------------------------------------------------------------------
# The reconciliation report
# ---------------------------------------------------------------------------


def _report_days(
    source: quicken.InvestmentFile, names: Sequence[str], today: date_type
) -> list[date_type]:
    """Every year end from the year the mapped accounts' history starts, and
    today."""
    firsts = [
        position.changes[0].on
        for name in names
        for position in source.positions_of(name)
        if position.changes
    ]
    firsts += [source.cash[name][0][0] for name in names if source.cash.get(name)]
    if not firsts:
        return [today]
    days = [
        date_type(year, 12, 31)
        for year in range(min(firsts).year, today.year)
        if date_type(year, 12, 31) < today
    ]
    return [*days, today]


def file_value(source: quicken.InvestmentFile, account: str, day: date_type) -> tuple[Decimal, int]:
    """What the file says ``account``'s securities were worth at the end of
    ``day``: for every position its shares times the close in effect. Returns
    the value and how many held positions had no close yet."""
    total = ZERO
    unpriced = 0
    for position in source.positions_of(account):
        quantity = quicken.quantity_on(position.holdings(), day)
        if quantity == 0:
            continue
        close = quicken.close_on(source.quotes.get(position.security, []), day)
        if close is None:
            unpriced += 1
            continue
        total += core.money(quantity * close[1])
    return total, unpriced


def file_cash(source: quicken.InvestmentFile, account: str, day: date_type) -> Decimal:
    """The file's cash balance of ``account`` at the end of ``day``."""
    return sum((amount for when, amount in source.cash.get(account, []) if when <= day), ZERO)


def file_net_worth(source: quicken.InvestmentFile, day: date_type) -> Decimal:
    """The file's net worth at the end of ``day``: every account's cash and
    every investment account's securities."""
    total = sum((file_cash(source, name, day) for name in source.cash), ZERO)
    for account in source.accounts:
        total += file_value(source, account.name, day)[0]
    return total


def _ledger_cash(
    session: Session, account_ids: Sequence[uuid.UUID], days: Sequence[date_type]
) -> dict[uuid.UUID, dict[date_type, Decimal]]:
    """Each account's cash in Purser at the end of each day: its pending and
    posted postings dated on or before it (what net worth counts)."""
    out: dict[uuid.UUID, dict[date_type, Decimal]] = {
        a: dict.fromkeys(days, ZERO) for a in account_ids
    }
    if not account_ids or not days:
        return out
    rows = session.execute(
        select(Posting.account_id, Transaction.date, func.sum(Posting.amount))
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(
            Posting.account_id.in_(list(account_ids)),
            Transaction.status.in_(["pending", "posted"]),
        )
        .group_by(Posting.account_id, Transaction.date)
    )
    for account_id, when, amount in rows:
        for day in days:
            if when <= day:
                out[account_id][day] += Decimal(amount)
    return out


def _register_transfers(source: quicken.InvestmentFile, name: str, day: date_type) -> Decimal:
    """What ``name``'s transfers with register accounts add up to by the end
    of ``day``: the part of its cash the register import brings."""
    return sum(
        (
            line.amount
            for line in source.cash_lines.get(name, [])
            if line.kind == quicken.REGISTER_TRANSFER and line.on <= day
        ),
        ZERO,
    )


def _reconciliation(
    session: Session,
    source: quicken.InvestmentFile,
    plans: Sequence[_AccountPlan],
    *,
    today: date_type,
    left_out: Collection[str] = (),
) -> dict[str, Any]:
    """Per mapped account and for the whole file, at every year end and
    today: what the file says against what Purser shows now. Holdings and
    cash are separate figures: an account's total is their sum. Two file
    accounts mapped to one Purser account are compared as their sum. The
    file's net worth is also given without the file accounts the request
    leaves out (#899), whose value is otherwise part of the difference."""
    names = [name for plan in plans for name in plan.names]
    days = _report_days(source, names, today)
    worth = networth.net_worth_on(session, days)
    accounts = [plan.mapped.account for plan in plans if plan.mapped.account is not None]
    cash = _ledger_cash(session, [a.id for a in accounts], days)
    values: dict[uuid.UUID, dict[date_type, Decimal]] = {}
    for day in days:
        for line in worth[day]["breakdown"]:
            values.setdefault(line["account_id"], {})[day] = Decimal(line["value"])
    out_accounts: list[dict[str, Any]] = []
    for plan in plans:
        mapped = plan.mapped
        account = mapped.account
        rows: list[dict[str, Any]] = []
        cash_reproduced = True
        # A feed that keeps the account's cash true took over on the cash
        # cutoff: the handover there took out every file row before it, the
        # legs an override booked among them, so from that day on the
        # ledger's cash holds none of them (#986).
        handed_over = plan.true_up and mapped.cash_cutoff is not None
        for day in days:
            value, unpriced = ZERO, 0
            in_file = register = ZERO
            in_cash_history = mapped.in_cash_history(day)
            booked = (
                ZERO
                if handed_over and not in_cash_history
                else sum((amount for on, amount in plan.booked_by_overrides if on <= day), ZERO)
            )
            for name in plan.names:
                one, missing = file_value(source, name, day)
                value += one
                unpriced += missing
                in_file += file_cash(source, name, day)
                register += _register_transfers(source, name, day)
            ledger_cash = cash[account.id][day] if account is not None else ZERO
            total = values.get(account.id, {}).get(day, ZERO) if account is not None else ZERO
            ledger_value = total - ledger_cash
            if in_cash_history and in_file + booked != ledger_cash:
                cash_reproduced = False
            rows.append(
                {
                    "as_of": day,
                    "file_value": _money(value),
                    "purser_value": _money(ledger_value),
                    "value_difference": _money(ledger_value - value),
                    "file_cash": _money(in_file),
                    "purser_cash": _money(ledger_cash),
                    "cash_difference": _money(ledger_cash - in_file),
                    "booked_by_overrides": _money(booked),
                    "cash_unexplained": _money(ledger_cash - in_file - booked),
                    "file_register_transfers": _money(register),
                    "file_total": _money(value + in_file),
                    "purser_total": _money(total),
                    "unpriced_in_file": unpriced,
                    "in_history": mapped.cutoff is None or day < mapped.cutoff,
                    "in_cash_history": in_cash_history,
                }
            )
        out_accounts.append(
            {
                "file_accounts": plan.names,
                "account": account.path if account is not None else None,
                "balances": rows,
                "cash_reproduced": cash_reproduced,
                "cutoff_notes": plan.cutoff_notes,
            }
        )
    left = sorted({name for name in left_out if name in source.cash or source.account(name)})
    totals: list[dict[str, Any]] = []
    for day in days:
        in_file = file_net_worth(source, day)
        in_purser = Decimal(worth[day]["net_worth"])
        outside = sum(
            (file_cash(source, name, day) + file_value(source, name, day)[0] for name in left),
            ZERO,
        )
        totals.append(
            {
                "as_of": day,
                "file_net_worth": _money(in_file),
                "purser_net_worth": _money(in_purser),
                "difference": _money(in_purser - in_file),
                "file_left_out": _money(outside),
                "file_net_worth_without_left_out": _money(in_file - outside),
                "difference_without_left_out": _money(in_purser - in_file + outside),
            }
        )
    return {"accounts": out_accounts, "net_worth": totals, "left_out_file_accounts": left}


# ---------------------------------------------------------------------------
# Preview and commit
# ---------------------------------------------------------------------------

NOT_IMPORTED = (
    "No trade, tax lot or realized gain is imported: Purser records what each account held, "
    "what it was worth and its cash. The cash side of a day's trades is one row against "
    "equity.securities, never spending or income; dividends and interest are income. Cost "
    "basis comes from the broker's own file. Transfers between an investment account and a "
    "bank, card or loan account come with the register import: map the account there too, "
    "or its cash here stays short by them."
)


@dataclass(frozen=True)
class _Context:
    """What the rest of the request tells this half: the category overrides
    (``matcher``, #894), the legs the register half writes from lines it
    sends to an investment account (``sent``), and, before the register half
    has written (a one-request preview), what it adds on each investment
    account (``register``, #889, #901). ``left_out``: the file accounts the
    request leaves out, for the net-worth comparison (#899)."""

    matcher: core_overrides.Matcher | None = None
    sent: dict[str, list[tuple[str, date_type, Decimal, int]]] = field(default_factory=dict)
    register: dict[str, list[quicken_import.PlannedRow]] | None = None
    left_out: tuple[str, ...] = ()


def _plans(
    session: Session,
    source: quicken.InvestmentFile,
    mapping: Sequence[_Mapped],
    symbols: dict[str, str | None],
    category_map: dict[str, str | None],
    *,
    today: date_type,
    context: _Context | None = None,
) -> list[_AccountPlan]:
    context = context or _Context()
    # One path per file category, as the register half roots it (#821).
    category_map = qif_import.rooted_map(
        (
            (line.category, line.amount)
            for lines in source.cash_lines.values()
            for line in lines
            if line.category is not None and line.category not in _INCOME_CATEGORIES
        ),
        source.category_kinds,
        category_map,
    )
    limit = get_settings().import_max_override_checks
    if context.matcher is not None and limit:
        # Refuse before any matching a request whose overrides could cost
        # more than PURSER_IMPORT_MAX_OVERRIDE_CHECKS (line, entry) checks
        # over these cash rows (#970).
        payees = [
            line.payee
            for mapped in mapping
            for name in mapped.names
            for line in source.cash_lines.get(name, [])
        ]
        matcher = context.matcher
        try:
            core_overrides.check_pairs(
                matcher.pairs(payees, limit),
                lines=len(payees),
                entries=len(matcher.overrides),
                limit=limit,
            )
        except core_overrides.OverrideWorkError as exc:
            raise LedgerError(str(exc)) from exc
    groups = {name: mapped for mapped in mapping for name in mapped.names}
    plans = [_plan_account(session, source, mapped, symbols, today=today) for mapped in mapping]
    sent = {name: list(legs) for name, legs in context.sent.items()}  # consumed by pairing
    for plan in plans:
        if context.register is not None:
            plan.register_rows = [
                row for name in plan.names for row in context.register.get(name, [])
            ]
        if plan.refusal is None:
            _plan_cash(
                session,
                source,
                plan,
                groups,
                category_map,
                today=today,
                matcher=context.matcher,
                sent=sent,
            )
            _tally_overrides(plan)
    # What pairing left of ``sent`` is booked on the account with no file row
    # behind it: the reconciliation explains that much cash (#949).
    for plan in plans:
        plan.booked_by_overrides = [
            (day, amount)
            for name in plan.names
            for _peer, day, amount, _window in sent.get(name, [])
        ]
    _plan_handovers(session, plans)
    incoming = _incoming(plans)
    for plan in plans:
        _plan_carries(session, source, plan)
        _plan_cutoff_check(session, source, plan)
        if plan.refusal is None:
            extra = [
                *plan.register_rows,
                *(quicken_import.PlannedRow(e.on, e.amount, "posted") for e in plan.cash.new),
                *(
                    quicken_import.PlannedRow(day, amount, "posted")
                    for day, amount in incoming.get(id(plan.mapped), [])
                ),
            ]
            plan.closing = _closing(session, plan, today=today, extra=extra)
    return plans


def _cash_view(plan: _AccountPlan) -> dict[str, Any]:
    cash = plan.cash
    by_kind: dict[str, int] = {}
    for entry in cash.new:
        by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
    return {
        "rows_to_record": len(cash.new),
        "already_recorded": len(cash.entries) - len(cash.new),
        "securities_days": by_kind.get(quicken.SECURITIES, 0),
        "income_rows": by_kind.get(quicken.CASH_INCOME, 0),
        "other_rows": by_kind.get(quicken.CASH_ROW, 0) + by_kind.get(quicken.OPENING, 0),
        "transfers": by_kind.get(TRANSFER, 0),
        "one_leg_transfers": by_kind.get(ONE_LEG_TRANSFER, 0),
        "internal_transfers": cash.internal_transfers,
        "register_transfers": cash.register_rows,
        "register_transfers_total": _money(cash.register_total),
        "changed_days": sorted(cash.changed_days),
        "future_rows": cash.future_rows,
        "handover": _money(cash.handover) if cash.handover is not None else None,
        "register_planned": (
            {
                "rows": len(_live(plan.register_rows)),
                "total": _money(sum((r.amount for r in _live(plan.register_rows)), ZERO)),
            }
            if plan.register_rows
            else None
        ),
        "carries": (
            {
                "as_of": cash.carries["as_of"],
                "file_cash": _money(cash.carries["file_cash"]),
                "held_rows": cash.carries["held_rows"],
            }
            if cash.carries is not None
            else None
        ),
    }


def _account_view(plan: _AccountPlan) -> dict[str, Any]:
    account = plan.mapped.account
    create = plan.mapped.create
    feeds = account is not None and account.holdings_source == "feed"
    days = [step.on for item in plan.histories for step in item.steps]
    writes = [w for p in plan.plans if p.conflict is None for w in p.writes]
    return {
        "file_accounts": plan.names,
        "account": account.path if account is not None else None,
        "will_create": (
            {"name": create.name, "type": "brokerage", "path": create.path}
            if create is not None
            else None
        ),
        "holdings_source": plan.holdings_source,
        "switch_to_manual": plan.switch_to_manual,
        "default_cutoff": plan.first_feed if feeds else None,
        "cutoff": plan.mapped.cutoff,
        # One suggestion in both halves (#896): the first row Purser holds on
        # an account with a feed, from any source but a file import.
        "default_cash_cutoff": (
            (plan.first_held_row or plan.first_feed_row)
            if plan.first_feed_row is not None
            else None
        ),
        "cash_cutoff": plan.mapped.cash_cutoff,
        "cutoff_check": plan.cutoff_check,
        "refusal": plan.refusal,
        "positions": len(plan.histories),
        "first_day": min(days) if days else None,
        "last_day": max(days) if days else None,
        "quantities_to_record": sum(
            1 for w in writes if w.kind == core.SET_QUANTITY and w.reverses is None
        ),
        "splits_to_record": sum(1 for w in writes if w.kind == core.SPLIT),
        "already_recorded": sum(p.already for p in plan.plans if p.conflict is None),
        "splits_folded": sum(i.folded_splits for i in plan.histories)
        + sum(p.folded_splits for p in plan.plans),
        "negative_days": sum(i.negative_days for i in plan.histories),
        "future_days": plan.future_days,
        "needs_symbol": sorted(plan.needs_symbol),
        "conflicts": plan.conflicts,
        "later_counts": plan.later_counts,
        "cutoff_notes": plan.cutoff_notes,
        "cash": _cash_view(plan),
        "closing": plan.closing,
    }


def _file_accounts(
    source: quicken.InvestmentFile, plans: Sequence[_AccountPlan]
) -> list[dict[str, Any]]:
    by_name = {name: plan for plan in plans for name in plan.names}
    views = {id(plan): _account_view(plan) for plan in plans}
    out: list[dict[str, Any]] = []
    for file_account in source.accounts:
        positions = [p for p in source.positions_of(file_account.name) if p.changes]
        days = [change.on for p in positions for change in p.changes]
        lines = source.cash_lines.get(file_account.name, [])
        plan = by_name.get(file_account.name)
        out.append(
            {
                "file_account": file_account.name,
                "quicken_type": file_account.quicken_type,
                "closed": file_account.closed,
                "closed_on": file_account.closed_on,
                "currency": file_account.currency,
                "securities": len(positions),
                "share_changes": sum(len(p.changes) for p in positions),
                "cash_lines": len(lines),
                "first_day": min(days) if days else None,
                "last_day": max(days) if days else None,
                "suggested_path": suggested_path(file_account.name),
                "plan": views[id(plan)] if plan is not None else None,
            }
        )
    return out


def _securities(
    session: Session,
    source: quicken.InvestmentFile,
    symbols: dict[str, str | None],
    plans: Sequence[_AccountPlan],
    closes: dict[str, dict[date_type, Decimal]],
    disagreements: dict[str, int],
    kept: dict[str, int],
    by_hand: Collection[str],
) -> list[dict[str, Any]]:
    """Every security a file account holds or held, with the symbol it is
    recorded under and, for the mapped ones, its closes and whether the
    price providers skip its symbol after this request (``by_hand``)."""
    held: dict[str, set[str]] = {}
    for (owner, held_name), position in source.positions.items():
        if position.changes:
            held.setdefault(held_name, set()).add(owner)
    mapped_names = {name for plan in plans for name in plan.names}
    counts = _close_counts(session, closes, kept)
    out: list[dict[str, Any]] = []
    for name in sorted(held):
        security = source.securities[name]
        quotes = source.quotes.get(name, [])
        symbol = symbols.get(name)
        in_use = bool(held[name] & mapped_names)
        out.append(
            {
                "security": name,
                "ticker": security.ticker,
                "symbol": symbol,
                "needs_symbol": symbol is None and in_use,
                "accounts": len(held[name]),
                "mapped": in_use,
                "quotes_in_file": len(quotes),
                "first_quote": quotes[0][0] if quotes else None,
                "last_quote": quotes[-1][0] if quotes else None,
                "closes": counts.get(symbol) if symbol is not None and in_use else None,
                "close_disagreements": disagreements.get(symbol, 0) if symbol else 0,
                "skip_providers": symbol is not None and symbol in by_hand,
            }
        )
    return out


def _categories(session: Session, plans: Sequence[_AccountPlan]) -> list[dict[str, Any]]:
    """Each file category the mapped accounts' cash rows use, with the path
    it resolves to and whether that category exists yet."""
    found: dict[tuple[str | None, str | None], list[Decimal]] = {}
    for plan in plans:
        for entry in plan.cash.entries:
            if entry.kind in (quicken.CASH_INCOME, quicken.CASH_ROW):
                found.setdefault((entry.file_category, entry.category), []).append(entry.amount)
    paths = {path for _file, path in found if path is not None}
    existing = (
        set(session.execute(select(Account.path).where(Account.path.in_(paths))).scalars())
        if paths
        else set()
    )
    return [
        {
            "file_category": file_category,
            "path": path,
            "exists": path is None or path in existing,
            "rows": len(amounts),
            "total": _money(sum(amounts, ZERO)),
        }
        for (file_category, path), amounts in sorted(
            found.items(), key=lambda item: (item[0][0] or "", item[0][1] or "")
        )
    ]


# The most single cash rows the balance-only report lists (#983).
_BALANCE_LARGEST = 20


def _balance_only_view(plans: Sequence[_AccountPlan], names: frozenset[str]) -> dict[str, Any]:
    """The investment accounts' cash rows that go to the balance-adjustments
    category (#983), out of spending and income: per file account, year and
    file category, the rows this run books and those an earlier run holds,
    and the largest rows it books, as the register half reports its lines.
    ``balance_only_unused``: the request's names no cash row of these
    accounts carries."""
    target = ledger_service.BALANCE_ADJUSTMENTS_PATH
    booked: dict[tuple[str, int, str | None], list[Any]] = {}
    held: dict[tuple[str, int, str | None], list[Any]] = {}
    used: set[str] = set()
    largest: list[tuple[str, date_type, Decimal, str | None]] = []
    for plan in plans:
        account = ", ".join(plan.names)
        for entry in plan.cash.entries:
            if entry.file_category is not None:
                used.add(entry.file_category)
            if entry.category != target or entry.kind not in (
                quicken.CASH_INCOME,
                quicken.CASH_ROW,
            ):
                continue
            key = (account, entry.on.year, entry.file_category)
            slot = (held if entry.exists else booked).setdefault(key, [0, ZERO])
            slot[0] += 1
            slot[1] += entry.amount
            if not entry.exists:
                largest.append((account, entry.on, entry.amount, entry.file_category))
    every = set(booked) | set(held)
    qif_import.check_balance_only_rows(len(every))
    keys = sorted(every, key=lambda k: (k[0], k[1], k[2] is None, k[2] or ""))
    empty = [0, ZERO]
    return {
        "balance_only": [
            {
                "file_account": name,
                "year": year,
                "file_category": category,
                "lines": booked.get((name, year, category), empty)[0],
                "amount": str(booked.get((name, year, category), empty)[1]),
                "already_imported": {
                    "lines": held.get((name, year, category), empty)[0],
                    "amount": str(held.get((name, year, category), empty)[1]),
                },
            }
            for name, year, category in keys
        ],
        "balance_only_largest": [
            {
                "file_account": name,
                "date": when.isoformat(),
                "amount": str(amount),
                "file_category": category,
            }
            for name, when, amount, category in sorted(
                largest, key=lambda x: (-abs(x[2]), x[1], x[0])
            )[:_BALANCE_LARGEST]
        ],
        "balance_only_unused": sorted(names - used),
    }


def merge_balance_only(result: dict[str, Any], half: dict[str, Any] | None) -> None:
    """In a one-request answer, the investment half's balance-only rows join
    the register half's (their file accounts are the investment ones, which
    the register half leaves to it), the largest lines of both are listed
    together, and a name is unused only when neither half has a line under
    it (#983)."""
    if half is None:
        return
    result["balance_only"] = sorted(
        [*result.get("balance_only", []), *half.get("balance_only", [])],
        key=lambda r: (
            r["file_account"],
            r["year"],
            r["file_category"] is None,
            r["file_category"] or "",
        ),
    )
    result["balance_only_largest"] = sorted(
        [*result.get("balance_only_largest", []), *half.get("balance_only_largest", [])],
        key=lambda r: (-abs(Decimal(r["amount"])), r["date"], r["file_account"]),
    )[:_BALANCE_LARGEST]
    result["balance_only_unused"] = sorted(
        set(result.get("balance_only_unused", [])) & set(half.get("balance_only_unused", []))
    )


def _override_view(
    plans: Sequence[_AccountPlan], matcher: core_overrides.Matcher | None
) -> list[dict[str, Any]]:
    """Per category override that decided an investment cash row (#894), by
    its position in the request: the rows this run writes under it and their
    total, the ones an earlier run booked, and for an ``[Account]`` target
    the rows that are the register half's transfer (``paired``) or keep the
    file's category (``unpaired``)."""
    if matcher is None:
        return []
    totals: dict[int, _OverrideTally] = {}
    for plan in plans:
        for index, tally in plan.cash.overrides.items():
            total = totals.setdefault(index, _OverrideTally())
            total.rows += tally.rows
            total.amount += tally.amount
            total.already += tally.already
            total.paired += tally.paired
            total.unpaired += tally.unpaired
            total.days_apart = max(total.days_apart, tally.days_apart)
            total.unpaired_dates.extend(tally.unpaired_dates)
            total.by_amount += tally.by_amount
            total.by_dates += tally.by_dates
    by_index = {o.index: o for o in matcher.overrides}
    return [
        {
            "index": index,
            "category": by_index[index].category,
            "rows": tally.rows,
            "amount": _money(tally.amount),
            "already_imported": tally.already,
            "paired": tally.paired,
            "unpaired": tally.unpaired,
            "left_out_by_amount": tally.by_amount,
            "left_out_by_dates": tally.by_dates,
            **(
                {
                    "within_days": by_index[index].window,
                    "most_days_apart": tally.days_apart,
                    "unpaired_dates": [
                        when.isoformat() for when in sorted(tally.unpaired_dates)[:_DATES_SHOWN]
                    ],
                }
                if qif_import.account_target(by_index[index].category) is not None
                else {}
            ),
        }
        for index, tally in sorted(totals.items())
    ]


# The most dates an override's entry lists for its unpaired rows (#893).
_DATES_SHOWN = 20


def _revalued(
    session: Session, closes: dict[str, dict[date_type, Decimal]], *, today: date_type
) -> list[dict[str, Any]]:
    """Feed holdings whose value today changes because this import records
    closes (#897): a feed row that holds shares with no value of its own
    (decision 92) is valued from the stored close in effect on its date, so
    a close the file brings for its symbol gives it a value or changes it,
    whichever account it is in. Per open feed account, its newest set dated
    on or before today: the symbol, the quantity, the value before and after
    (null: no value) and the change."""
    if not closes:
        return []
    symbols = sorted(closes)
    newest = (
        select(
            HoldingsSnapshot.account_id,
            func.max(HoldingsSnapshot.as_of).label("as_of"),
        )
        .where(HoldingsSnapshot.source == "feed", HoldingsSnapshot.as_of <= today)
        .group_by(HoldingsSnapshot.account_id)
        .subquery()
    )
    rows = session.execute(
        select(HoldingsSnapshot, Account.path)
        .join(
            newest,
            (newest.c.account_id == HoldingsSnapshot.account_id)
            & (newest.c.as_of == HoldingsSnapshot.as_of),
        )
        .join(Account, Account.id == HoldingsSnapshot.account_id)
        .where(
            overlay.zero_valued_clause(),
            func.upper(func.btrim(HoldingsSnapshot.symbol)).in_(symbols),
            Account.closed_at.is_(None),
            Account.holdings_source == "feed",
        )
        .order_by(Account.path, HoldingsSnapshot.symbol)
    ).all()
    if not rows:
        return []
    stored = overlay.stored_points(session, symbols, upper=today)
    out: list[dict[str, Any]] = []
    for row, path in rows:
        ticker = overlay.normalized(row.symbol)
        if ticker is None or ticker not in closes:
            continue
        quantity = Decimal(row.quantity or 0)
        market = Decimal(row.market_value) if row.market_value is not None else None
        points = stored.get(ticker, [])
        before, _close = core.feed_value(
            quantity, market, core.PriceBook(points) if points else None, row.as_of
        )
        planned = closes[ticker]
        merged = [
            p for p in points if not (p.source == core.SOURCE_MANUAL and p.price_date in planned)
        ]
        merged += [
            core.PricePoint(day, close, core.SOURCE_MANUAL) for day, close in planned.items()
        ]
        after, _close = core.feed_value(quantity, market, core.PriceBook(merged), row.as_of)
        if before == after:
            continue
        out.append(
            {
                "account": path,
                "symbol": ticker,
                "as_of": row.as_of.isoformat(),
                "quantity": plain(quantity),
                "value_before": _money(before) if before is not None else None,
                "value_after": _money(after) if after is not None else None,
                "change": _money((after or ZERO) - (before or ZERO)),
            }
        )
    return out


def downloaded_splits(
    source: quicken.InvestmentFile, symbols: dict[str, str | None], mapped: set[str]
) -> list[dict[str, Any]]:
    """Splits Quicken downloaded with a security's quotes that fall while an
    account held the security and that the file has no split row for.
    Quicken does not apply them, so the file's share counts across such a
    date are what was typed; the person decides whether one is missing."""
    by_security: dict[str, list[quicken.DownloadedSplit]] = {}
    for split in source.downloaded_splits:
        by_security.setdefault(split.security, []).append(split)
    out: list[dict[str, Any]] = []
    for (account, security), position in sorted(source.positions.items()):
        if not position.changes or security not in by_security:
            continue
        series = position.holdings()
        for split in by_security[security]:
            before = quicken.quantity_on(series, split.on - timedelta(days=1))
            if before <= 0:
                continue
            if any(p.split is not None and abs((p.on - split.on).days) <= 7 for p in series):
                continue  # the file records it
            out.append(
                {
                    "file_account": account,
                    "security": security,
                    "symbol": symbols.get(security),
                    "on": split.on,
                    "ratio": f"{split.ratio.numerator}:{split.ratio.denominator}",
                    "shares_before": plain(before),
                    "mapped": account in mapped,
                }
            )
    return out


def _summary(source: quicken.InvestmentFile) -> dict[str, Any]:
    return {
        "model_version": source.model_version,
        "investment_accounts": len(source.accounts),
        "securities": len(source.securities),
        "investment_rows": source.stats.get("investment_rows", 0),
        "share_rows": source.stats.get("share_rows", 0),
        "split_rows": source.stats.get("split_rows", 0),
        "income_rows": source.stats.get("income_rows", 0),
        "unknown_action_rows": source.stats.get("unknown_action_rows", 0),
        "quotes": source.stats.get("quotes", 0),
        "quotes_skipped": source.stats.get("quotes_skipped", 0),
        "positions_checked": sum(1 for p in source.positions.values() if p.lots_agree() is True),
        "positions_unverified": sum(
            1 for p in source.positions.values() if p.lots_agree() is False
        ),
    }


# What the register import archives its file under; this import's dump of
# the same file is a second row of that source.
ARCHIVE_SOURCE = quicken_import.FORMAT
_WARNING_CODES = ("off_noon_dates", "wal_standalone", "wal_copied")


def file_warnings(source: quicken.InvestmentFile) -> list[dict[str, Any]]:
    """The reader's findings worth a person's attention, in the register
    import's words: ``{code, count, message}``. An import goes ahead with
    them; they say where to look."""
    out: list[dict[str, Any]] = []
    for code, message in quicken_import._WARNINGS:
        if code not in _WARNING_CODES:
            continue
        count = 1 if code in source.notes else source.stats.get(code, 0)
        if count:
            out.append({"code": code, "count": count, "message": message.format(n=count)})
    return out


def _check_price_dates(price_dates: str) -> None:
    if price_dates not in PRICE_DATES:
        raise LedgerError(f"price_dates must be one of: {', '.join(PRICE_DATES)}")


def _left_out(source: quicken.InvestmentFile, account_map: dict[str, Any]) -> tuple[str, ...]:
    """The file accounts a request leaves out: mapped to null, and the
    investment accounts it does not name."""
    out = {name for name, target in account_map.items() if target is None}
    out |= {account.name for account in source.accounts if account.name not in account_map}
    return tuple(sorted(out))


def _request_context(
    session: Session,
    source: quicken.InvestmentFile,
    account_map: dict[str, Any],
    category_overrides: Sequence[core_overrides.Override] | None,
    context: _Context | None,
) -> _Context:
    """The context of a request: the one the one-request flow built, or for
    this import alone its overrides (checked as the register import checks
    them; an ``[Account]`` target names an account of the file) and the
    accounts it leaves out."""
    matcher = qif_import._override_matcher(session, category_overrides)
    if context is not None:
        return _Context(
            matcher=matcher, sent=context.sent, register=context.register, left_out=context.left_out
        )
    if matcher is not None:
        qif_import._check_account_targets(
            matcher, set(source.cash) | {a.name for a in source.accounts}
        )
    return _Context(matcher=matcher, left_out=_left_out(source, account_map))


def preview(
    session: Session,
    source: quicken.InvestmentFile,
    *,
    account_map: dict[str, Target] | None = None,
    security_map: dict[str, str] | None = None,
    category_map: dict[str, str | None] | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
    account_options: dict[str, AccountOptions] | None = None,
    price_dates: str = "all",
    replace_closes: bool = False,
    skip_providers: Collection[str] = (),
    context: _Context | None = None,
    balance_only_categories: Collection[str] | None = None,
) -> dict[str, Any]:
    """What the file holds and what a commit of this request would record.
    Writes nothing. A ``category_map`` target the commit refuses is named in
    ``category_errors`` (#984); ``balance_only_categories`` sends cash rows
    to the balance-adjustments category, as the register half does (#983).
    A manual close already stored is kept unless ``replace_closes`` (#926);
    ``skip_providers`` marks symbols priced by hand (#1017)."""
    _check_price_dates(price_dates)
    today = clock.ledger_today()
    names = qif_import.check_balance_only(balance_only_categories, category_map)
    mapping = _mapping(session, source, account_map or {}, account_options or {})
    symbols = _symbols(source, security_map or {})
    by_hand, _marks = _skip_providers(session, symbols, skip_providers)
    context = _request_context(session, source, account_map or {}, category_overrides, context)
    plans = _plans(
        session,
        source,
        mapping,
        symbols,
        qif_import.balance_map(category_map, names),
        today=today,
        context=context,
    )
    planned, disagreements = _planned_closes(source, plans, price_dates=price_dates, today=today)
    closes, kept = _unreplaced(session, planned, replace=replace_closes)
    return {
        "file": _summary(source),
        "warnings": file_warnings(source),
        "accounts": _file_accounts(source, plans),
        "securities": _securities(
            session, source, symbols, plans, closes, disagreements, kept, by_hand
        ),
        "categories": _categories(session, plans),
        "category_errors": sorted(
            qif_import.category_map_errors(session, category_map or {}).values()
        ),
        **_balance_only_view(plans, names),
        "category_overrides": _override_view(plans, context.matcher),
        "revalued_holdings": _revalued(session, closes, today=today),
        "downloaded_splits": downloaded_splits(
            source, symbols, {name for plan in plans for name in plan.names}
        ),
        "reconciliation": _reconciliation(
            session, source, plans, today=today, left_out=context.left_out
        ),
        "requires_admin": bool(_needs_admin(plans)),
        "not_imported": NOT_IMPORTED,
    }


def requires_admin(
    session: Session,
    source: quicken.InvestmentFile,
    *,
    account_map: dict[str, Target],
    account_options: dict[str, AccountOptions] | None = None,
) -> list[str]:
    """The accounts a commit of this request would give hand-tracked
    holdings, by path: the ones it creates (created hand-tracked) and the
    never-fed ones it switches. Choosing an account's holdings source is an
    admin's everywhere (decision 88), so the commit of such a request is."""
    mapping = _mapping(session, source, account_map, account_options or {})
    today = clock.ledger_today()
    return _needs_admin(
        [_plan_account(session, source, mapped, {}, today=today) for mapped in mapping]
    )


def _needs_admin(plans: Sequence[_AccountPlan]) -> list[str]:
    out: list[str] = []
    for plan in plans:
        create = plan.mapped.create
        if create is not None and create.path is not None:
            out.append(create.path)
        elif plan.switch_to_manual and plan.mapped.account is not None:
            out.append(plan.mapped.account.path)
    return out


def _write_cash(
    session: Session,
    plans: Sequence[_AccountPlan],
    *,
    token: ApiToken | None,
) -> dict[str, int]:
    """Book every planned cash row that is not there yet, as posted rows with
    their content hash. Returns the rows written, by kind."""
    from purser.feed.importer import _uncategorized

    actor = token.id if token is not None else None
    securities = ledger_service.securities_account(session)
    opening: Account | None = None
    categories: dict[str, Account] = {}
    written: dict[str, int] = {}
    for plan in plans:
        account = plan.mapped.account
        assert account is not None
        for entry in plan.cash.new:
            if entry.kind == TRANSFER:
                assert entry.to is not None and entry.to.account is not None
                ledger_service.create_transfer(
                    session,
                    from_account_ref=str(account.id),
                    to_account_ref=str(entry.to.account.id),
                    amount=-entry.amount,
                    date=entry.on,
                    description=entry.description,
                    requested_status=core_ledger.Status.POSTED,
                    origin=core_ledger.Origin.IMPORT,
                    token=token,
                    content_hash=entry.content_hash,
                )
            else:
                system = entry.kind in (quicken.SECURITIES, quicken.OPENING)
                if entry.kind == quicken.SECURITIES:
                    category = securities
                elif entry.kind == quicken.OPENING:
                    # Equity, as the register half books one (#900).
                    opening = opening or ledger_service.opening_balances_account(session)
                    category = opening
                elif entry.category is None:
                    category = _uncategorized(session, income=entry.amount > 0)
                else:
                    if entry.category not in categories:
                        categories[entry.category] = ledger_service.ensure_category_path(
                            session, entry.category, actor_token_id=actor
                        )
                    category = categories[entry.category]
                ledger_service.create_flat_transaction(
                    session,
                    account_ref=str(account.id),
                    category_ref=str(category.id),
                    amount=entry.amount,
                    date=entry.on,
                    payee_name=entry.payee,
                    description=entry.description,
                    requested_status=core_ledger.Status.POSTED,
                    origin=core_ledger.Origin.IMPORT,
                    token=token,
                    content_hash=entry.content_hash,
                    system_leg=system,
                )
            written[entry.kind] = written.get(entry.kind, 0) + 1
    session.flush()
    # The handover of a feed account with a balance true-up, from what file
    # imports (both halves, now and before) booked before its cutoff: the
    # rows Purser held stay as they are (#896).
    for plan in plans:
        mapped = plan.mapped
        account = mapped.account
        if account is None or mapped.cash_cutoff is None or not plan.true_up:
            continue
        hashes = _handover_hashes(account.id, mapped.cash_cutoff)
        booked = _stored_amounts(session, account.id, hashes)
        needed = -_file_rows_before(session, account.id, mapped.cash_cutoff) - sum(
            booked.values(), ZERO
        )
        free = next((h for h in hashes if h not in booked), None)
        if needed == 0 or free is None:
            continue
        ledger_service.create_flat_transaction(
            session,
            account_ref=str(account.id),
            category_ref=str(securities.id),
            amount=needed,
            date=mapped.cash_cutoff,
            description=HANDOVER_DESCRIPTION,
            requested_status=core_ledger.Status.POSTED,
            origin=core_ledger.Origin.IMPORT,
            token=token,
            content_hash=free,
            system_leg=True,
        )
        written["handover"] = written.get("handover", 0) + 1
    session.flush()
    return written


def commit(
    session: Session,
    source: quicken.InvestmentFile,
    *,
    account_map: dict[str, Target],
    security_map: dict[str, str] | None = None,
    category_map: dict[str, str | None] | None = None,
    category_overrides: Sequence[core_overrides.Override] | None = None,
    account_options: dict[str, AccountOptions] | None = None,
    price_dates: str = "all",
    replace_closes: bool = False,
    skip_providers: Collection[str] = (),
    close_closed: bool = False,
    token: ApiToken | None,
    context: _Context | None = None,
    balance_only_categories: Collection[str] | None = None,
) -> dict[str, Any]:
    """Record the mapped accounts' holdings history, closes and cash. The
    caller commits. Refused as a whole (LedgerError) for a request that
    cannot be followed: an unknown name, a held security with no symbol, a
    feed account without its cutoff, a category that yields no path. A
    position that conflicts is left out and reported."""
    _check_price_dates(price_dates)
    # Every target and name checked before any work (#984, #983).
    qif_import.check_category_map(session, category_map or {})
    names = qif_import.check_balance_only(balance_only_categories, category_map)
    today = clock.ledger_today()
    actor = token.id if token is not None else None
    mapping = _mapping(session, source, account_map, account_options or {})
    if not mapping:
        raise LedgerError("account_map maps no investment account: nothing to import")
    symbols = _symbols(source, security_map or {})
    by_hand, marks = _skip_providers(session, symbols, skip_providers)
    categories = qif_import.balance_map(category_map, names)
    context = _request_context(session, source, account_map, category_overrides, context)

    # Refuse before anything is written.
    first = _plans(session, source, mapping, symbols, categories, today=today, context=context)
    refused = [plan.refusal for plan in first if plan.refusal is not None]
    if refused:
        raise LedgerError("; ".join(refused))
    missing = sorted({name for plan in first for name in plan.needs_symbol})
    if missing:
        raise LedgerError(
            "these securities have no ticker Purser can store; give each a symbol in "
            f"security_map: {', '.join(repr(name) for name in missing)}"
        )
    _balance_only_view(first, names)  # its size refused here, not after the writes (#1006)

    # Raw first (decision 53): what the reader took from the file is archived
    # before anything is written. The same file again archives nothing.
    archived = qif_import._archive_upload(session, quicken.dump(source), source=ARCHIVE_SOURCE)

    # The symbols this writes, held from here to the commit BEFORE any
    # account (#415, decision 340): a close takes its symbol and then every
    # account holding it, a feed account too, so an import that took an
    # account first and a symbol after could deadlock with it. The closes
    # and the new positions below take them again, which never waits.
    for symbol in sorted({p.symbol for plan in first for p in plan.plans}):
        projection.lock_symbol(session, symbol)

    # Accounts: create the new ones hand-tracked, switch the never-fed ones.
    created: list[str] = []
    switched: list[str] = []
    for mapped in mapping:
        if mapped.create is not None:
            assert mapped.create.name is not None
            made = ledger_service.create_account(
                session,
                name=mapped.create.name,
                type_="brokerage",
                path=mapped.create.path,
                currency=mapped.currency,
                holdings_source="manual",
                actor_token_id=actor,
            )
            mapped.account = made
            created.append(made.path)
    for plan in first:
        if plan.switch_to_manual and plan.mapped.account is not None:
            ledger_service.update_account(
                session,
                account_id=plan.mapped.account.id,
                holdings_source="manual",
                actor_token_id=actor,
            )
            switched.append(plan.mapped.account.path)
    session.flush()

    # Every account this writes on, locked in id order, then planned again:
    # what a writer before us left is what the plan is made against.
    targets = [mapped.account for mapped in mapping if mapped.account is not None]
    projection.lock_accounts(session, [a.id for a in targets])
    for target in targets:
        session.refresh(target)
    plans = _plans(session, source, mapping, symbols, categories, today=today, context=context)
    refused = [plan.refusal for plan in plans if plan.refusal is not None]
    if refused:
        raise LedgerError("; ".join(refused))

    starts: dict[uuid.UUID, date_type] = {}
    recorded = {"quantities": 0, "splits": 0, "positions_created": 0}
    for plan in plans:
        account = plan.mapped.account
        assert account is not None
        live = [p for p in plan.plans if p.conflict is None and p.writes]
        recorded["positions_created"] += sum(1 for p in live if p.position is None)
        recorded["quantities"] += sum(
            1 for p in live for w in p.writes if w.kind == core.SET_QUANTITY and w.reverses is None
        )
        recorded["splits"] += sum(p.splits for p in live)
        start = history.apply(
            session, account, plan.plans, token=token, today=today, source_note=SOURCE_NOTE
        )
        if start is not None:
            starts[account.id] = start

    # The symbols priced by hand, before any fetch can ask a provider (#1017).
    settings = prices.symbol_settings(session)
    for symbol in marks:
        setting = settings.get(symbol)
        prices.set_symbol_settings(
            session,
            symbol=symbol,
            skip_providers=True,
            aliases=dict(setting.aliases) if setting is not None else {},
            token=token,
        )

    # The closes, then one projection per account that anything reached.
    planned, disagreements = _planned_closes(source, plans, price_dates=price_dates, today=today)
    for symbol in sorted(planned):
        # Held from the read of the stored closes to the commit (#415).
        projection.lock_symbol(session, symbol)
    closes, kept = _unreplaced(session, planned, replace=replace_closes)
    revalued = _revalued(session, closes, today=today)  # before the closes are in (#897)
    stored = prices.record_closes(
        session, closes, token=token, source_note=SOURCE_NOTE, today=today, project=False
    )
    feed_ids = {
        plan.mapped.account.id
        for plan in plans
        if plan.mapped.account is not None and plan.mapped.account.holdings_source == "feed"
    }
    manual_with_feed = {
        plan.mapped.account.id
        for plan in plans
        if plan.mapped.account is not None
        and plan.mapped.account.holdings_source == "manual"
        and plan.first_feed is not None
    }
    holders: set[uuid.UUID] = set(starts)
    for symbol in stored.earliest:
        holders.update(projection.accounts_holding(session, symbol))
    by_symbol_accounts: dict[uuid.UUID, date_type] = dict(starts)
    for plan in plans:
        account = plan.mapped.account
        assert account is not None
        dates = [stored.earliest[i.symbol] for i in plan.histories if i.symbol in stored.earliest]
        if dates:
            holders.add(account.id)
            known = by_symbol_accounts.get(account.id)
            by_symbol_accounts[account.id] = min([*dates, *([known] if known else [])])
    dirty: list[date_type] = []
    if holders:
        locked = projection.lock_accounts(session, holders)
        fallback = min(stored.earliest.values()) if stored.earliest else None
        begin = min([*by_symbol_accounts.values(), *([fallback] if fallback is not None else [])])
        books = projection.price_books(
            session,
            projection.symbols_of(session, [a.id for a in locked]),
            upper=today,
            start=begin,
        )
        for holder in locked:
            start_from = by_symbol_accounts.get(holder.id, fallback)
            projected = projection.project_account(
                session,
                holder,
                from_date=start_from,
                today=today,
                books=books,
                mark_dirty=False,
                before_feed=holder.id in feed_ids,
            )
            if projected.changed_from is not None:
                dirty.append(projected.changed_from)
            if holder.id in manual_with_feed:
                # A hand-tracked account the feed once fed: the days before
                # the feed's first snapshot are the file's too.
                earlier = projection.project_account(
                    session,
                    holder,
                    from_date=start_from,
                    today=today,
                    books=books,
                    mark_dirty=False,
                    before_feed=True,
                )
                if earlier.changed_from is not None:
                    dirty.append(earlier.changed_from)
    healed = overlay.first_revalued(session, stored.earliest)
    if healed is not None:
        dirty.append(healed)
    if dirty:
        balances.mark_dirty(session, min(dirty), networth_only=True)

    # Cash: ordinary posted rows, each marking the balances it moves.
    cash_written = _write_cash(session, plans, token=token)

    # Older cash may have landed before an account's horizon: its starting
    # balance gives way by exactly those rows, as after the register half
    # (decision 123, #888). Never raises.
    from purser import starting_balance

    reseated = starting_balance.reseat_all(session) if any(cash_written.values()) else []

    closed, left_open = (
        _close_closed(session, plans, token=token, today=today) if close_closed else ([], [])
    )
    session.flush()

    conflicts = [
        {"file_accounts": plan.names, **conflict} for plan in plans for conflict in plan.conflicts
    ]
    result: dict[str, Any] = {
        "accounts_created": created,
        "accounts_switched_to_manual": switched,
        "positions_created": recorded["positions_created"],
        "quantities_recorded": recorded["quantities"],
        "splits_recorded": recorded["splits"],
        "closes_recorded": stored.new,
        "closes_replaced": stored.changed,
        "closes_kept": sum(kept.values()),
        "closes_unchanged": stored.unchanged,
        "skip_providers_set": marks,
        "cash_rows_recorded": sum(cash_written.values()),
        "securities_days_recorded": cash_written.get(quicken.SECURITIES, 0),
        "income_rows_recorded": cash_written.get(quicken.CASH_INCOME, 0),
        "other_cash_rows_recorded": cash_written.get(quicken.CASH_ROW, 0)
        + cash_written.get(quicken.OPENING, 0)
        + cash_written.get(ONE_LEG_TRANSFER, 0),
        "transfers_recorded": cash_written.get(TRANSFER, 0),
        "handovers_recorded": cash_written.get("handover", 0),
        "conflicts": conflicts,
        "closed": closed,
        "left_open": left_open,
        "revalued_holdings": revalued,
        "category_overrides": _override_view(plans, context.matcher),
        # What the preview showed leaving spending, as written (#983).
        **_balance_only_view(plans, names),
    }
    audit.record(
        session,
        actor_token_id=actor,
        action="quicken.investments_import",
        entity_type="system",
        after={
            **result,
            "accounts": sorted(a.path for a in targets),
            "symbols": sorted({i.symbol for plan in plans for i in plan.histories}),
            "price_dates": price_dates,
            "source_note": SOURCE_NOTE,
            "raw_fetch_id": str(archived.id) if archived is not None else None,
            **({"starting_balances": reseated} if reseated else {}),
        },
    )
    # What stands now: the plans again, against what was just written.
    after = _plans(session, source, mapping, symbols, categories, today=today, context=context)
    return {
        **result,
        "file": _summary(source),
        "warnings": file_warnings(source),
        "accounts": [view for view in _file_accounts(source, after) if view["plan"] is not None],
        "securities": [
            row
            for row in _securities(
                session, source, symbols, plans, closes, disagreements, kept, by_hand
            )
            if row["mapped"]
        ],
        "categories": _categories(session, after),
        "reconciliation": _reconciliation(
            session, source, after, today=today, left_out=context.left_out
        ),
        "not_imported": NOT_IMPORTED,
    }


def _closing(
    session: Session,
    plan: _AccountPlan,
    *,
    today: date_type,
    extra: Sequence[quicken_import.PlannedRow] = (),
) -> dict[str, Any] | None:
    """What ``close_closed`` does with this account (#889): None when the
    file does not mark all its file accounts closed or Purser has closed it
    already; else ``{closes, closed_on, reason, detail, balance}``. Read from
    the ledger and ``extra``, the rows a commit would still add (a preview's
    plan of both halves; nothing in the commit, which decides after both
    halves have written), so the preview says what the commit does.

    It closes on the file's date, never before the account's last row or
    the file's last day and never after today, when the account has no
    cutoff (``cutoff``: it continues in Purser), no active schedule and no
    pending row (``refused``), its cash is zero (``balance``) and no row is
    still expected (``uncleared_rows``: closing would void them, the
    register's side of a transfer with them). Nothing is posted to force it
    shut."""
    mapped = plan.mapped
    account = mapped.account
    if not mapped.closed or (account is not None and account.closed_at is not None):
        return None

    def left(reason: str, detail: str, balance: Decimal | None = None) -> dict[str, Any]:
        return {
            "closes": False,
            "closed_on": None,
            "reason": reason,
            "detail": detail,
            "balance": _money(balance) if balance is not None else None,
        }

    if mapped.cutoff is not None or mapped.cash_cutoff is not None:
        return left("cutoff", "the account continues past its cutoff in Purser")
    balance = ZERO
    last: date_type | None = None
    expected = schedules = pending = 0
    if account is not None:
        live, _expected_days = quicken_import._ledger_by_day(session, account.id)
        balance = sum((amount for _d, amount in live), ZERO)
        last = max((day for day, _a in live), default=None)
        counts = dict(
            session.execute(
                select(Transaction.status, func.count(func.distinct(Transaction.id)))
                .join(Posting, Posting.transaction_id == Transaction.id)
                .where(
                    Posting.account_id == account.id,
                    Transaction.status.in_(["expected", "pending"]),
                    Transaction.superseded_by.is_(None),
                )
                .group_by(Transaction.status)
            ).all()
        )
        expected, pending = counts.get("expected", 0), counts.get("pending", 0)
        schedules = session.execute(
            select(func.count())
            .select_from(Schedule)
            .where(Schedule.account_id == account.id, Schedule.status == "active")
        ).scalar_one()
    for row in extra:
        if row.status == "expected":
            expected += 1
            continue
        balance += row.amount
        if row.promoted:
            expected -= 1
        if not row.absorbed:
            last = max(last, row.on) if last is not None else row.on
    days = [step.on for item in plan.histories for step in item.steps]
    days += [entry.on for entry in plan.cash.entries]
    days += [d for d in (mapped.closed_on, last) if d is not None]
    closed_on = min(max(days, default=today), today)
    if schedules:
        return left("refused", f"{schedules} active schedule(s) target the account")
    if pending:
        return left("refused", f"{pending} pending row(s) touch the account")
    if balance != 0:
        return left("balance", f"its cash would be {_money(balance)}: it closes at zero", balance)
    if expected > 0:
        return left(
            "uncleared_rows",
            f"{expected} row(s) would still be expected; post or void them, then close the account",
            balance,
        )
    return {
        "closes": True,
        "closed_on": closed_on,
        "reason": None,
        "detail": None,
        "balance": _money(balance),
    }


def _close_closed(
    session: Session,
    plans: Sequence[_AccountPlan],
    *,
    token: ApiToken | None,
    today: date_type,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Close each mapped Purser account whose file accounts are all closed,
    on the file's closing date, as ``_closing`` decides on the ledger the
    commit has written: its holdings stop counting from that day and its
    history before stays. An account left open is reported with the reason;
    nothing is posted to force it shut. In a one-request import this runs
    after both halves (#889): the register half leaves these accounts to it."""
    closed: list[dict[str, Any]] = []
    left_open: list[dict[str, Any]] = []
    for plan in plans:
        account = plan.mapped.account
        decision = _closing(session, plan, today=today)
        if account is None or decision is None:
            continue
        where = {"file_accounts": plan.names, "account": account.path}
        if not decision["closes"]:
            left_open.append(
                {
                    **where,
                    "reason": decision["reason"],
                    "detail": decision["detail"],
                    "balance": decision["balance"],
                }
            )
            continue
        closed_on = decision["closed_on"]
        try:
            # A savepoint: a close that is refused leaves nothing behind.
            with session.begin_nested():
                ledger_service.close_account(
                    session,
                    account_id=account.id,
                    adjustment_category=None,
                    token=token,
                    closed_on=closed_on,
                )
        except LedgerError as exc:
            left_open.append({**where, "reason": "refused", "detail": str(exc), "balance": None})
            continue
        # Rows a projection wrote past the close date go with it.
        projection.project_account(session, account, from_date=closed_on, today=today)
        closed.append({**where, "closed_on": closed_on.isoformat()})
    return closed, left_open


# ---------------------------------------------------------------------------
# One request for the whole file
#
# The register import (``purser.quicken_import``) takes the investment half
# in its own request: the same ``account_map`` names the investment accounts,
# its half writes both legs of every transfer between a register and an
# investment account, and this half then writes everything else of those
# accounts, in the same transaction. Nothing waits for a later run.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WholeFileOptions:
    """The investment half's own options inside the register request.
    ``account_options`` gives an investment account its holdings ``cutoff``
    (and a ``cash_cutoff`` other than the register request's cutoff)."""

    security_map: dict[str, str] = field(default_factory=dict)
    account_options: dict[str, AccountOptions] = field(default_factory=dict)
    price_dates: str = "all"
    replace_closes: bool = False
    skip_providers: list[str] = field(default_factory=list)


def _whole_file_request(
    session: Session,
    source: quicken.InvestmentFile,
    account_map: dict[str, Any],
    cutoffs: dict[str, date_type | None],
    options: WholeFileOptions,
    *,
    created: bool,
) -> tuple[dict[str, Target], dict[str, AccountOptions]]:
    """This import's mapping and options from the register request's. An
    investment account the register request creates is created by the
    register half: before that (``created`` false, a preview) it is one this
    half would create; after it, the account at that path. Its cash stops at
    the register request's cutoff unless ``options`` says otherwise.

    A preview resolves the ``create`` entries by the register half's own rule
    (#859, #945): an entry whose account an earlier run of this import created
    for the same file account, as a brokerage account, finds it and is mapped
    to it, as the register half maps it; an account at the path that this
    import did not create for it is refused, in the register half's words.
    The commit needs no check of its own: the register half has already
    created or found every one of these accounts by that rule, in the same
    transaction, before this half runs."""
    # Before the per-account lookups below (#975).
    qif_import.check_request_accounts(account_map, options.account_options)
    qif_import.check_file_accounts(len(source.accounts))
    targets: dict[str, Target] = {}
    own: dict[str, AccountOptions] = {}
    to_create: dict[str, qif_import.NewAccount] = {}
    for name in options.account_options:
        if source.account(name) is None:
            raise LedgerError(f"the file has no investment account named {name!r}")
    for name, target in account_map.items():
        source_account = source.account(name)
        if source_account is None or target is None:
            continue
        if isinstance(target, str):
            targets[name] = target
        else:  # the register import's CreateAccount
            kind = getattr(target, "type", None) or "brokerage"
            if kind != "brokerage":
                raise LedgerError(
                    f"{name!r} is an investment account: create it as a brokerage account, "
                    f"not {kind!r}, for its holdings to be recorded"
                )
            label = getattr(target, "name", None) or name
            path = getattr(target, "path", None) or import_mapping.suggested_path(label, kind)
            if path is None:
                raise LedgerError(
                    f"no account path can be made from the name {label!r}; "
                    "give the account to create a path"
                )
            if created:
                targets[name] = path
            else:
                targets[name] = CreateAccount(name=label, path=path)
                to_create[name] = qif_import.NewAccount(
                    name=label, type=kind, path=path, currency=source_account.currency
                )
        given = options.account_options.get(name, AccountOptions())
        own[name] = AccountOptions(
            cutoff=given.cutoff,
            cash_cutoff=given.cash_cutoff if given.cash_cutoff is not None else cutoffs.get(name),
        )
    if to_create:
        found = import_mapping.check_new_paths(session, to_create, quicken_import.FORMAT)
        for name, account in found.items():
            targets[name] = account.path
    return targets, own


def _whole_file_context(
    session: Session,
    source: quicken.InvestmentFile,
    account_map: dict[str, Any],
    register_source: Any,
    register_request: dict[str, Any] | None,
    *,
    before_register: bool,
) -> _Context:
    """What the register half of the same request tells this one: the legs
    it books on the investment accounts from lines an override sends there
    (#894), and, before it has written (``before_register``: a preview),
    every posting it adds on them (#889, #901). The accounts the request
    leaves out are the ones mapped to null and the investment accounts it
    does not name (#899)."""
    left_out = _left_out(source, account_map)
    if register_source is None or register_request is None:
        return _Context(left_out=left_out)
    names = [
        name
        for name, target in account_map.items()
        if target is not None and source.account(name) is not None
    ]
    request = {**register_request, "account_map": account_map}
    return _Context(
        sent=quicken_import.override_legs(session, register_source, names=names, **request),
        register=(
            quicken_import.planned_rows(session, register_source, names=names, **request)
            if before_register
            else None
        ),
        left_out=left_out,
    )


def investment_accounts(source: Any, account_map: dict[str, Any]) -> frozenset[str]:
    """The file accounts of a register request (``source`` is the register
    reader's file) that the investment half takes: investment accounts
    mapped to an account. ``close_closed`` leaves them to that half (#889)."""
    return frozenset(
        account.name
        for account in source.accounts
        if account.investment and account_map.get(account.name) is not None
    )


def preview_whole_file(
    session: Session,
    source: quicken.InvestmentFile,
    *,
    account_map: dict[str, Any],
    cutoffs: dict[str, date_type | None],
    category_map: dict[str, str | None],
    options: WholeFileOptions,
    register_source: Any = None,
    register_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The investment half of a register preview: what the same request
    would record for the investment accounts it names. Writes nothing. With
    the register half's file and request (``register_source``,
    ``register_request``: the register service's keyword arguments) its
    figures count what the register half adds in the same commit, so the
    handover and the closing it shows are the commit's (#889, #901), and
    the request's ``category_overrides`` decide this half's rows too (#894).
    Without them, its cash figures are this half's rows only."""
    targets, own = _whole_file_request(
        session, source, account_map, cutoffs, options, created=False
    )
    return preview(
        session,
        source,
        account_map=targets,
        security_map=options.security_map,
        category_map=category_map,
        category_overrides=(register_request or {}).get("category_overrides"),
        account_options=own,
        price_dates=options.price_dates,
        replace_closes=options.replace_closes,
        skip_providers=options.skip_providers,
        context=_whole_file_context(
            session, source, account_map, register_source, register_request, before_register=True
        ),
        balance_only_categories=(register_request or {}).get("balance_only_categories"),
    )


def commit_whole_file(
    session: Session,
    source: quicken.InvestmentFile,
    *,
    account_map: dict[str, Any],
    cutoffs: dict[str, date_type | None],
    category_map: dict[str, str | None],
    options: WholeFileOptions,
    close_closed: bool,
    token: ApiToken | None,
    admin: bool,
    register_source: Any = None,
    register_request: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The investment half of a register commit, called after the register
    half wrote, in the same transaction. None when the request maps no
    investment account. ``admin`` says whether the caller may choose an
    account's holdings source: without it, a request that would switch an
    account to hand-tracked holdings is refused (``NeedsAdmin``) and the
    caller writes nothing of either half. ``close_closed`` closes the
    investment accounts here, after both halves have written: the register
    half leaves them alone (``investment_accounts``, #889)."""
    targets, own = _whole_file_request(session, source, account_map, cutoffs, options, created=True)
    if not targets:
        return None
    if not admin:
        switching = requires_admin(session, source, account_map=targets, account_options=own)
        if switching:
            raise NeedsAdmin(switching)
    return commit(
        session,
        source,
        account_map=targets,
        security_map=options.security_map,
        category_map=category_map,
        category_overrides=(register_request or {}).get("category_overrides"),
        account_options=own,
        price_dates=options.price_dates,
        replace_closes=options.replace_closes,
        skip_providers=options.skip_providers,
        close_closed=close_closed,
        token=token,
        context=_whole_file_context(
            session, source, account_map, register_source, register_request, before_register=False
        ),
        balance_only_categories=(register_request or {}).get("balance_only_categories"),
    )


def merge_new_transactions(result: dict[str, Any], half: dict[str, Any] | None) -> None:
    """``new_transactions`` of a one-request answer counts the investment
    half's cash rows too (#1127 review): every transaction the request adds,
    whichever half writes it. A preview counts each plan's ``rows_to_record``,
    a commit what it recorded."""
    if half is None:
        return
    if "cash_rows_recorded" in half:
        added = int(half["cash_rows_recorded"])
    else:
        added = sum(
            account["plan"]["cash"]["rows_to_record"]
            for account in half.get("accounts", [])
            if account.get("plan")
        )
    result["new_transactions"] = result.get("new_transactions", 0) + added


def merge_warnings(result: dict[str, Any], half: dict[str, Any] | None) -> None:
    """In a one-request answer, a ``category_map`` name no register row has can
    be one of the investment cash rows': the register half's
    ``category_map_unmatched`` says nothing then."""
    if half is not None:
        result["warnings"] = [
            warning for warning in result["warnings"] if warning["code"] != "category_map_unmatched"
        ]


def merge_override_report(result: dict[str, Any], half: dict[str, Any] | None) -> None:
    """In a one-request answer, an override that decided an investment cash
    row is not one that matched nothing (#894): take it off the register
    half's ``category_overrides_unmatched`` and its detail. One that still
    matched nothing has the investment rows its amount or dates left out
    added to its detail (#892), and its hint says so."""
    if half is None or not half.get("category_overrides"):
        return
    decided = {
        entry["index"]
        for entry in half["category_overrides"]
        if entry["rows"] or entry["already_imported"] or entry["paired"] or entry["unpaired"]
    }
    missed = {
        entry["index"]: entry
        for entry in half["category_overrides"]
        if entry["index"] not in decided
    }
    for entry in result.get("category_overrides_unmatched_detail") or []:
        found = missed.get(entry["index"])
        if found is None:
            continue
        entry["left_out_by_amount"] = (
            entry.get("left_out_by_amount", 0) + found["left_out_by_amount"]
        )
        entry["left_out_by_dates"] = entry.get("left_out_by_dates", 0) + found["left_out_by_dates"]
        parts = [
            f"its {what} leave{'s' if what == 'amount' else ''} out {found[key]}"
            for what, key in (("amount", "left_out_by_amount"), ("dates", "left_out_by_dates"))
            if found[key]
        ]
        if parts:
            entry["hint"] += f"; among investment cash rows, {' and '.join(parts)}"
    if "category_overrides_unmatched" in result:
        result["category_overrides_unmatched"] = [
            index for index in result["category_overrides_unmatched"] if index not in decided
        ]
    if "category_overrides_unmatched_detail" in result:
        result["category_overrides_unmatched_detail"] = [
            entry
            for entry in result["category_overrides_unmatched_detail"]
            if entry["index"] not in decided
        ]


class NeedsAdmin(Exception):
    """The commit would give these accounts hand-tracked holdings, which is
    an admin's choice (decision 88)."""

    def __init__(self, accounts: list[str]) -> None:
        super().__init__(", ".join(accounts))
        self.accounts = accounts
