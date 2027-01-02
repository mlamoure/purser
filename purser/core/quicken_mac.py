"""Quicken for Mac data-file reader (issue #810, decision 168).

Quicken for Mac keeps a whole file in one SQLite database, the file named
``data`` inside its ``.quicken`` bundle: a Core Data store. This module reads
it, read-only, and emits the very same ``core.qif`` dataclasses the QIF and
CSV parsers do, so the import planner in ``purser.qif_import`` is shared
unchanged — the data file is a third way to produce the parsed file.

What the store holds, and how it is read (table and column names are Core
Data's: ``Z`` + the attribute name, ``Z_ENT`` the row's entity):

* **Entities are resolved by name**, never by number. ``Z_PRIMARYKEY`` maps
  each entity name to its id and its parent entity; the ids differ between
  Quicken versions. ``ZTRANSACTION`` holds ``CashFlowTransaction`` (register
  rows), ``SmartCashFlowTransaction`` (reminders: no register account, a
  target account instead) and ``InvestmentTransaction`` (buys, sells, ...).
* **Dates** are Core Data timestamps: seconds since 2001-01-01 UTC, stored at
  12:00 UTC of the calendar day. A row's date is ``ZENTEREDDATE`` (the
  register's Date column, never null); ``ZPOSTEDDATE`` is the bank's posting
  date of a downloaded row and is null on every row typed by hand, so it is
  only the fallback. A timestamp at any other time of day is read as its UTC
  calendar day and counted (``off_noon_dates``).
* **Amounts** are ``DECIMAL`` columns that SQLite hands back as floats. They
  are converted through their shortest decimal text and rounded to cents
  (what the register shows and an export writes), never used as floats.
* **Lines.** Every transaction has one or more ``ZCASHFLOWTRANSACTIONENTRY``
  rows (``ZPARENT``), ordered by ``ZSEQUENCENUMBER``: one for an ordinary
  row, several for a split. A line's ``ZCATEGORYTAG`` is a ``ZTAG`` row of
  entity ``CategoryTag`` whose ``ZPARENTCATEGORY`` chain gives the
  ``Parent:Child`` path.
* **Transfers.** A line's ``ZTRANSFER`` is text holding the ``ZQUICKENID`` of
  the *other account's line* (not its primary key), and that line's
  ``ZTRANSFER`` holds this one's: an exact, two-way link, compared as text
  whatever the ids look like. The two sides are separate transactions with
  their own dates, often a few days apart. A
  ``ZTRANSFER`` that holds anything else (an account name left by an old
  import or a reminder) links nothing: the other account has no such row.
* **Tags** (decision 520) are ``ZTAG`` rows of entity ``UserTag``, with a name
  and a description (``ZUSERDESCRIPTION``). Which lines have them is in a table
  Core Data makes for the two entities and names by their numbers:
  ``Z_<entry>USERTAGS``, with a column for each. The reader builds those names
  from ``Z_PRIMARYKEY`` and, when the file has no such table, reads no tags and
  notes that (``tags_not_found``). A file has a table of the same shape for
  Quicken's own rules (``QuickFillRuleSplitEntry``), which is not read. Built
  from the structure of a real file and synthetic rows: no file with tagged
  transactions has been read yet.
* **Opening balances** are ordinary rows whose payee has the internal name
  ``Opening Balance`` or ``Live Opening Balance`` (and ``ZDATASOURCE``
  ``OPENING``), with one line and no transfer; their category, Quicken's
  ``Adjustment``, is shared with reconcile and balance adjustments and says
  nothing. An account need not have one.
* **Cleared state** is ``ZRECONCILESTATUS``: null or 0 uncleared, 1 cleared,
  2 reconciled.
* **Closed accounts** have ``ZCLOSED`` 1 and ``ZCLOSEDDATE``.
* **Deleted rows** stay as tombstones with ``ZDELETIONCOUNT`` above 0.

Deliberately not strict about the schema version: the reader checks that the
tables and columns it uses exist and says which one is missing otherwise.

An account that holds investment transactions is an investment account
whatever its type is called, and a type the reader does not know gets no
suggested type: nothing is imported as a cash register by default.

The file is opened read-only, never written, and nothing is created beside
it, in either journal mode (see ``_open``). It is someone else's database, so
nothing it carries is run or compiled: views, triggers and extensions are off
on the connection; its catalog is read first and a file that defines a view,
or in which a name the reader uses is not a plain table (or has a computed
column), is refused; an authorizer lets the connection read only the tables
and columns named here; and SQLite's memory, values, numbers, the metadata
label and reading time are bounded.
Dates outside :data:`EARLIEST_DATE` .. :data:`LATEST_DATE` are not dates.
mypy-strict (``purser.core``).
"""

import json
import math
import plistlib
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from datetime import date as date_type
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from purser.core import ledger as core_ledger
from purser.core import qif as core_qif

# Core Data timestamps count seconds from 2001-01-01T00:00:00Z.
CORE_DATA_EPOCH = 978307200

CENT = Decimal("0.01")

# The dates a Quicken register row can plausibly carry. A stored timestamp
# outside them reads as no date (the row is then unreadable and counted), so
# a stray year cannot stretch what is built per year, such as the
# reconciliation report's year ends. One range for every ledger date
# (``core.ledger``): a person's entry, the other file readers and Plaid's rows
# take the same bounds.
EARLIEST_DATE = core_ledger.EARLIEST_DATE
LATEST_DATE = core_ledger.LATEST_DATE

# Quicken account type (``ZACCOUNT.ZTYPENAME``) -> the Purser type suggested
# for it. Investment types are matched by prefix (BROKERAGENORMAL,
# RETIREMENTIRA, DEFERREDCOMPRETIREMENT401K, ...).
_TYPE_MAP = {
    "CHECKING": "checking",
    "SAVINGS": "savings",
    "MONEYMARKET": "savings",
    "CASH": "cash",
    "CREDITCARD": "credit_card",
    "CREDITLINE": "loan",
    "LOAN": "loan",
    "AUTO": "loan",
    "MORTGAGE": "loan",
    "STUDENT": "loan",
    "LIABILITY": "loan",
    "ASSET": "property",
    "REALESTATE": "property",
    "VEHICLE": "property",
}
_INVESTMENT_PREFIXES = ("BROKERAGE", "RETIREMENT", "DEFERREDCOMP")
# What the planner's preview shows as the type of an account whose Quicken
# type is not known: not an account type, so nothing can be created as it.
UNKNOWN_TYPE = "unknown"

# Internal names Quicken gives its own payees and categories.
_OPENING_PAYEES = frozenset({"Opening Balance", "Live Opening Balance"})
_OPENING_DATASOURCE = "OPENING"
_UNCATEGORIZED = "Uncategorized"
_TRANSFER = "Transfer"

_SQLITE_MAGIC = b"SQLite format 3\x00"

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
        "ZUSERPAYEE",
        "ZNOTE",
        "ZCHECKNUMBER",
        "ZRECONCILESTATUS",
    ),
    "ZCASHFLOWTRANSACTIONENTRY": (
        "Z_PK",
        "ZPARENT",
        "ZQUICKENID",
        "ZSEQUENCENUMBER",
        "ZAMOUNT",
        "ZCATEGORYTAG",
        "ZTRANSFER",
        "ZNOTE",
    ),
    "ZTAG": ("Z_PK", "Z_ENT", "ZNAME", "ZPARENTCATEGORY"),
    "ZUSERPAYEE": ("Z_PK", "ZNAME"),
}
# Read when present; a store without one reads as if every row held NULL.
_OPTIONAL: dict[str, tuple[str, ...]] = {
    "ZACCOUNT": ("ZCURRENCY",),
    "ZTRANSACTION": ("ZPOSTEDDATE", "ZTARGETACCOUNT", "ZDATASOURCE", "ZDELETIONCOUNT"),
    "ZCASHFLOWTRANSACTIONENTRY": ("ZDELETIONCOUNT",),
    "ZTAG": ("ZINTERNALNAME", "ZTYPE", "ZUSERDESCRIPTION"),
    "ZUSERPAYEE": ("ZINTERNALNAME",),
}
_ENTITIES = ("CashFlowTransaction", "CategoryTag")
# A line and a user's tag: the two entities the table of tagged lines joins.
_LINE_ENTITY, _TAG_ENTITY = "CashFlowTransactionEntry", "UserTag"

# Everything the reader's own statements read, table -> columns, and nothing
# else: the connection's authorizer (``_authorizer``) refuses any other read.
_READS: dict[str, tuple[str, ...]] = {
    table: _REQUIRED.get(table, ()) + _OPTIONAL.get(table, ())
    for table in {**_REQUIRED, **_OPTIONAL}
} | {"Z_METADATA": ("Z_PLIST",)}
# The catalog's names, types and definitions, read (as text) to check what
# each name is; reading them compiles and runs nothing the file carries.
_CATALOG = {
    "SQLITE_MASTER": frozenset({"NAME", "TYPE", "TBL_NAME", "SQL"}),
    "SQLITE_SCHEMA": frozenset({"NAME", "TYPE", "TBL_NAME", "SQL"}),
}
# What a catalog row's ``type`` is, exactly, as SQLite writes it, and the
# first words of the definition each may carry (an index SQLite makes for a
# constraint has none).
_CATALOG_HEADS: dict[str, tuple[tuple[str, str], ...]] = {
    "table": (("CREATE", "TABLE"), ("CREATE", "VIRTUAL")),
    "index": (("CREATE", "INDEX"), ("CREATE", "UNIQUE")),
    "view": (("CREATE", "VIEW"),),
    "trigger": (("CREATE", "TRIGGER"),),
}
# Pragmas the readers issue (and the two settings ``_open`` makes, read
# back by the tests); any other pragma is refused. The one SQL function a
# reader's own statement calls (the investment reader's ORDER BY); any other
# function is refused.
_PRAGMAS = frozenset({"table_info", "table_xinfo"})
_SETTINGS = frozenset({"trusted_schema", "query_only"})
_FUNCTIONS = frozenset({"coalesce"})

# Bounds on what one file can make the connection do. The largest value it
# may hand back; Quicken's own values are names, notes and a metadata plist.
_VALUE_LIMIT = 16 * 1024 * 1024
_LIMITS: tuple[tuple[int, int], ...] = (
    (sqlite3.SQLITE_LIMIT_LENGTH, _VALUE_LIMIT),
    (sqlite3.SQLITE_LIMIT_SQL_LENGTH, 1_000_000),
    (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 50),
    (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 250),
    (sqlite3.SQLITE_LIMIT_VDBE_OP, 1_000_000),
    (sqlite3.SQLITE_LIMIT_FUNCTION_ARG, 8),
    (sqlite3.SQLITE_LIMIT_ATTACHED, 0),
    (sqlite3.SQLITE_LIMIT_WORKER_THREADS, 0),
)
# The most memory SQLite itself may hold while a file is read: its page
# cache and the scratch space of its sorts (kept in memory, never in a file).
# About the file's size for a file that is all rows, against about twenty
# times the file for the rows the reader builds in Python, so an honest file
# never reaches it first; a crafted one that makes SQLite allocate more is
# refused in words. SQLite's heap limit is one for the whole process
# (Purser's only SQLite use is reading these files), and it can only be
# lowered.
_HEAP_LIMIT = 256 * 1024 * 1024
# The longest name the file may give something many rows point at: a payee
# (and its internal name), an account and its currency, a security and its
# ticker, a category's label and its whole ``Parent:Child`` path. The read
# keeps one string per name, but the commit's archive and the planner copy it
# once per row, so a long one costs rows times its length. Real names are
# well under 100 characters; a file past this is not one Quicken wrote. A
# memo, a note or a check number belongs to one row and is not bounded here.
_NAME_LIMIT = 1024
# How deep a category may nest (Quicken nests a few levels), and the most
# categories a file may name (the import's own cap, read no further).
_CATEGORY_DEPTH_LIMIT = 32
_CATEGORY_LIMIT = core_qif.MAX_FILE_CATEGORIES
# The largest metadata property list the reader decodes for its label.
_METADATA_LIMIT = 256 * 1024
# The longest text a stored number may have, and the largest and smallest
# magnitude (as a power of ten) it may take: far beyond any amount, share
# count, price or ratio, and small enough that no arithmetic on it is costly.
_NUMBER_TEXT_LIMIT = 100
# Below 10**13: what the ledger's NUMERIC(24, 10) columns (shares, prices)
# hold, and its NUMERIC(20, 4) amounts with room to spare.
_NUMBER_LARGEST_EXPONENT = 12
_NUMBER_SMALLEST_EXPONENT = -20

# The longest one reader may take over a file, all its statements together:
# a minute plus a second per MiB of the file. Reading is linear in the file's
# size (nothing the file carries runs), at a few MiB a second on a busy host
# for the densest synthetic register, so a genuine file passes with a wide
# margin (a 1 GiB file gets about 18 minutes) and a small one cannot hold a
# worker for long.
_TIME_BUDGET_BASE_SECONDS = 60.0
_TIME_BUDGET_SECONDS_PER_MIB = 1.0
# How many virtual-machine steps run between two looks at the clock.
_PROGRESS_STEPS = 10_000


class QuickenFileError(Exception):
    """A file the reader cannot use, with a message a person can act on.

    ``code`` names the case for callers that branch on it: ``not_found``,
    ``not_quicken``, ``not_a_database``, ``unsupported_schema``, ``in_use``,
    ``damaged`` or ``too_large`` (reading it needed more memory than Purser
    allows, :data:`_HEAP_LIMIT`).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class QuickenAccount:
    name: str
    quicken_type: str  # ZTYPENAME, verbatim
    # The Purser account type suggested for it; None for a Quicken type this
    # reader does not know, which the person must then choose.
    suggested_type: str | None
    investment: bool
    closed: bool
    closed_on: date_type | None
    currency: str


@dataclass(frozen=True)
class QuickenLine:
    """One line of a register row. ``transfer_account`` names the other
    account of an exactly linked transfer and ``peer_date`` the date its row
    carries there; ``category`` is the ``Parent:Child`` path otherwise."""

    amount: Decimal
    category: str | None
    transfer_account: str | None
    peer_date: date_type | None
    memo: str | None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuickenTransaction:
    date: date_type
    amount: Decimal
    payee: str | None
    memo: str | None
    check_number: str | None
    cleared: bool  # cleared or reconciled
    reconciled: bool
    kind: str  # "cash" | "opening" | "reminder" | "investment"
    lines: tuple[QuickenLine, ...]


@dataclass
class QuickenFile:
    """A Quicken for Mac file as the import uses it.

    ``transactions`` is keyed by account name, rows in date order; an account
    with no rows has no key. ``category_kinds`` gives each category path its
    Quicken kind (``expense`` / ``income``) where the file states one, and
    ``tag_descriptions`` a tag's description where it has one.
    ``stats`` counts what the reader met, including what it left out.
    """

    accounts: list[QuickenAccount] = field(default_factory=list)
    transactions: dict[str, list[QuickenTransaction]] = field(default_factory=dict)
    category_kinds: dict[str, str] = field(default_factory=dict)
    tag_descriptions: dict[str, str] = field(default_factory=dict)
    model_version: str | None = None
    stats: dict[str, int] = field(default_factory=dict)
    # How the file was opened, when that matters to the reader of the result:
    # ``wal_standalone`` (a write-ahead-log database that arrived without its
    # log: recent changes may be missing), ``wal_copied`` (read through a
    # private copy that included its log). And ``tags_not_found``: the file
    # does not say where its tags are, so none was read.
    notes: set[str] = field(default_factory=set)
    # ``account``'s index by name (#930): built on first lookup, rebuilt when
    # ``accounts`` is replaced or changes length.
    _by_name: dict[str, QuickenAccount] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _indexed: tuple[list[QuickenAccount], int] | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def account(self, name: str) -> QuickenAccount | None:
        """The first account named ``name`` (a name can repeat), or None."""
        indexed = self._indexed
        if indexed is None or indexed[0] is not self.accounts or indexed[1] != len(self.accounts):
            by_name: dict[str, QuickenAccount] = {}
            for account in self.accounts:
                by_name.setdefault(account.name, account)
            self._by_name = by_name
            self._indexed = (self.accounts, len(self.accounts))
        return self._by_name.get(name)


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------


def to_cents(value: Any) -> Decimal | None:
    """A stored amount as a ``Decimal`` in cents, or None when it is not a
    finite number.

    SQLite returns a ``DECIMAL`` column as a float (or an int for a whole
    amount). The float is never used in arithmetic: it goes through
    ``repr``, the shortest text that round-trips, so a stored 12.34 reads
    ``12.34`` and a stored 0.30000000000000004 rounds to ``0.30``. NULL reads
    as zero (a row with no amount moves no money).
    """
    if value is None:
        return Decimal("0.00")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        whole = bounded_decimal(str(value))
        return None if whole is None else whole.quantize(CENT)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        text = repr(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    amount = bounded_decimal(text)
    if amount is None:
        return None
    try:
        return amount.quantize(CENT, rounding=ROUND_HALF_EVEN)
    except InvalidOperation:  # more digits than the context holds
        return None


def bounded_decimal(text: str) -> Decimal | None:
    """Stored number text as a ``Decimal``, or None when it is not a finite
    number of a size Quicken writes: at most ``_NUMBER_TEXT_LIMIT``
    characters, and zero or of a magnitude from 10**-20 to below 10**13 (the
    ledger stores no larger share count or price). A file chooses a column's
    type, so ``1E+20000000`` can arrive as text; any arithmetic on it (a
    fraction, a sum) would cost without bound."""
    if len(text) > _NUMBER_TEXT_LIMIT:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    if number and not (_NUMBER_SMALLEST_EXPONENT <= number.adjusted() <= _NUMBER_LARGEST_EXPONENT):
        return None
    return number


def at_noon_utc(value: Any) -> bool:
    """Whether a Core Data timestamp sits at exactly 12:00 UTC, where Quicken
    puts every calendar date."""
    return isinstance(value, int | float) and not isinstance(value, bool) and value % 86400 == 43200


def to_date(value: Any) -> date_type | None:
    """A Core Data timestamp as its UTC calendar date, or None.

    Quicken stores a calendar date at 12:00 UTC of that day, which reads as
    the same day in every time zone. A timestamp at any other time of day is
    not that convention; its date is still taken as the UTC calendar day, the
    only reading that needs no guess about the writer's time zone, and the
    reader counts such rows (``off_noon_dates``) because that day can be one
    off the day the register shows. A date before :data:`EARLIEST_DATE` or
    after :data:`LATEST_DATE` reads as None."""
    if value is None or isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        day = datetime.fromtimestamp(value + CORE_DATA_EPOCH, tz=UTC).date()
    except (OverflowError, OSError, ValueError):
        return None
    # Outside the plausible range a timestamp is a damaged value, not a date.
    return day if EARLIEST_DATE <= day <= LATEST_DATE else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _id_key(value: Any) -> str | None:
    """A ``ZQUICKENID`` as the text a ``ZTRANSFER`` names it by."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return _text(value)


def suggested_type(quicken_type: str) -> str | None:
    """The Purser account type suggested for a Quicken account type, or None
    for one this table does not know. No guess is made for those: an
    education-savings or health-savings account read as a checking account
    would import its investment activity as bank rows."""
    name = quicken_type.strip().upper()
    if is_investment_type(name):
        return "brokerage"
    return _TYPE_MAP.get(name)


def is_investment_type(quicken_type: str) -> bool:
    return quicken_type.strip().upper().startswith(_INVESTMENT_PREFIXES)


# ---------------------------------------------------------------------------
# Opening the file
# ---------------------------------------------------------------------------

_BUNDLE_HINT = (
    "choose the file named 'data' inside the .quicken bundle "
    "(in Finder: right-click the Quicken file, Show Package Contents)"
)
_QUIT_HINT = (
    "quit Quicken and try again, or copy the .quicken file while Quicken is closed "
    "and read the copy"
)


def resolve_path(path: Path) -> Path:
    """The data file for ``path``: the file itself, or ``data`` inside a
    ``.quicken`` bundle directory."""
    if path.is_dir():
        inner = path / "data"
        if inner.is_file():
            return inner
        raise QuickenFileError(
            "not_quicken", f"{path} is a folder without a 'data' file; {_BUNDLE_HINT}"
        )
    return path


def _is_wal(header: bytes) -> bool:
    """Whether a SQLite header says the database is in write-ahead-log mode
    (bytes 18 and 19, the file format's write and read versions, are 2)."""
    return len(header) > 19 and 2 in (header[18], header[19])


def _beside(path: Path, suffix: str) -> Path | None:
    """The non-empty companion file ``<name><suffix>`` next to ``path``."""
    beside = path.with_name(path.name + suffix)
    try:
        return beside if beside.is_file() and beside.stat().st_size > 0 else None
    except OSError:
        return None


def _check_file(path: Path) -> bytes:
    """Refuse, before SQLite touches it, a file that is missing, is not a
    SQLite database (an encrypted Quicken file is not one either), or has a
    rollback journal beside it. Returns the file's header."""
    if not path.exists():
        raise QuickenFileError("not_found", f"{path} does not exist")
    if not path.is_file():
        raise QuickenFileError("not_quicken", f"{path} is not a file; {_BUNDLE_HINT}")
    try:
        with path.open("rb") as handle:
            head = handle.read(100)
    except OSError as exc:
        raise QuickenFileError("not_found", f"{path} cannot be read: {exc.strerror}") from exc
    if not head:
        raise QuickenFileError("not_quicken", f"{path} is empty; {_BUNDLE_HINT}")
    if head[: len(_SQLITE_MAGIC)] != _SQLITE_MAGIC:
        raise QuickenFileError(
            "not_a_database",
            f"{path} is not a readable Quicken for Mac data file. If the Quicken file has a "
            "password, remove it in Quicken first (a password encrypts the file); "
            f"otherwise {_BUNDLE_HINT}",
        )
    journal = _beside(path, "-journal")
    if journal is not None:
        raise QuickenFileError(
            "in_use",
            f"{path} has unfinished changes beside it ({journal.name}): Quicken is running "
            f"or did not quit cleanly. {_QUIT_HINT[0].upper()}{_QUIT_HINT[1:]}",
        )
    return head


def _shown(name: str, limit: int = 80) -> str:
    """A name or text from the file as a message shows it: control
    characters escaped (a newline or an escape sequence never reaches a
    terminal as one), cut to ``limit`` characters."""
    cut = name if len(name) <= limit else name[:limit] + "..."
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in cut)


def _unreadable(path: Path, why: str) -> QuickenFileError:
    """The refusal of a file that holds something the reader will not run or
    read: the same words whatever the case, then what was found."""
    return QuickenFileError(
        "not_quicken",
        f"{path} is not a Quicken for Mac data file Purser can read: {why}; {_BUNDLE_HINT}",
    )


def shared_name(path: Path, value: Any) -> str | None:
    """A name many rows point at (see :data:`_NAME_LIMIT`), read as
    ``_text`` reads it; a longer one refuses the file. Both readers read
    every such name through it."""
    text = _text(value)
    if text is not None and len(text) > _NAME_LIMIT:
        raise _unreadable(
            path, f"a name is longer than {_NAME_LIMIT:,} characters ({_shown(text, 40)})"
        )
    return text


def too_many_categories(path: Path, count: int) -> None:
    """Stop reading categories past the import's cap (both readers)."""
    if count > _CATEGORY_LIMIT:
        raise _unreadable(path, f"it names more than {_CATEGORY_LIMIT:,} categories")


def category_paths(
    path: Path, tags: Mapping[Any, tuple[str | None, Any, Any, Any]]
) -> dict[Any, str | None]:
    """Each category's ``Parent:Child`` path (``tags``: key -> label, parent
    key, ...), built once so every line of a category shares one string. A
    chain that loops ends where it repeats. A category nested deeper than
    :data:`_CATEGORY_DEPTH_LIMIT`, or whose path is longer than
    :data:`_NAME_LIMIT`, refuses the file. Both readers use it."""
    paths: dict[Any, str | None] = {}
    for key in tags:
        parts: list[str] = []
        seen: set[Any] = set()
        current: Any = key
        while current is not None and current in tags and current not in seen:
            if len(seen) == _CATEGORY_DEPTH_LIMIT:
                raise _unreadable(
                    path, f"a category nests more than {_CATEGORY_DEPTH_LIMIT} levels deep"
                )
            seen.add(current)
            label, current = tags[current][0], tags[current][1]
            if label:
                parts.append(label)
        joined = ":".join(reversed(parts))
        if len(joined) > _NAME_LIMIT:
            raise _unreadable(path, f"a category's path is longer than {_NAME_LIMIT:,} characters")
        paths[key] = joined or None
    return paths


def _wrong_kind(path: Path) -> QuickenFileError:
    """A value of a kind Quicken does not write where a key or a number
    belongs (text as a row's key, a number too large to use)."""
    return _unreadable(
        path, "it holds a value of a kind Quicken does not write for a key or a number"
    )


def _sqlite_error(path: Path, exc: sqlite3.Error) -> QuickenFileError:
    text = str(exc).lower()
    # The connection's own guards (see ``_open``) refused a statement.
    if "not authorized" in text or "prohibited" in text or "no such module" in text:
        return _unreadable(
            path, "it holds something other than plain tables where Quicken keeps its data"
        )
    if "interrupted" in text:
        return _unreadable(path, "reading it took longer than Purser allows for a file of its size")
    if "too big" in text or "too long" in text or "too many" in text or "too complex" in text:
        return _unreadable(path, "it holds a value or a definition larger than Purser allows")
    if "locked" in text or "busy" in text:
        return QuickenFileError(
            "in_use", f"{path} is in use by another program (Quicken is running): {_QUIT_HINT}"
        )
    if "not a database" in text or "encrypted" in text:
        return QuickenFileError(
            "not_a_database",
            f"{path} is not a readable Quicken for Mac data file. If the Quicken file has a "
            f"password, remove it in Quicken first; otherwise {_BUNDLE_HINT}",
        )
    if "malformed" in text or "corrupt" in text or "disk i/o" in text:
        return QuickenFileError(
            "damaged",
            f"{path} is damaged or was copied while Quicken was writing it: {_QUIT_HINT}",
        )
    return QuickenFileError(
        "damaged", f"{path} cannot be read ({_shown(str(exc), 200)}): {_QUIT_HINT}"
    )


class _ReaderConnection(sqlite3.Connection):
    """A connection that knows which of a reader's names the catalog check
    found to be plain tables (folded): the only tables it may ask about or
    read, and the columns of them it may read (``reads``)."""

    plain_tables: set[str]
    reads: Mapping[str, Collection[str]]


def _authorizer(
    reads: Mapping[str, Collection[str]], plain: set[str]
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    """Deny by default: the reader's statements may read the named columns of
    the named tables in the main database and the catalog's names, issue the
    pragmas it uses, call ``coalesce`` and open its read transaction. A table
    is read, or a pragma asked about it, only once the catalog check has put
    it in ``plain``. Nothing else is allowed, and nothing at all from inside
    a view or trigger. Names are compared without case, as SQLite compares
    them."""
    allowed = {
        _fold(table): frozenset(_fold(column) for column in columns)
        for table, columns in reads.items()
    } | _CATALOG

    def check(
        action: int, arg1: str | None, arg2: str | None, database: str | None, source: str | None
    ) -> int:
        if source is not None:
            return sqlite3.SQLITE_DENY
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION):
            return sqlite3.SQLITE_OK
        table = _fold(arg1 or "")
        if (
            action == sqlite3.SQLITE_READ
            and database == "main"
            and (table in _CATALOG or table in plain)
            and _fold(arg2 or "") in allowed.get(table, ())
        ):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA:
            pragma = (arg1 or "").lower()
            if pragma in _PRAGMAS and arg2 is not None and _fold(arg2) in plain:
                return sqlite3.SQLITE_OK
            if pragma in _SETTINGS and arg2 is None:  # read, never set
                return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in _FUNCTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return check


def _time_budget(target: Path) -> float:
    """Seconds one reader may take over ``target`` (and a log beside it)."""
    size = 0
    for suffix in ("", "-wal"):
        with suppress(OSError):
            size += target.with_name(target.name + suffix).stat().st_size
    return _TIME_BUDGET_BASE_SECONDS + _TIME_BUDGET_SECONDS_PER_MIB * size / (1024 * 1024)


def _harden(
    connection: sqlite3.Connection, reads: Mapping[str, Collection[str]], budget: float
) -> None:
    """Make the connection run nothing the file carries: no views, triggers
    or extensions, untrusted schema, defensive, query-only; bound SQLite's
    memory, the size of a value and of a statement, attach nothing; stop any
    read that outlasts ``budget`` seconds; and authorize only what the reader
    reads."""
    connection.execute(f"PRAGMA hard_heap_limit = {_HEAP_LIMIT}")
    connection.execute("PRAGMA trusted_schema = OFF")
    connection.execute("PRAGMA query_only = ON")
    # SQLite's scratch space (sorting, temporary b-trees) in memory, where the
    # heap limit counts it, never in a file.
    connection.execute("PRAGMA temp_store = MEMORY")
    for option, enabled in (
        (sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True),
        (sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False),
        (sqlite3.SQLITE_DBCONFIG_ENABLE_VIEW, False),
        (sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False),
        (sqlite3.SQLITE_DBCONFIG_ENABLE_LOAD_EXTENSION, False),
        (sqlite3.SQLITE_DBCONFIG_ENABLE_FTS3_TOKENIZER, False),
    ):
        connection.setconfig(option, enabled)
    for limit, value in _LIMITS:
        connection.setlimit(limit, value)
    deadline = time.monotonic() + budget
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), _PROGRESS_STEPS)
    plain: set[str] = set()
    if isinstance(connection, _ReaderConnection):
        connection.plain_tables = plain
        connection.reads = reads
    connection.set_authorizer(_authorizer(reads, plain))


def _fold(name: str) -> str:
    """A name as SQLite compares it: ASCII letters without case, nothing else
    folded (Python's ``upper`` would also fold some other letters)."""
    return name.translate(_ASCII_UPPER)


_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _statement_head(sql: str) -> list[str]:
    """The first two words of a ``CREATE`` statement, upper case, with SQL
    comments skipped as SQLite's tokenizer skips them."""
    words: list[str] = []
    index, size = 0, len(sql)
    while index < size and len(words) < 2:
        if sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = size if newline < 0 else newline + 1
        elif sql.startswith("/*", index):
            close = sql.find("*/", index + 2)
            index = size if close < 0 else close + 2
        elif sql[index] in " \t\n\f\r":
            index += 1
        else:
            stop = index
            while stop < size and (
                sql[stop].isascii() and (sql[stop].isalnum() or sql[stop] == "_")
            ):
                stop += 1
            if stop == index:  # not a word: no further words count
                break
            words.append(_fold(sql[index:stop]))
            index = stop
    return words


# The objects named ``sqlite_*`` SQLite itself makes in a database file: its
# sequence and statistics tables, and the indexes it makes for a constraint
# (which have no definition).
_SQLITE_TABLES = frozenset(
    {"SQLITE_SEQUENCE", "SQLITE_STAT1", "SQLITE_STAT2", "SQLITE_STAT3", "SQLITE_STAT4"}
)


def _sqlite_would_write(kind: str, name: str, table: str, sql: str | None) -> bool:
    """Whether a catalog row is one SQLite itself would write as far as its
    own names go: no index or trigger on one of its own tables (a file can
    carry an index on the catalog, which SQLite would then read from), and
    no other object named like its own."""
    if kind in ("index", "trigger") and _fold(table).startswith("SQLITE_"):
        return False
    if not _fold(name).startswith("SQLITE_"):
        return True
    if kind == "table":
        return _fold(name) in _SQLITE_TABLES and _fold(table) == _fold(name)
    return kind == "index" and sql is None and _fold(name).startswith("SQLITE_AUTOINDEX_")


def _refuse_what_is_not_a_table(
    path: Path, connection: sqlite3.Connection, names: Collection[str]
) -> None:
    """Refuse the file, before any of its tables is read or any of its
    definitions is compiled, unless its catalog says plainly what each object
    is and nothing in it is a view, or a reader's name that is not a plain
    table. Decided from the catalog's rows, a plain read of ``sqlite_master``
    that compiles nothing the file carries, read exactly:

    * every row's ``type`` is exactly ``table``, ``index``, ``view`` or
      ``trigger`` as text, its ``name`` and ``tbl_name`` are text, its ``sql``
      text or NULL, none holds a NUL, and its definition starts as that type's
      does. SQLite compares ``type`` without case and reads each cell up to a
      NUL, so anything else could be a view or table that SQLite sees and a
      lenient check would not;
    * no row is a view (by its ``type`` or by its definition): a Quicken data
      file has none, and SQLite compiles a view's body just to describe it;
    * a name the reader reads is a plain table (``CREATE TABLE``), held once,
      or absent.

    Only the names found to be plain tables go into the connection's
    ``plain_tables``, the only tables its authorizer lets anything read or
    ask about; then a computed column in them is refused too
    (``table_xinfo``, which on a plain table compiles nothing)."""
    catalog: list[tuple[str, str, list[str]]] = []
    # NOT INDEXED: the catalog table itself, never an index a file may carry
    # on it (SQLite loads such an index from a file and would answer from
    # it, a b-tree the file's author fills, while it loaded the table).
    for kind, name, table, sql in connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master NOT INDEXED"
    ):
        if not (
            isinstance(kind, str)
            and isinstance(name, str)
            and isinstance(table, str)
            and (sql is None or isinstance(sql, str))
            and not any("\x00" in cell for cell in (kind, name, table, sql or ""))
            and kind in _CATALOG_HEADS
        ):
            raise _unreadable(path, "its catalog is not written the way SQLite writes it")
        if not _sqlite_would_write(kind, name, table, sql):
            raise _unreadable(path, "its catalog is not written the way SQLite writes it")
        head = _statement_head(sql) if sql is not None else []
        if head[:2] == ["CREATE", "VIEW"] or kind == "view":
            catalog.append(("view", name, head))
            continue
        if not (tuple(head) in _CATALOG_HEADS[kind] or (kind == "index" and sql is None)):
            raise _unreadable(path, "its catalog is not written the way SQLite writes it")
        catalog.append((kind, name, head))
    views = [name for kind, name, _head in catalog if kind == "view"]
    if views:
        raise _unreadable(
            path, f"it defines views ({', '.join(_shown(v) for v in sorted(views)[:3])})"
        )
    plain: set[str] = getattr(connection, "plain_tables", set())
    present: list[tuple[str, str]] = []
    for name in sorted(names):
        rows = [
            (found, head)
            for kind, found, head in catalog
            if kind == "table" and _fold(found) == _fold(name)
        ]
        if len(rows) > 1:
            raise _unreadable(path, f"{name} is defined more than once")
        if not rows:
            continue
        found, head = rows[0]
        if head != ["CREATE", "TABLE"]:
            raise _unreadable(path, f"{_shown(found)} is a virtual table where Quicken has a table")
        present.append((name, found))
    plain.update(_fold(name) for name, _found in present)
    for name, found in present:
        computed = [
            str(column[1])
            for column in connection.execute(f'PRAGMA main.table_xinfo("{name}")')
            if column[6]
        ]
        if computed:
            raise _unreadable(
                path,
                f"{_shown(found)} has computed columns "
                f"({', '.join(_shown(c) for c in computed[:3])})",
            )


@contextmanager
def _open(
    path: Path,
    *,
    standalone: bool = False,
    reads: Mapping[str, Collection[str]] = _READS,
) -> Iterator[tuple[sqlite3.Connection, set[str]]]:
    """A read-only connection inside one read transaction, so every table is
    read from the same state, and the notes the way it was opened leaves.

    Nothing is ever created beside the file. How that is kept depends on the
    database's journal mode:

    * **Rollback journal** (what Quicken writes): ``mode=ro``, which creates
      nothing and honours another program's locks, so a file Quicken is
      writing is refused rather than read half-updated.
    * **Write-ahead log**: SQLite cannot read such a database read-only
      without creating ``-shm`` (and ``-wal``) files next to it. With no
      ``-wal`` beside it the main file is complete and is opened
      ``immutable``. With one, ``data``, ``-wal`` and ``-shm`` are copied to a
      private temporary directory and the copy is read, so the log's recent
      changes are included (note ``wal_copied``).

    ``standalone`` says the file arrived alone (an upload): in write-ahead-log
    mode its ``-wal``, if it had one, is not here, so recent changes may be
    missing (note ``wal_standalone``).

    The store is someone's file, not Purser's, so nothing it carries runs
    (``_harden``): ``reads`` (table -> columns) is all the connection may
    read, and before anything is read each of those names must be a plain
    table without computed columns (``_refuse_what_is_not_a_table``). Every
    reader of the file opens it here and passes its own ``reads``
    (``purser.core.quicken_mac_investments`` does); none opens SQLite
    itself (``tests/test_quicken_mac.py`` checks)."""
    head = _check_file(path)
    notes: set[str] = set()
    scratch: Path | None = None
    target, query = path, "mode=ro"
    if _is_wal(head):
        wal = _beside(path, "-wal")
        if standalone:
            query = "immutable=1"
            notes.add("wal_standalone")
        elif wal is None:
            query = "immutable=1"
        else:
            scratch = Path(tempfile.mkdtemp(prefix="purser-quicken-"))
            try:
                for suffix in ("", "-wal", "-shm"):
                    source = path.with_name(path.name + suffix)
                    if source.is_file():
                        shutil.copyfile(source, scratch / ("data" + suffix))
            except OSError as exc:
                shutil.rmtree(scratch, ignore_errors=True)
                raise QuickenFileError(
                    "in_use",
                    f"{path} could not be copied to read it ({exc.strerror}): {_QUIT_HINT}",
                ) from exc
            target = scratch / "data"
            notes.add("wal_copied")
    try:
        uri = f"{target.resolve().as_uri()}?{query}"
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=1.0, factory=_ReaderConnection)
        except sqlite3.Error as exc:
            raise _sqlite_error(path, exc) from exc
        with closing(connection):
            try:
                _harden(connection, reads, _time_budget(target))
                connection.execute("BEGIN")
                _refuse_what_is_not_a_table(path, connection, reads)
                yield connection, notes
            except sqlite3.Error as exc:
                raise _sqlite_error(path, exc) from exc
    except MemoryError as exc:  # SQLite's heap limit, or the process's memory
        raise QuickenFileError(
            "too_large",
            f"{path} cannot be read: reading it needed more memory than Purser allows. "
            "Export the registers from Quicken as CSV and import that instead",
        ) from exc
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


def _views(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master NOT INDEXED WHERE type = 'view'"
        )
    }


def table_columns(connection: sqlite3.Connection, names: Collection[str]) -> dict[str, set[str]]:
    """The columns of each of ``names`` the store has, keyed by the reader's
    own spelling of the name; a table the store lacks has no key. Every
    reader of the file lists its tables this way, on a connection from
    ``_open``, and asks SQLite only about the names its catalog check found
    to be plain tables: a table that is not among them is not there."""
    plain: set[str] = getattr(connection, "plain_tables", set())
    out: dict[str, set[str]] = {}
    for name in names:
        if _fold(name) not in plain:
            continue
        found = {str(row[1]) for row in connection.execute(f'PRAGMA main.table_info("{name}")')}
        if found:
            out[name] = found
    return out


def _columns(connection: sqlite3.Connection) -> dict[str, set[str]]:
    """The columns of each table the reader uses."""
    return table_columns(connection, set(_REQUIRED) | set(_OPTIONAL))


def _model_version(connection: sqlite3.Connection) -> str | None:
    """Core Data's model version identifier (a schema label of the form
    ``ModelBundle N``), for messages. None when the store has none."""
    # Only a Z_METADATA the catalog check found to be a plain table is read.
    if _fold("Z_METADATA") not in getattr(connection, "plain_tables", set()):
        return None
    try:
        row = connection.execute("SELECT Z_PLIST FROM Z_METADATA").fetchone()
    except sqlite3.Error:
        return None
    # A real one is a few kilobytes. Only a string is taken as the label:
    # anything else could be a structure whose text has no useful bound.
    if row is None or not isinstance(row[0], bytes) or len(row[0]) > _METADATA_LIMIT:
        return None
    try:
        metadata = plistlib.loads(row[0])
    except Exception:
        return None
    identifiers = (
        metadata.get("NSStoreModelVersionIdentifiers") if isinstance(metadata, dict) else None
    )
    if isinstance(identifiers, list) and identifiers and isinstance(identifiers[0], str):
        return _shown(identifiers[0], 80)
    return None


def _check_schema(
    path: Path, columns: dict[str, set[str]], version: str | None, views: set[str]
) -> None:
    disguised = sorted(views & (set(_REQUIRED) | set(_OPTIONAL)))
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
        label = f" (data model {version})" if version else ""
        raise QuickenFileError(
            "unsupported_schema",
            f"{path} was written by a Quicken version{label} that stores its data differently: "
            f"{', '.join(names[:6])} {'is' if len(names) == 1 else 'are'} missing. "
            "Export the registers from Quicken as CSV and import that instead.",
        )


def _select(table: str, columns: dict[str, set[str]]) -> str:
    """``SELECT`` of the required then the optional columns of ``table``, an
    absent optional column reading as NULL."""
    present = columns[table]
    parts = [f'"{c}"' for c in _REQUIRED[table]]
    parts += [f'"{c}"' if c in present else f'NULL AS "{c}"' for c in _OPTIONAL.get(table, ())]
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
    known |= {"CategoryTag", _TAG_ENTITY}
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
    missing = [name for name in _ENTITIES if name not in kinds.values()]
    if missing:
        label = f" (data model {version})" if version else ""
        raise QuickenFileError(
            "unsupported_schema",
            f"{path} was written by a Quicken version{label} that stores its data differently: "
            f"it has no {' or '.join(missing)} records. "
            "Export the registers from Quicken as CSV and import that instead.",
        )
    return kinds


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _tagged_lines(path: Path, connection: sqlite3.Connection) -> Iterable[tuple[Any, Any]] | None:
    """``(line, tag)`` keys of each tag on a line, or None when the file has no
    table of them by the name Core Data gives it. The table's name is the
    file's, so it is checked as the reader's own names are, and only then may
    its two columns be read."""
    numbers = {
        name: ent
        for ent, name in connection.execute("SELECT Z_ENT, Z_NAME FROM Z_PRIMARYKEY")
        if isinstance(ent, int) and ent > 0
    }
    line, tag = numbers.get(_LINE_ENTITY), numbers.get(_TAG_ENTITY)
    if line is None or tag is None or not isinstance(connection, _ReaderConnection):
        return None
    table = f"Z_{line}USERTAGS"
    columns = (f"Z_{line}CASHFLOWTRANSACTIONENTRIES", f"Z_{tag}USERTAGS")
    _refuse_what_is_not_a_table(path, connection, {table})
    if not set(columns) <= table_columns(connection, {table}).get(table, set()):
        return None
    connection.set_authorizer(
        _authorizer({**connection.reads, table: columns}, connection.plain_tables)
    )
    return connection.execute(f'SELECT "{columns[0]}", "{columns[1]}" FROM "{table}"')


@dataclass
class _Entry:
    pk: int
    parent: int
    quicken_id: str | None  # ZQUICKENID as text: what a ZTRANSFER holds
    amount: Decimal
    tag: int | None
    transfer: str | None
    memo: str | None


@dataclass
class _Row:
    pk: int
    kind: str  # "cash" | "reminder" | "investment"
    account: int | None
    date: date_type
    amount: Decimal
    payee: int | None
    memo: str | None
    check_number: str | None
    status: int
    datasource: str | None
    entries: list[_Entry] = field(default_factory=list)


def read(path: Path, *, standalone: bool = False) -> QuickenFile:
    """Read a Quicken for Mac data file. Raises :class:`QuickenFileError`
    (never a SQLite error) for a file that cannot be used.

    ``standalone``: the file arrived on its own (an upload), without whatever
    sat beside it in the bundle; see :func:`_open`."""
    path = resolve_path(path)
    with _open(path, standalone=standalone) as (connection, notes):
        columns = _columns(connection)
        version = _model_version(connection)
        _check_schema(path, columns, version, _views(connection))
        kinds = _entity_kinds(path, connection, version)
        try:
            result = _read(path, connection, columns, kinds)
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise _wrong_kind(path) from exc
    result.model_version = version
    result.notes |= notes
    return result


def _live(deletion_count: Any) -> bool:
    return not deletion_count


# A primary key as a dict key (#1006). Core Data writes 64-bit integers, and
# every reference this reader follows is one (``isinstance(x, int)`` on what
# SQLite returns), so those keys stay ints: at most 8 of them share a hash.
# A file can store any text in a Z_PK column, though, and ``int()`` turns
# text into an integer of any size; integers past 64 bits that share a hash
# (every multiple of 2**61 - 1) would make these dicts quadratic. No
# reference can name such a key, so it is kept as text, whose hash is
# randomized.
_PK_LIMIT = 2**63
_Key = int | str


def _pk(value: Any) -> _Key:
    number = int(value)
    return number if -_PK_LIMIT <= number < _PK_LIMIT else f"pk:{number}"


def _unique_names(raw: Sequence[tuple[int, str | None]]) -> dict[_Key, str]:
    """Account pk -> a name unique in the file. The first account of a name
    keeps it; a later one gets its number appended."""
    names: dict[_Key, str] = {}
    taken: set[str] = set()
    for pk, name in raw:
        # The key as shown: a long one would make a name rows share past
        # ``_NAME_LIMIT``.
        key = _shown(str(pk), 40)
        label = name or f"Account {key}"
        if label in taken:
            label = f"{label} ({key})"
        taken.add(label)
        names[_pk(pk)] = label
    return names


def _read(
    path: Path,
    connection: sqlite3.Connection,
    columns: dict[str, set[str]],
    kinds: dict[int, str],
) -> QuickenFile:
    stats = {
        "accounts": 0,
        "transactions": 0,
        "reminders": 0,
        "investment_transactions": 0,
        "deleted_rows": 0,
        "deleted_lines": 0,
        "linked_transfers": 0,
        "unlinked_transfers": 0,
        "transfer_categories": 0,
        "unreadable_rows": 0,
        "off_noon_dates": 0,
        "amount_mismatches": 0,
        "unknown_account_types": 0,
        "duplicate_account_names": 0,
    }

    # Accounts.
    account_rows = list(connection.execute(_select("ZACCOUNT", columns) + " ORDER BY Z_PK"))
    names = _unique_names([(int(r[0]), shared_name(path, r[1])) for r in account_rows])
    accounts: dict[_Key, QuickenAccount] = {}
    for pk, _name, type_name, closed, closed_date, currency in account_rows:
        quicken_type = _text(type_name) or ""
        accounts[_pk(pk)] = QuickenAccount(
            name=names[_pk(pk)],
            quicken_type=quicken_type,
            suggested_type=suggested_type(quicken_type),
            investment=is_investment_type(quicken_type),
            closed=bool(closed),
            closed_on=to_date(closed_date) if closed else None,
            currency=(shared_name(path, currency) or "USD").upper(),
        )
    stats["accounts"] = len(accounts)
    stats["duplicate_account_names"] = sum(
        1 for r in account_rows if _text(r[1]) is not None and names[_pk(r[0])] != _text(r[1])
    )

    # Payees: pk -> (name, internal name).
    payees: dict[_Key, tuple[str | None, str | None]] = {
        _pk(pk): (shared_name(path, name), shared_name(path, internal))
        for pk, name, internal in connection.execute(_select("ZUSERPAYEE", columns))
    }

    # Categories: pk -> (label, parent pk, internal name, type).
    tags: dict[_Key, tuple[str | None, int | None, str | None, Any]] = {}
    # The user's tags, a hidden one too, as a hidden category is: pk -> name.
    user_tags: dict[_Key, str] = {}
    tag_descriptions: dict[str, str] = {}
    for pk, ent, name, parent, internal, tag_type, about in connection.execute(
        _select("ZTAG", columns)
    ):
        if kinds.get(ent) == _TAG_ENTITY:
            label = " ".join((shared_name(path, name) or "").split())
            if len(label) > core_qif.MAX_TAG_NAME:
                raise _unreadable(
                    path,
                    f"a tag's name is longer than {core_qif.MAX_TAG_NAME:,} characters "
                    f"({_shown(label, 40)})",
                )
            if label:
                if len(user_tags) == _CATEGORY_LIMIT:
                    raise _unreadable(path, f"it names more than {_CATEGORY_LIMIT:,} tags")
                user_tags[_pk(pk)] = label
                if description := _text(about):
                    tag_descriptions.setdefault(label, description)
            continue
        if kinds.get(ent) != "CategoryTag":
            continue
        too_many_categories(path, len(tags) + 1)
        tags[_pk(pk)] = (
            shared_name(path, name) or shared_name(path, internal),
            parent if isinstance(parent, int) else None,
            shared_name(path, internal),
            tag_type,
        )

    paths = category_paths(path, tags)

    def tag_path(pk: _Key | None) -> str | None:
        """``Parent:Child`` for a category, None for none or Quicken's own
        Uncategorized placeholder."""
        if pk is None or pk not in tags:
            return None
        label, parent, internal, tag_type = tags[pk]
        if parent is None and tag_type == 0 and _UNCATEGORIZED in (internal, label):
            return None
        return paths[pk]

    def tag_root(pk: int) -> str | None:
        """The internal name (else the label) of a category's top ancestor."""
        seen: set[int] = set()
        current = pk
        while current in tags and current not in seen:
            seen.add(current)
            label, parent, internal, _type = tags[current]
            if parent is None or parent not in tags:
                return internal or label
            current = parent
        return None

    category_kinds: dict[str, str] = {}
    for pk, (_label, _parent, _internal, tag_type) in tags.items():
        category = tag_path(pk)
        if category is not None and tag_type in (1, 2):
            category_kinds[category] = "expense" if tag_type == 1 else "income"

    # Transactions, in date order.
    rows: dict[_Key, _Row] = {}
    for (
        pk,
        ent,
        account,
        entered,
        amount_raw,
        payee,
        note,
        check_number,
        status,
        posted,
        target,
        datasource,
        deleted,
    ) in connection.execute(_select("ZTRANSACTION", columns) + ' ORDER BY "ZENTEREDDATE", "Z_PK"'):
        if not _live(deleted):
            stats["deleted_rows"] += 1
            continue
        entity = kinds.get(ent)
        if entity == "SmartCashFlowTransaction":
            kind, owner = "reminder", target if target is not None else account
        elif entity == "InvestmentTransaction":
            kind, owner = "investment", account
        elif entity == "CashFlowTransaction":
            kind, owner = "cash", account
        else:
            stats["unreadable_rows"] += 1
            continue
        stamp = entered if to_date(entered) is not None else posted
        when = to_date(stamp)
        amount = to_cents(amount_raw)
        if kind == "investment" and amount is None:
            amount = Decimal("0.00")  # share moves carry no cash amount
        if when is None or amount is None or not isinstance(owner, int) or owner not in accounts:
            if kind == "reminder":
                stats["reminders"] += 1  # a reminder with no register to show in
            else:
                stats["unreadable_rows"] += 1
            continue
        rows[_pk(pk)] = _Row(
            pk=int(pk),
            kind=kind,
            account=owner,
            date=when,
            amount=amount,
            payee=payee if isinstance(payee, int) else None,
            memo=_text(note),
            check_number=_text(check_number),
            status=status if isinstance(status, int) else 0,
            datasource=_text(datasource),
        )
        if kind != "reminder" and not at_noon_utc(stamp):
            stats["off_noon_dates"] += 1

    # An account that holds investment transactions is an investment account
    # whatever its type is called: a type this reader has never seen (a new
    # education or health savings type) must not import as a cash register.
    holders = {row.account for row in rows.values() if row.kind == "investment"}
    for pk, account in list(accounts.items()):
        if pk in holders and not account.investment:
            account = replace(account, investment=True, suggested_type="brokerage")
            accounts[pk] = account
        if account.suggested_type is None:
            stats["unknown_account_types"] += 1

    # Lines, in split order.
    by_quicken_id: dict[str, _Entry] = {}
    entry_rows = connection.execute(
        _select("ZCASHFLOWTRANSACTIONENTRY", columns)
        + ' ORDER BY "ZPARENT", "ZSEQUENCENUMBER", "Z_PK"'
    )
    for pk, parent, quicken_id, _seq, amount_raw, tag, transfer, note, deleted in entry_rows:
        if not _live(deleted) or not isinstance(parent, int):
            # A tombstone, or a line whose row is gone: Quicken keeps both.
            stats["deleted_lines"] += 1
            continue
        if parent not in rows:
            continue  # the line of a row counted above as deleted or unreadable
        amount = to_cents(amount_raw)
        if amount is None:
            # The row keeps its own amount; this line explains none of it.
            amount = Decimal("0.00")
        entry = _Entry(
            pk=int(pk),
            parent=parent,
            quicken_id=_id_key(quicken_id),
            amount=amount,
            tag=tag if isinstance(tag, int) else None,
            transfer=_text(transfer),
            memo=_text(note),
        )
        rows[parent].entries.append(entry)
        if entry.quicken_id is not None:
            by_quicken_id[entry.quicken_id] = entry

    # Of the lines read: the table may name any number of others.
    line_tags: dict[int, set[str]] = {}
    tagged = _tagged_lines(path, connection)
    unknown = tagged is None and (user_tags or _TAG_ENTITY not in kinds.values())
    read = {entry.pk for row in rows.values() for entry in row.entries}
    for line_pk, tag_pk in tagged or ():
        if line_pk in read and isinstance(tag_pk, int) and tag_pk in user_tags:
            line_tags.setdefault(line_pk, set()).add(user_tags[tag_pk])

    def linked_peer(row: _Row, entry: _Entry) -> _Row | None:
        """The other account's row when ``entry`` is one side of an exact
        transfer link: the peer line exists, points back, sits in another
        account's register row and carries the opposite amount."""
        if entry.transfer is None or entry.quicken_id is None:
            return None
        # Ids are compared as text, whatever they look like: a negative or
        # non-numeric id is still an id, and a link is known by being mutual.
        peer = by_quicken_id.get(entry.transfer)
        if peer is None or peer.pk == entry.pk or peer.transfer != entry.quicken_id:
            return None
        other = rows[peer.parent]
        if other.kind == "reminder" or other.account == row.account:
            return None
        if peer.amount + entry.amount != 0:
            return None
        return other

    def line_of(row: _Row, entry: _Entry) -> QuickenLine:
        own = accounts[row.account] if row.account is not None else None
        on_line = tuple(sorted(line_tags.get(entry.pk, ())))
        peer = linked_peer(row, entry)
        if peer is not None and peer.account is not None:
            stats["linked_transfers"] += 1
            return QuickenLine(
                amount=entry.amount,
                category=None,
                transfer_account=accounts[peer.account].name,
                peer_date=peer.date,
                memo=entry.memo,
                tags=on_line,
            )
        if entry.transfer is not None:
            if own is not None and entry.transfer == own.name:
                # A transfer to the row's own account: the opening-balance
                # convention of older Quicken files and of QIF.
                return QuickenLine(
                    amount=entry.amount,
                    category=None,
                    transfer_account=own.name,
                    peer_date=None,
                    memo=entry.memo,
                    tags=on_line,
                )
            # Names an account (or a line) that holds no matching row: the
            # money moved in this register only.
            stats["unlinked_transfers"] += 1
        elif entry.tag is not None and tag_root(entry.tag) == _TRANSFER:
            # Categorized Transfer (or a category under it) with no link.
            stats["transfer_categories"] += 1
        return QuickenLine(
            amount=entry.amount,
            category=tag_path(entry.tag),
            transfer_account=None,
            peer_date=None,
            memo=entry.memo,
            tags=on_line,
        )

    transactions: dict[str, list[QuickenTransaction]] = {}
    for row in rows.values():
        assert row.account is not None  # rows without an account were left out
        account = accounts[row.account]
        payee_name, payee_internal = payees.get(row.payee or 0, (None, None))
        kind = row.kind
        lines: tuple[QuickenLine, ...] = ()
        if kind == "reminder":
            stats["reminders"] += 1
        elif kind == "investment" or account.investment:
            # Every row of an investment account is investment activity, its
            # cash rows included, exactly as a QIF !Type:Invst section is.
            kind = "investment"
            stats["investment_transactions"] += 1
        else:
            stats["transactions"] += 1
            lines = tuple(line_of(row, entry) for entry in row.entries)
            if lines and sum((line.amount for line in lines), Decimal(0)) != row.amount:
                stats["amount_mismatches"] += 1
            opening = payee_internal in _OPENING_PAYEES or row.datasource == _OPENING_DATASOURCE
            if opening and len(lines) <= 1 and not (lines and lines[0].transfer_account):
                kind = "opening"
        transactions.setdefault(account.name, []).append(
            QuickenTransaction(
                date=row.date,
                amount=row.amount,
                payee=payee_name,
                memo=row.memo,
                check_number=row.check_number,
                cleared=row.status in (1, 2),
                reconciled=row.status == 2,
                kind=kind,
                lines=lines,
            )
        )

    return QuickenFile(
        accounts=list(accounts.values()),
        transactions=transactions,
        category_kinds=category_kinds,
        tag_descriptions=tag_descriptions,
        stats=stats,
        notes={"tags_not_found"} if unknown else set(),
    )


# ---------------------------------------------------------------------------
# To the planner's parsed file
# ---------------------------------------------------------------------------


def to_qif_file(source: QuickenFile) -> core_qif.QifFile:
    """The file as the import planner reads it: the dataclasses a text export
    of the same Quicken file parses to, so every planner rule and every
    content hash is shared.

    * an opening balance is flagged ``opening``: booked as one, identified as
      the ordinary register row it is;
    * a row with one line takes its category or transfer from that line, a
      row with several is a split (and so is a row whose single transfer line
      does not carry the row's amount);
    * a reminder is flagged ``scheduled`` and an investment row
      ``investment``, which the planner skips and counts;
    * a linked transfer line carries the other side's date (``peer_date``),
      so the two sides join one transfer even when their dates differ;
    * the tags of a row with one line are the row's, those of a split its
      lines'.
    """
    result = core_qif.QifFile()
    result.accounts = [(a.name, a.suggested_type or UNKNOWN_TYPE) for a in source.accounts]
    result.investment_accounts = {a.name for a in source.accounts if a.investment}
    result.category_kinds = dict(source.category_kinds)
    result.tag_descriptions = dict(source.tag_descriptions)
    for name, rows in source.transactions.items():
        out: list[core_qif.QifTransaction] = []
        for row in rows:
            if row.kind in ("reminder", "investment"):
                out.append(
                    core_qif.QifTransaction(
                        date=row.date,
                        amount=row.amount,
                        payee=row.payee,
                        memo=row.memo,
                        category=None,
                        transfer_account=None,
                        cleared=row.cleared,
                        scheduled=row.kind == "reminder",
                        investment=row.kind == "investment",
                    )
                )
                continue
            category: str | None = None
            transfer: str | None = None
            peer_date: date_type | None = None
            splits: tuple[core_qif.QifSplit, ...] = ()
            tags: tuple[str, ...] = ()
            if row.kind == "opening":
                # Flagged below; an opening balance has no category.
                tags = row.lines[0].tags if row.lines else ()
            elif len(row.lines) == 1 and not (
                row.lines[0].transfer_account is not None and row.lines[0].amount != row.amount
            ):
                line = row.lines[0]
                category, transfer, peer_date = line.category, line.transfer_account, line.peer_date
                tags = line.tags
            elif row.lines:
                # Several lines: a split. Also one transfer line whose amount
                # is not the row's (a damaged row): the transfer is the
                # line's amount on both sides, so it stays one transfer, and
                # the planner books what the line leaves unexplained to the
                # uncategorized placeholder, keeping the register's total.
                splits = tuple(
                    core_qif.QifSplit(
                        category=line.category,
                        transfer_account=line.transfer_account,
                        amount=line.amount,
                        memo=line.memo,
                        peer_date=line.peer_date,
                        tags=line.tags,
                    )
                    for line in row.lines
                )
            out.append(
                core_qif.QifTransaction(
                    date=row.date,
                    amount=row.amount,
                    payee=row.payee,
                    memo=row.memo,
                    category=category,
                    transfer_account=transfer,
                    cleared=row.cleared,
                    splits=splits,
                    peer_date=peer_date,
                    opening=row.kind == "opening",
                    tags=tags,
                )
            )
        result.transactions[name] = out
    return result


# ---------------------------------------------------------------------------
# The archived form
# ---------------------------------------------------------------------------


def dump(source: QuickenFile) -> str:
    """The file as canonical JSON: what the import archives before it writes
    anything (raw-first). It holds what the reader took from the data file and
    nothing else, so the archive never carries the bank logins, account
    numbers or attachments a Quicken file also contains. Amounts are decimal
    strings; the same file always dumps to the same text."""

    def line(item: QuickenLine) -> dict[str, Any]:
        return {
            "amount": str(item.amount),
            "category": item.category,
            "transfer_account": item.transfer_account,
            "peer_date": item.peer_date.isoformat() if item.peer_date else None,
            "memo": item.memo,
            **({"tags": item.tags} if item.tags else {}),
        }

    def row(item: QuickenTransaction) -> dict[str, Any]:
        return {
            "date": item.date.isoformat(),
            "amount": str(item.amount),
            "payee": item.payee,
            "memo": item.memo,
            "check_number": item.check_number,
            "cleared": item.cleared,
            "reconciled": item.reconciled,
            "kind": item.kind,
            "lines": [line(entry) for entry in item.lines],
        }

    document = {
        "format": "quicken-mac",
        "version": 1,
        "model_version": source.model_version,
        "accounts": [
            {
                "name": a.name,
                "quicken_type": a.quicken_type,
                "closed": a.closed,
                "closed_on": a.closed_on.isoformat() if a.closed_on else None,
                "currency": a.currency,
            }
            for a in source.accounts
        ],
        "category_kinds": source.category_kinds,
        **({"tag_descriptions": source.tag_descriptions} if source.tag_descriptions else {}),
        "transactions": {
            name: [row(item) for item in rows] for name, rows in source.transactions.items()
        },
    }
    return json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
