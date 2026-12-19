"""Quicken for Mac data-file reader: the investment tables (issue #811).

Quicken for Mac keeps a whole file in one SQLite database, the file named
``data`` inside its ``.quicken`` bundle: a Core Data store. This module reads
what that store knows about investments, read-only: which accounts hold
securities, how many shares of each security an account held on every day the
count changed, the price history of each security, and each account's cash by
day. It reads no trade as a trade: Purser tracks holdings, not trades.

How the store holds it (table and column names are Core Data's: ``Z`` + the
attribute name, ``Z_ENT`` the row's entity):

* **Entities are resolved by name**, never by number: ``Z_PRIMARYKEY`` maps
  each entity name to its id and its parent, and the ids differ between
  Quicken versions. ``ZTRANSACTION`` holds ``CashFlowTransaction`` (register
  rows), ``SmartCashFlowTransaction`` (reminders) and
  ``InvestmentTransaction`` (buys, sells, share adds and removes, income).
* **Dates** are Core Data timestamps: seconds since 2001-01-01 UTC, stored at
  12:00 UTC of the calendar day (``ZENTEREDDATE``, ``ZQUOTEDATE``).
* **Numbers** are ``DECIMAL`` columns that SQLite hands back as floats (or an
  integer for a whole number). They are converted through their shortest
  decimal text and never used as floats.
* **A position** (``ZPOSITION``) is one security in one account; an investment
  row names its position (``ZPOSITION``), and the position its account and
  its security (``ZSECURITY``: ``ZNAME``, ``ZTICKER``).
* **Shares.** ``ZTRANSACTION.ZUNITS`` is the row's signed share change: above
  zero for a buy, a reinvestment and shares added, below zero for a sell and
  shares removed. Only the share-moving actions count (``ZTYPE``, below): an
  income row can carry a share count that is information, not a change. A
  placeholder row (``ZDATASOURCE`` ``PLACEHOLDER``) is an ordinary add or
  remove whose ``ZUNITS`` is already the adjustment. Within a day rows apply
  in ``ZORDERID`` order.
* **Splits.** Every investment row carries ``ZNUMERATOR`` and
  ``ZDENOMINATOR``, equal on every row that is not a split. A row whose two
  differ multiplies the position's shares by numerator/denominator (new
  shares per old share, either one possibly a decimal: 1 and 0.5 is 2 for 1).
  ``ZSECURITYSPLIT`` is the split history downloaded with the quotes; Quicken
  does not apply it to a position's shares, and neither does this reader.
* **The file's own share accounting** is its lot tables: ``ZLOT`` holds each
  lot's remaining shares (``ZLATESTUNITS``) and ``ZLOTMOD`` one row per lot a
  share-moving row changed. The reader does not import lots; it uses them as
  a check (a position's derived share count must equal the sum of its lots)
  and, for an action code it does not know, as the witness that the row
  moved shares.
* **Prices.** ``ZSECURITYQUOTE`` holds one close per security and day
  (``ZCLOSINGPRICE``), as traded: a close dated before a split is in
  pre-split shares.
* **Cash.** Every row has one or more lines (``ZCASHFLOWTRANSACTIONENTRY``,
  ``ZPARENT``), each with a signed amount: its effect on the row's account.
  A line is a transfer when its ``ZTRANSFER`` holds the ``ZQUICKENID`` of
  another account's line and that line holds this one's; otherwise it carries
  a category (``ZCATEGORYTAG``, a ``ZTAG`` row whose ``ZPARENTCATEGORY`` chain
  gives ``Parent:Child``). On an investment row the line of a buy is below
  zero, of a sell and a cash dividend above; a reinvestment's line is zero
  and the amount reinvested is the row's ``ZCOSTBASIS`` (the cost of the
  shares it bought), so it reads as income of that amount and securities
  cash of its opposite. An opening balance is a row whose payee has the
  internal name ``Opening Balance``. A register account's cash is the sum of
  its rows' ``ZAMOUNT``, which equals the sum of their lines.
* **Closed accounts** have ``ZCLOSED`` 1 and ``ZCLOSEDDATE``; **deleted
  rows** stay as tombstones with ``ZDELETIONCOUNT`` above 0.

Deliberately not strict about the schema version: the reader checks that the
tables and columns it uses exist and says which one is missing otherwise.

The file is opened read-only and never written, through the register
reader's hardened ``_open``: nothing the file carries runs, and only the
tables and columns in ``_READS`` can be read. mypy-strict (``purser.core``).
"""

import json
import math
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date as date_type
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any

from purser.core.quicken_mac import (
    _BUNDLE_HINT,
    QuickenFileError,
    _model_version,
    _open,
    _shown,
    _text,
    _views,
    _wrong_kind,
    at_noon_utc,
    bounded_decimal,
    category_paths,
    resolve_path,
    shared_name,
    table_columns,
    to_date,
    too_many_categories,
)

__all__ = ["QuickenFileError", "read", "resolve_path", "to_date"]

CENT = Decimal("0.01")
SHARES = Decimal("0.0000000001")  # a share count, as Purser stores one
PRICE = Decimal("0.0000000001")  # a close, as Purser stores one
ZERO = Decimal(0)

# ``ZTRANSACTION.ZTYPE`` of an investment row -> what it is. The share-moving
# ones change the position by ``ZUNITS``; the others move cash only, whatever
# ``ZUNITS`` holds. A code missing here is judged by the file's lot table.
BUY = "buy"
SELL = "sell"
ADD_SHARES = "add_shares"
REMOVE_SHARES = "remove_shares"
REINVEST = "reinvest"
SPLIT = "split"
INCOME = "income"
CASH = "cash"
OTHER = "other"
_ACTIONS: dict[int, str] = {
    2: ADD_SHARES,
    3: BUY,
    7: CASH,
    10: INCOME,
    11: INCOME,
    13: REINVEST,
    15: REINVEST,
    17: REMOVE_SHARES,
    19: SELL,
}
SHARE_ACTIONS = frozenset({BUY, SELL, ADD_SHARES, REMOVE_SHARES, REINVEST})

# Investment account types (``ZACCOUNT.ZTYPENAME``), matched by prefix
# (BROKERAGENORMAL, RETIREMENTIRA, DEFERREDCOMPRETIREMENT401K, ...). An
# account of another type that holds a position is one too.
_INVESTMENT_PREFIXES = ("BROKERAGE", "RETIREMENT", "DEFERREDCOMP")

# Tables and columns the reader cannot work without.
_REQUIRED: dict[str, tuple[str, ...]] = {
    "Z_PRIMARYKEY": ("Z_ENT", "Z_NAME", "Z_SUPER"),
    "ZACCOUNT": ("Z_PK", "ZNAME", "ZTYPENAME", "ZCLOSED", "ZCLOSEDDATE"),
    "ZTRANSACTION": (
        "Z_PK",
        "Z_ENT",
        "ZACCOUNT",
        "ZENTEREDDATE",
        "ZAMOUNT",
        "ZTYPE",
        "ZUNITS",
        "ZPOSITION",
        "ZNUMERATOR",
        "ZDENOMINATOR",
    ),
    "ZPOSITION": ("Z_PK", "ZACCOUNT", "ZSECURITY"),
    "ZSECURITY": ("Z_PK", "ZNAME", "ZTICKER"),
    "ZSECURITYQUOTE": ("ZSECURITY", "ZQUOTEDATE", "ZCLOSINGPRICE"),
    "ZCASHFLOWTRANSACTIONENTRY": (
        "Z_PK",
        "ZPARENT",
        "ZQUICKENID",
        "ZAMOUNT",
        "ZCATEGORYTAG",
        "ZTRANSFER",
    ),
    "ZTAG": ("Z_PK", "ZNAME", "ZPARENTCATEGORY"),
}
# Read when present; a store without one reads as if every row held NULL.
_OPTIONAL: dict[str, tuple[str, ...]] = {
    "ZACCOUNT": ("ZCURRENCY", "ZDELETIONCOUNT"),
    "ZTRANSACTION": ("ZPOSTEDDATE", "ZORDERID", "ZDELETIONCOUNT", "ZUSERPAYEE", "ZCOSTBASIS"),
    "ZPOSITION": ("ZDELETIONCOUNT",),
    "ZSECURITY": ("ZDELETIONCOUNT",),
    "ZSECURITYQUOTE": ("ZDELETIONCOUNT",),
    "ZCASHFLOWTRANSACTIONENTRY": ("ZSEQUENCENUMBER", "ZDELETIONCOUNT"),
    "ZTAG": ("ZINTERNALNAME", "ZTYPE"),
}
# Read when the tables exist: the file's own share accounting (the lot
# tables), the payees (an opening balance is known by its payee) and the
# splits downloaded with the quotes.
_LOT_TABLES: dict[str, tuple[str, ...]] = {
    "ZLOT": ("ZPOSITION", "ZLATESTUNITS"),
    "ZLOTMOD": ("ZTRANSACTION",),
    "ZUSERPAYEE": ("Z_PK", "ZNAME"),
    "ZSECURITYSPLIT": ("ZSECURITY", "ZSPLITDATE", "ZNUMERATOR", "ZDENOMINATOR"),
}
_LOT_OPTIONAL: dict[str, tuple[str, ...]] = {
    "ZLOT": ("ZDELETIONCOUNT",),
    "ZUSERPAYEE": ("ZINTERNALNAME",),
    "ZSECURITYSPLIT": ("ZDELETIONCOUNT",),
}
# Everything this reader's statements read, table -> columns: ``_open``
# refuses the file when one of these tables is not a plain table, and its
# authorizer refuses any other read (#878).
_READS: dict[str, tuple[str, ...]] = {
    table: tuple(
        dict.fromkeys(
            _REQUIRED.get(table, ())
            + _OPTIONAL.get(table, ())
            + _LOT_TABLES.get(table, ())
            + _LOT_OPTIONAL.get(table, ())
        )
    )
    for table in {**_REQUIRED, **_OPTIONAL, **_LOT_TABLES}
} | {"Z_METADATA": ("Z_PLIST",)}

# Internal names Quicken gives its own payees and categories.
_OPENING_PAYEES = frozenset({"Opening Balance", "Live Opening Balance"})
_UNCATEGORIZED = "Uncategorized"

# What a cash line of an investment account is (``CashLine.kind``).
SECURITIES = "securities"  # the cash side of a share-moving row
CASH_INCOME = "income"  # a dividend, interest: paid in cash or reinvested
CASH_ROW = "cash"  # any other cash row, with the file's category
OPENING = "opening"  # the account's opening balance
REGISTER_TRANSFER = "register_transfer"  # the other side is a register account
INVESTMENT_TRANSFER = "investment_transfer"  # the other side is an investment account


@dataclass(frozen=True)
class InvestmentAccount:
    name: str  # unique in the file
    quicken_type: str  # ZTYPENAME, verbatim
    closed: bool
    closed_on: date_type | None
    currency: str


@dataclass(frozen=True)
class Security:
    name: str  # unique in the file
    ticker: str | None  # as typed in Quicken, stripped


@dataclass(frozen=True)
class ShareChange:
    """One share-moving row of a position. ``units`` is the signed change;
    a split carries ``ratio`` (new shares per old share) and no units."""

    on: date_type
    action: str
    units: Decimal
    ratio: Fraction | None = None


@dataclass(frozen=True)
class Holding:
    """What a position held at the end of ``on``, a day its count changed.
    ``split`` is the ratio of a split that took effect that day (the product,
    for more than one)."""

    on: date_type
    quantity: Decimal
    split: Fraction | None = None


@dataclass
class FilePosition:
    """One security in one account: its share-moving rows in file order, and
    the shares the file's own lots say it holds now (None when the file has
    no lot table)."""

    account: str
    security: str
    changes: list[ShareChange] = field(default_factory=list)
    lot_units: Decimal | None = None

    def holdings(self) -> list[Holding]:
        return holdings_over_time(self.changes)

    def in_kind(self) -> dict[date_type, Decimal]:
        return in_kind_by_day(self.changes)

    def lots_agree(self) -> bool | None:
        """Whether the derived share count equals the file's own lots: the
        reader's check on itself. None when the file has no lot table."""
        if self.lot_units is None:
            return None
        series = self.holdings()
        derived = series[-1].quantity if series else ZERO
        return abs(derived - self.lot_units) <= SHARES


@dataclass(frozen=True)
class CashLine:
    """One line of a row of an investment account, as cash: ``amount`` is its
    signed effect on the account's cash. ``category`` is the file's category
    path (``Parent:Child``) for income and other cash rows, None for
    Quicken's own Uncategorized. A transfer names the other account
    (``peer``) and the date its row carries there (``peer_on``).
    ``reinvested`` marks income that bought shares the same day: its
    ``securities`` line of the opposite amount follows it."""

    on: date_type
    amount: Decimal
    kind: str
    category: str | None = None
    security: str | None = None
    payee: str | None = None
    peer: str | None = None
    peer_on: date_type | None = None
    reinvested: bool = False


@dataclass(frozen=True)
class DownloadedSplit:
    """A split Quicken downloaded with a security's quotes (new shares per
    old share). Quicken does not apply it to anyone's shares."""

    security: str
    on: date_type
    ratio: Fraction


@dataclass
class InvestmentFile:
    """The investment side of a Quicken for Mac file.

    ``positions`` is keyed by (account name, security name). ``quotes`` gives
    each security's closes in date order. ``cash`` gives, for EVERY account of
    the file (the register accounts too), its net cash movement per day in
    date order: a running sum is the account's cash balance. ``cash_lines``
    gives each investment account's cash line by line, in file order: their
    sum per day is that account's ``cash``. ``stats`` counts what the reader
    met, including what it left out.
    """

    accounts: list[InvestmentAccount] = field(default_factory=list)
    securities: dict[str, Security] = field(default_factory=dict)
    positions: dict[tuple[str, str], FilePosition] = field(default_factory=dict)
    quotes: dict[str, list[tuple[date_type, Decimal]]] = field(default_factory=dict)
    cash: dict[str, list[tuple[date_type, Decimal]]] = field(default_factory=dict)
    cash_lines: dict[str, list[CashLine]] = field(default_factory=dict)
    # Each category path's Quicken type, ``income`` or ``expense`` (#821).
    category_kinds: dict[str, str] = field(default_factory=dict)
    downloaded_splits: list[DownloadedSplit] = field(default_factory=list)
    notes: set[str] = field(default_factory=set)
    model_version: str | None = None
    stats: dict[str, int] = field(default_factory=dict)

    def account(self, name: str) -> InvestmentAccount | None:
        for account in self.accounts:
            if account.name == name:
                return account
        return None

    def positions_of(self, account: str) -> list[FilePosition]:
        return [p for (owner, _), p in sorted(self.positions.items()) if owner == account]


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------


def to_decimal(value: Any) -> Decimal | None:
    """A stored number as an exact ``Decimal``, or None when it is not a
    finite number.

    SQLite returns a ``DECIMAL`` column as a float (or an int for a whole
    number). The float is never used in arithmetic: it goes through ``repr``,
    the shortest text that round-trips, so a stored 12.345 reads ``12.345``.
    The caller rounds to the scale it stores (``to_shares``, ``to_price``,
    ``to_cents``), which also drops the noise a float sum left behind.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return bounded_decimal(str(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        text = repr(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    # Bounded in size and magnitude (``quicken_mac.bounded_decimal``): a
    # split's fraction of an unbounded power of ten would never finish.
    return bounded_decimal(text)


def _rounded(value: Any, quant: Decimal) -> Decimal | None:
    number = to_decimal(value)
    if number is None:
        return None
    try:
        return number.quantize(quant, rounding=ROUND_HALF_EVEN)
    except InvalidOperation:  # more digits than the context holds
        return None


def to_shares(value: Any) -> Decimal | None:
    """A share count to ten places, half to even; None for no number."""
    return _rounded(value, SHARES)


def to_price(value: Any) -> Decimal | None:
    """A close to ten places, half to even; None for no number."""
    return _rounded(value, PRICE)


def to_cents(value: Any) -> Decimal | None:
    """A cash amount in cents; NULL reads as zero (a row with no amount
    moves no money), anything that is not a finite number as None."""
    if value is None:
        return Decimal("0.00")
    return _rounded(value, CENT)


def is_investment_type(quicken_type: str) -> bool:
    return quicken_type.strip().upper().startswith(_INVESTMENT_PREFIXES)


def split_ratio(numerator: Any, denominator: Any) -> Fraction | None:
    """The ratio of a split row (new shares per old share), or None for a row
    that is not a split: no ratio, equal terms, or terms that are not
    positive numbers."""
    top = to_decimal(numerator)
    bottom = to_decimal(denominator)
    if top is None or bottom is None or top <= 0 or bottom <= 0 or top == bottom:
        return None
    return Fraction(top) / Fraction(bottom)


def holdings_over_time(changes: Sequence[ShareChange]) -> list[Holding]:
    """The shares a position held at the end of every day its count changed,
    oldest first: the running sum of its rows in file order, a split
    multiplying what the position held when it applied. Counts are kept to
    ten places, a split's result to six (half to even). A day whose rows cancel out is not a change
    and is left out; the first day always counts, so a history starts where
    the file's does. A count may be below zero where the file's is (shares
    removed before the row that added them): the caller decides."""
    out: list[Holding] = []
    quantity = ZERO
    previous = ZERO
    index = 0
    ordered = list(changes)
    while index < len(ordered):
        day = ordered[index].on
        split: Fraction | None = None
        while index < len(ordered) and ordered[index].on == day:
            change = ordered[index]
            if change.ratio is not None:
                exact = Fraction(quantity) * change.ratio
                # A split rounds to six places, as Purser's own split
                # events do (core.holdings.SPLIT_QUANT, decision 239).
                places = 10**6
                quantity = Decimal(round(exact * places)).scaleb(-6).quantize(SHARES)
                split = change.ratio if split is None else split * change.ratio
            else:
                quantity = (quantity + change.units).quantize(SHARES, rounding=ROUND_HALF_EVEN)
            index += 1
        if quantity != previous or split is not None or not out:
            out.append(Holding(day, quantity, split))
        previous = quantity
    return out


def in_kind_by_day(changes: Sequence[ShareChange]) -> dict[date_type, Decimal]:
    """Each day's net change in shares that came or went with no cash
    (Shares Added, Shares Removed: ``ADD_SHARES``, ``REMOVE_SHARES``), to ten
    places; a day whose such rows cancel out is left out (#1344). The rest of
    a day's change (buys, sells, reinvestments) moved cash."""
    out: dict[date_type, Decimal] = {}
    for change in changes:
        if change.action in (ADD_SHARES, REMOVE_SHARES):
            out[change.on] = out.get(change.on, ZERO) + change.units
    return {
        day: units.quantize(SHARES, rounding=ROUND_HALF_EVEN)
        for day, units in sorted(out.items())
        if units.quantize(SHARES, rounding=ROUND_HALF_EVEN) != 0
    }


def quantity_on(series: Sequence[Holding], day: date_type) -> Decimal:
    """What a position held at the end of ``day``."""
    quantity = ZERO
    for point in series:
        if point.on > day:
            break
        quantity = point.quantity
    return quantity


def close_on(
    quotes: Sequence[tuple[date_type, Decimal]], day: date_type
) -> tuple[date_type, Decimal] | None:
    """The close in effect on ``day``: the newest one dated on or before it."""
    found: tuple[date_type, Decimal] | None = None
    for point in quotes:
        if point[0] > day:
            break
        found = point
    return found


# ---------------------------------------------------------------------------
# Opening the file: the register reader's (``purser.core.quicken_mac``). One
# way to open someone's Quicken file, with its refusals and its care: nothing
# created beside the file, and nothing the file carries runs (views, triggers
# and extensions off, ``_READS`` the only reads allowed, every name in it a
# plain table, values and time bounded). Tables are listed the same way.
# ---------------------------------------------------------------------------


def _columns(connection: sqlite3.Connection) -> dict[str, set[str]]:
    return table_columns(connection, set(_REQUIRED) | set(_OPTIONAL) | set(_LOT_TABLES))


def _unsupported(path: Path, version: str | None, what: str) -> QuickenFileError:
    label = f" (data model {version})" if version else ""
    return QuickenFileError(
        "unsupported_schema",
        f"{path} was written by a Quicken version{label} that stores its investments "
        f"differently: {what}. Enter the positions in Purser instead.",
    )


def _check_schema(
    path: Path, columns: dict[str, set[str]], version: str | None, views: set[str]
) -> None:
    # A view could compute anything: every name the reader uses must be a
    # table, as Quicken writes it.
    disguised = sorted(views & (set(_REQUIRED) | set(_OPTIONAL) | set(_LOT_TABLES)))
    if disguised:
        raise QuickenFileError(
            "not_quicken",
            f"{path} is not a Quicken for Mac data file: {', '.join(disguised)} "
            f"{'is a view' if len(disguised) == 1 else 'are views'} where Quicken has "
            f"tables; {_BUNDLE_HINT}",
        )
    if "Z_PRIMARYKEY" not in columns or "ZTRANSACTION" not in columns:
        raise QuickenFileError(
            "not_quicken",
            f"{path} is a SQLite database but not a Quicken for Mac data file "
            f"(it has no Z_PRIMARYKEY and ZTRANSACTION tables); {_BUNDLE_HINT}",
        )
    missing = [
        f"{table}.{column}" if table in columns else table
        for table, needed in _REQUIRED.items()
        for column in needed
        if column not in columns.get(table, set())
    ]
    if missing:
        # One entry per missing table, not one per column of it.
        names = list(dict.fromkeys(missing))
        raise _unsupported(
            path,
            version,
            f"{', '.join(names[:6])} {'is' if len(names) == 1 else 'are'} missing",
        )


def _select(table: str, columns: dict[str, set[str]]) -> str:
    """``SELECT`` of the required then the optional columns of ``table``, an
    absent optional column reading as NULL."""
    present = columns[table]
    required = _REQUIRED.get(table) or _LOT_TABLES[table]
    optional = _OPTIONAL.get(table) or _LOT_OPTIONAL.get(table, ())
    parts = [f'"{c}"' for c in required]
    parts += [f'"{c}"' if c in present else f'NULL AS "{c}"' for c in optional]
    return f'SELECT {", ".join(parts)} FROM "{table}"'


def _entity_kinds(
    path: Path, connection: sqlite3.Connection, version: str | None
) -> dict[int, str]:
    """Entity id -> the nearest ancestor name the reader knows
    (``SmartCashFlowTransaction`` before ``CashFlowTransaction``, its parent)."""
    names: dict[int, str] = {}
    parents: dict[int, int] = {}
    for ent, name, parent in connection.execute("SELECT Z_ENT, Z_NAME, Z_SUPER FROM Z_PRIMARYKEY"):
        if isinstance(ent, int):
            names[ent] = str(name)
            parents[ent] = parent if isinstance(parent, int) else 0
    known = {"SmartCashFlowTransaction", "InvestmentTransaction", "CashFlowTransaction"}
    kinds: dict[int, str] = {}
    for ent in names:
        seen: set[int] = set()
        current = ent
        while current in names and current not in seen:
            if names[current] in known:
                kinds[ent] = names[current]
                break
            seen.add(current)
            current = parents.get(current, 0)
    if "InvestmentTransaction" not in kinds.values():
        raise _unsupported(path, version, "it has no InvestmentTransaction records")
    return kinds


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read(path: Path, *, standalone: bool = False) -> InvestmentFile:
    """Read the investment side of a Quicken for Mac data file. Raises
    :class:`QuickenFileError` (never a SQLite error) for a file that cannot
    be used.

    ``standalone``: the file arrived on its own (an upload), without whatever
    sat beside it in the bundle; see ``purser.core.quicken_mac._open``."""
    path = resolve_path(path)
    with _open(path, standalone=standalone, reads=_READS) as (connection, notes):
        columns = _columns(connection)
        version = _model_version(connection)
        _check_schema(path, columns, version, _views(connection))
        kinds = _entity_kinds(path, connection, version)
        try:
            result = _read(path, connection, columns, kinds)
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise _wrong_kind(path) from exc
    result.model_version = version
    result.notes = set(notes)
    return result


def _live(deletion_count: Any) -> bool:
    return not deletion_count


def _unique_names(raw: Sequence[tuple[int, str | None]], fallback: str) -> dict[int, str]:
    """Primary key -> a name unique in the file. The first row of a name
    keeps it; a later one gets its number appended."""
    names: dict[int, str] = {}
    taken: set[str] = set()
    for pk, name in raw:
        # The key as shown: a file may store long text where Quicken keeps a
        # number, and this label is a name rows share (``_NAME_LIMIT``).
        key = _shown(str(pk), 40)
        label = name or f"{fallback} {key}"
        if label in taken:
            label = f"{label} ({key})"
        taken.add(label)
        names[pk] = label
    return names


def _lot_table(columns: dict[str, set[str]], table: str) -> bool:
    return all(column in columns.get(table, set()) for column in _LOT_TABLES[table])


def _read(
    path: Path,
    connection: sqlite3.Connection,
    columns: dict[str, set[str]],
    kinds: dict[int, str],
) -> InvestmentFile:
    stats = {
        "investment_rows": 0,
        "share_rows": 0,
        "split_rows": 0,
        "income_rows": 0,
        "unknown_action_rows": 0,
        "deleted_rows": 0,
        "unreadable_rows": 0,
        "quotes": 0,
        "quotes_skipped": 0,
        "off_noon_dates": 0,
    }

    # Accounts.
    account_rows = [
        row
        for row in connection.execute(_select("ZACCOUNT", columns) + ' ORDER BY "Z_PK"')
        if _live(row[6])
    ]
    account_names = _unique_names(
        [(row[0], shared_name(path, row[1])) for row in account_rows], "Account"
    )
    account_types = {row[0]: _text(row[2]) or "" for row in account_rows}
    account_closed = {row[0]: (bool(row[3]), to_date(row[4])) for row in account_rows}
    account_currency = {
        row[0]: (shared_name(path, row[5]) or "USD").upper() for row in account_rows
    }

    # Securities and positions.
    security_rows = [
        row
        for row in connection.execute(_select("ZSECURITY", columns) + ' ORDER BY "Z_PK"')
        if _live(row[3])
    ]
    security_names = _unique_names(
        [(row[0], shared_name(path, row[1])) for row in security_rows], "Security"
    )
    result = InvestmentFile(stats=stats)
    for row in security_rows:
        name = security_names[row[0]]
        result.securities[name] = Security(name=name, ticker=shared_name(path, row[2]))

    position_keys: dict[int, tuple[str, str]] = {}
    holders: set[int] = set()
    for pk, account, security, deleted in connection.execute(
        _select("ZPOSITION", columns) + ' ORDER BY "Z_PK"'
    ):
        if not _live(deleted) or account not in account_names or security not in security_names:
            continue
        key = (account_names[account], security_names[security])
        position_keys[pk] = key
        holders.add(account)
        result.positions.setdefault(key, FilePosition(account=key[0], security=key[1]))

    # The file's own share accounting.
    moved: set[int] | None = None
    if _lot_table(columns, "ZLOTMOD"):
        moved = {
            row[0]
            for row in connection.execute(_select("ZLOTMOD", columns))
            if isinstance(row[0], int)
        }
    if _lot_table(columns, "ZLOT"):
        lot_units: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
        for position, units, deleted in connection.execute(_select("ZLOT", columns)):
            key_of = position_keys.get(position)
            amount = to_decimal(units)
            if key_of is None or amount is None or not _live(deleted):
                continue
            lot_units[key_of] += amount
        for key, file_position in result.positions.items():
            file_position.lot_units = lot_units[key].quantize(SHARES, rounding=ROUND_HALF_EVEN)

    # Category paths, payees and the lines of every row.
    tags: dict[int, tuple[str | None, int | None, str | None, int | None]] = {}
    for pk, name, parent, internal, tag_type in connection.execute(_select("ZTAG", columns)):
        too_many_categories(path, len(tags) + 1)
        tags[pk] = (
            shared_name(path, name),
            parent if isinstance(parent, int) else None,
            shared_name(path, internal),
            tag_type if isinstance(tag_type, int) else None,
        )

    paths = category_paths(path, tags)

    def tag_path(pk: Any) -> str | None:
        """``Parent:Child`` for a category, None for none or Quicken's own
        Uncategorized placeholder."""
        if not isinstance(pk, int) or pk not in tags:
            return None
        label, parent, internal, tag_type = tags[pk]
        if parent is None and tag_type in (0, None) and _UNCATEGORIZED in (internal, label):
            return None
        return paths[pk]

    for pk, (_label, _parent, _internal, tag_type) in tags.items():
        category = tag_path(pk)
        if category is not None and tag_type in (1, 2):
            result.category_kinds[category] = "expense" if tag_type == 1 else "income"

    payees: dict[int, tuple[str | None, bool]] = {}
    if _lot_table(columns, "ZUSERPAYEE"):
        for pk, name, internal in connection.execute(_select("ZUSERPAYEE", columns)):
            payees[pk] = (shared_name(path, name), shared_name(path, internal) in _OPENING_PAYEES)

    # line pk -> (row pk, quicken id, amount, category tag, transfer text)
    lines: dict[int, tuple[int, str | None, Decimal, Any, str | None]] = {}
    by_row: dict[int, list[int]] = defaultdict(list)
    by_quicken_id: dict[str, int] = {}
    for pk, parent, quicken_id, amount_raw, tag, transfer, _sequence, deleted in connection.execute(
        _select("ZCASHFLOWTRANSACTIONENTRY", columns)
        + ' ORDER BY "ZPARENT", COALESCE("ZSEQUENCENUMBER", 0), "Z_PK"'
    ):
        if not _live(deleted) or not isinstance(parent, int):
            continue
        line_amount = to_cents(amount_raw)
        if line_amount is None:
            stats["unreadable_rows"] += 1
            continue
        identity = _text(quicken_id)
        lines[pk] = (parent, identity, line_amount, tag, _text(transfer))
        by_row[parent].append(pk)
        if identity is not None:
            by_quicken_id[identity] = pk

    # Transactions, in file order within a day.
    rows: list[tuple[Any, ...]] = []
    row_account: dict[int, tuple[int, date_type]] = {}
    for record in connection.execute(
        _select("ZTRANSACTION", columns)
        + ' ORDER BY "ZENTEREDDATE", COALESCE("ZORDERID", "Z_PK"), "Z_PK"'
    ):
        pk, ent, account, entered, _amount, _action, _units, _position = record[:8]
        posted, deleted = record[10], record[12]
        if not _live(deleted):
            stats["deleted_rows"] += 1
            continue
        entity = kinds.get(ent)
        if entity not in ("CashFlowTransaction", "InvestmentTransaction"):
            continue  # a reminder, or an entity of another kind
        when = to_date(entered) or to_date(posted)
        if when is None or account not in account_names:
            stats["unreadable_rows"] += 1
            continue
        if not at_noon_utc(entered if to_date(entered) is not None else posted):
            # Not where Quicken puts a calendar date: the UTC day is taken,
            # and can be one off the day the register shows.
            stats["off_noon_dates"] += 1
        if entity == "InvestmentTransaction":
            holders.add(account)
        rows.append((entity, when, *record))
        row_account[pk] = (account, when)
    investment = {
        pk for pk in account_names if pk in holders or is_investment_type(account_types[pk])
    }

    def peer_of(line: int) -> tuple[int, date_type] | None:
        """The (account, date) of the row on the other side of a transfer
        line: the two lines name each other's quicken id."""
        _row, identity, _amount, _tag, transfer = lines[line]
        other = by_quicken_id.get(transfer) if transfer is not None else None
        if other is None or identity is None or lines[other][4] != identity:
            return None
        return row_account.get(lines[other][0])

    cash: dict[int, dict[date_type, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    cash_lines: dict[int, list[CashLine]] = defaultdict(list)
    for (
        entity,
        when,
        pk,
        _ent,
        account,
        _entered,
        amount_raw,
        action_code,
        units_raw,
        position,
        numerator,
        denominator,
        _posted,
        _order,
        _deleted,
        payee_pk,
        cost_raw,
    ) in rows:
        is_investment_row = entity == "InvestmentTransaction"
        owner = position_keys.get(position) if is_investment_row else None
        ratio = split_ratio(numerator, denominator) if is_investment_row else None
        action = _ACTIONS.get(action_code) if isinstance(action_code, int) else None
        units = to_decimal(units_raw) if is_investment_row else None
        moves = False  # whether the row changes the position's shares
        if is_investment_row:
            stats["investment_rows"] += 1
            if ratio is not None:
                moves = True
            elif action is None:
                # An action this reader does not know: the file's lot table
                # says whether it moved shares.
                if units is not None and units != 0:
                    stats["unknown_action_rows"] += 1
                    moves = moved is not None and pk in moved
                    action = OTHER if moves else None
            else:
                moves = action in SHARE_ACTIONS
                if action == INCOME:
                    stats["income_rows"] += 1

        # Cash: the account's own lines, or the row's amount without any.
        if account not in investment:
            amount = to_cents(amount_raw)
            if amount is not None and amount != 0:
                cash[account][when] += amount
        else:
            payee, opening = payees.get(payee_pk, (None, False))
            security = owner[1] if owner is not None else None
            emitted: list[CashLine] = []
            reinvested = False
            for line in by_row.get(pk, []):
                _row, _identity, line_amount, tag, transfer = lines[line]
                peer = peer_of(line)
                if peer is not None:
                    kind = INVESTMENT_TRANSFER if peer[0] in investment else REGISTER_TRANSFER
                    if line_amount != 0:
                        emitted.append(
                            CashLine(
                                when,
                                line_amount,
                                kind,
                                payee=payee,
                                peer=account_names[peer[0]],
                                peer_on=peer[1],
                            )
                        )
                    continue
                category = tag_path(tag)
                if is_investment_row and moves:
                    if action == REINVEST and not reinvested:
                        reinvested = True
                        cost = to_cents(cost_raw)
                        if cost is not None and cost > 0:
                            emitted.append(
                                CashLine(
                                    when,
                                    cost,
                                    CASH_INCOME,
                                    category=category,
                                    security=security,
                                    reinvested=True,
                                )
                            )
                            emitted.append(CashLine(when, -cost, SECURITIES, security=security))
                    if line_amount != 0:
                        emitted.append(CashLine(when, line_amount, SECURITIES, security=security))
                elif line_amount == 0:
                    continue
                elif is_investment_row and action == INCOME:
                    emitted.append(
                        CashLine(
                            when, line_amount, CASH_INCOME, category=category, security=security
                        )
                    )
                elif opening and not is_investment_row:
                    emitted.append(CashLine(when, line_amount, OPENING))
                else:
                    emitted.append(
                        CashLine(
                            when,
                            line_amount,
                            CASH_ROW,
                            category=category,
                            security=security,
                            payee=payee,
                        )
                    )
            if pk not in by_row:
                # A row without lines: its own amount, uncategorized.
                amount = to_cents(amount_raw)
                if amount is not None and amount != 0:
                    emitted.append(
                        CashLine(when, amount, SECURITIES if moves else CASH_ROW, payee=payee)
                    )
            cash_lines[account].extend(emitted)
            for item in emitted:
                cash[account][when] += item.amount

        # Shares.
        if owner is None or not moves:
            continue
        if ratio is not None:
            stats["split_rows"] += 1
            result.positions[owner].changes.append(ShareChange(when, SPLIT, ZERO, ratio))
            continue
        if units is None:
            stats["unreadable_rows"] += 1
            continue
        if units == 0 or action is None:
            continue  # a placeholder already satisfied, a zero-share entry
        stats["share_rows"] += 1
        result.positions[owner].changes.append(ShareChange(when, action, units))

    # Accounts: the investment ones, in file order.
    for row in account_rows:
        pk = row[0]
        if pk not in investment:
            continue
        closed, closed_on = account_closed[pk]
        result.accounts.append(
            InvestmentAccount(
                name=account_names[pk],
                quicken_type=account_types[pk],
                closed=closed,
                closed_on=closed_on if closed else None,
                currency=account_currency[pk],
            )
        )
        result.cash_lines[account_names[pk]] = cash_lines.get(pk, [])
    for pk, by_day in cash.items():
        result.cash[account_names[pk]] = sorted(
            (day, amount) for day, amount in by_day.items() if amount != 0
        )

    # Splits downloaded with the quotes: information, never applied.
    if _lot_table(columns, "ZSECURITYSPLIT"):
        for security, split_on, numerator, denominator, deleted in connection.execute(
            _select("ZSECURITYSPLIT", columns) + ' ORDER BY "ZSPLITDATE", "ZSECURITY"'
        ):
            downloaded = split_ratio(numerator, denominator)
            split_day = to_date(split_on)
            if (
                security in security_names
                and _live(deleted)
                and downloaded is not None
                and split_day is not None
            ):
                result.downloaded_splits.append(
                    DownloadedSplit(security_names[security], split_day, downloaded)
                )

    # Closes: one per security and day, above zero.
    quotes: dict[str, dict[date_type, Decimal]] = defaultdict(dict)
    for security, quoted, close_raw, deleted in connection.execute(
        _select("ZSECURITYQUOTE", columns) + ' ORDER BY "ZSECURITY", "ZQUOTEDATE"'
    ):
        if security not in security_names or not _live(deleted):
            continue
        when = to_date(quoted)
        close = to_price(close_raw)
        if when is None or close is None or close <= 0:
            stats["quotes_skipped"] += 1
            continue
        quotes[security_names[security]][when] = close
        stats["quotes"] += 1
    for name, by_date in quotes.items():
        result.quotes[name] = sorted(by_date.items())
    return result


def dump(source: InvestmentFile) -> str:
    """The investment side of the file as canonical JSON: what the import
    archives before it writes anything (raw-first). It holds what the reader
    took from the data file and nothing else, so the archive never carries
    the logins, account numbers or attachments a Quicken file also contains.
    Numbers are decimal strings; the same file always dumps to the same
    text."""

    def cash_line(line: CashLine) -> dict[str, Any]:
        return {
            "date": line.on.isoformat(),
            "amount": str(line.amount),
            "kind": line.kind,
            "category": line.category,
            "security": line.security,
            "payee": line.payee,
            "peer": line.peer,
            "peer_date": line.peer_on.isoformat() if line.peer_on else None,
            "reinvested": line.reinvested,
        }

    document = {
        "format": "quicken-mac-investments",
        "version": 1,
        "model_version": source.model_version,
        "accounts": [
            {
                "name": a.name,
                "quicken_type": a.quicken_type,
                "closed": a.closed,
                "closed_on": a.closed_on.isoformat() if a.closed_on else None,
                "currency": a.currency,
                "cash": [cash_line(line) for line in source.cash_lines.get(a.name, [])],
            }
            for a in source.accounts
        ],
        "securities": [
            {
                "name": s.name,
                "ticker": s.ticker,
                "closes": [
                    [day.isoformat(), str(close)] for day, close in source.quotes.get(s.name, [])
                ],
            }
            for s in source.securities.values()
        ],
        "positions": [
            {
                "account": account,
                "security": security,
                "lot_units": str(position.lot_units) if position.lot_units is not None else None,
                "changes": [
                    {
                        "date": change.on.isoformat(),
                        "action": change.action,
                        "units": str(change.units),
                        "ratio": (
                            f"{change.ratio.numerator}/{change.ratio.denominator}"
                            if change.ratio is not None
                            else None
                        ),
                    }
                    for change in position.changes
                ],
            }
            for (account, security), position in sorted(source.positions.items())
        ],
        "downloaded_splits": [
            {
                "security": split.security,
                "date": split.on.isoformat(),
                "ratio": f"{split.ratio.numerator}/{split.ratio.denominator}",
            }
            for split in source.downloaded_splits
        ],
    }
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
