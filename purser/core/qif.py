"""QIF parser (issue #8): the one-time migration path off Quicken.

QIF, not QXF (proprietary/undocumented). QIF has no stable ids and an
ambiguous date format; transfers are encoded as [Account Name] in the
category field — on BOTH sides, which naive importers double-count.

A category or a transfer may carry a class after a slash (``Food:Dining/Trip``,
``[Savings]/Trip``). Quicken calls it a tag today, and so does Purser (decision
520): :func:`parse_label`.
"""

import re
from dataclasses import dataclass, field
from datetime import date as date_type
from decimal import Decimal, InvalidOperation

from purser.core import ledger as core_ledger


class TooManyLines(Exception):
    """The file holds more lines than the caller's ``max_lines`` (issue
    #970): a row is one line, a split row one per split line. The parser
    stops at the first line past it, before reading the rest."""

    def __init__(self, max_lines: int) -> None:
        super().__init__(f"the file has more than {max_lines:,} lines")
        self.max_lines = max_lines


# The most accounts and categories one file may name (#975). A file account
# costs the preview about 6 KiB (its mapping, counts and sign diagnostic) and
# a category about 2 KiB, and a file could name one per row; real files name
# dozens of accounts and at most a few thousand categories, so these are
# constants, far above real use, not settings. An account is named by an
# !Account block, by holding rows, or as a transfer target ([Account]). A file
# may name as many tags as categories.
MAX_FILE_ACCOUNTS = 2_000
MAX_FILE_CATEGORIES = 20_000


class TooManyNames(Exception):
    """The file names more accounts, categories or tags than the caller allows
    (#975); the parser stops at the first name past the limit."""

    def __init__(self, what: str, limit: int) -> None:
        super().__init__(f"the file names more than {limit:,} {what}")
        self.what = what
        self.limit = limit


class NameCounter:
    """The distinct names a file uses, counted as they are read (#975)."""

    def __init__(self, what: str, limit: int | None) -> None:
        self.what, self.limit = what, limit
        self.seen: set[str] = set()

    def add(self, name: str | None) -> None:
        if name is None or name in self.seen:
            return
        self.seen.add(name)
        if self.limit is not None and len(self.seen) > self.limit:
            raise TooManyNames(self.what, self.limit)


class QifParseError(Exception):
    pass


@dataclass(frozen=True)
class QifSplit:
    """One split line of a QIF transaction (issue #274, decision 87): ``S``
    opens it (a category, or ``[Account]`` for a transfer line, or blank),
    ``E`` is its memo and ``$`` its amount, in the transaction's sign."""

    category: str | None
    transfer_account: str | None
    amount: Decimal
    memo: str | None
    # As QifTransaction.peer_date, for a transfer line.
    peer_date: date_type | None = None
    tags: tuple[str, ...] = ()  # the line's classes


@dataclass(frozen=True)
class QifTransaction:
    date: date_type
    amount: Decimal
    payee: str | None
    memo: str | None
    category: str | None  # 'Utilities:Electric' or None
    transfer_account: str | None  # '[Savings]' -> 'Savings'
    # Marked cleared or reconciled in the file — the row's own mark, False
    # when the file carries none (a CSV without a cleared column included).
    # The import planner reads an unmarked row as uncleared only when its file
    # account marks at least one row: an account with no marks at all carries
    # no clearing information (bank-generated exports never mark rows), so it
    # is treated as cleared. Only a mark promotes an earlier expected row
    # (DESIGN §7.2, decision 60).
    cleared: bool
    # A Quicken reminder (an upcoming scheduled bill/deposit the register shows
    # ahead of time), not history: the planner skips it as `skipped_scheduled`.
    scheduled: bool = False
    # A record from a ``!Type:Invst`` section (issue #274, decision 84): a
    # Buy/Sell/Div/XIn/... investment action, not a bank row. The planner skips
    # it as ``skipped_investment``; its amount is read leniently (0 when absent
    # or garbage) and it never carries a category or transfer.
    investment: bool = False
    # Split lines in file order (decision 87). When present, ``L`` is ignored
    # (``--Split--`` or the first line's category), so ``category`` and
    # ``transfer_account`` are None and the lines carry the categorization.
    splits: tuple[QifSplit, ...] = ()
    # The date the other side of this transfer carries in the file, when the
    # source links the two sides explicitly (a Quicken for Mac data file,
    # decision 168). The two rows of one transfer often differ by a few days;
    # the planner then books the transfer once, on the earlier date. None for
    # QIF and CSV, which name only the other account: both sides must then
    # carry one date to pair.
    peer_date: date_type | None = None
    # An opening balance the source names as one (a Quicken for Mac data
    # file): booked as an opening balance, identified as the ordinary row it
    # is. QIF spells an opening balance as a transfer to the row's own account
    # instead, and CSV has no way to.
    opening: bool = False
    # The names of the row's tags (decision 520): a QIF class, a Quicken data
    # file's tags. A split row has none of its own: its lines carry them.
    tags: tuple[str, ...] = ()


# QIF ``C`` values (case-insensitive): ``*``/``c`` cleared, ``X``/``R``
# reconciled. Blank or absent = uncleared (issue #249).
CLEARED_MARKS = frozenset({"*", "c", "x", "r"})


def is_cleared_mark(value: str) -> bool:
    """True when a cleared-status value marks the row cleared or reconciled."""
    return value.strip().lower() in CLEARED_MARKS


@dataclass
class QifFile:
    accounts: list[tuple[str, str]] = field(default_factory=list)  # (name, qif type)
    transactions: dict[str, list[QifTransaction]] = field(default_factory=dict)
    # File accounts that are investment accounts (issue #274): those owning a
    # ``!Type:Invst`` section, and those an ``!Account`` block declares with an
    # investment type. The planner leaves one out when the request doesn't map it.
    investment_accounts: set[str] = field(default_factory=set)
    # The type the file gives a category, ``income`` or ``expense``: a QIF
    # ``!Type:Cat`` list marks each ``I`` or ``E``, a Quicken data file tags
    # each. The planner roots an unmapped category by it (#821).
    category_kinds: dict[str, str] = field(default_factory=dict)
    # The description the file gives a tag: a QIF ``!Type:Class`` list, a
    # Quicken data file. Most of them are on no row.
    tag_descriptions: dict[str, str] = field(default_factory=dict)


_TYPE_MAP = {
    "Bank": "checking",
    "CCard": "credit_card",
    "Cash": "cash",
    "Oth A": "checking",
    "Oth L": "loan",
    # Investment account types (issue #274): shown as brokerage in the preview.
    "Invst": "brokerage",
    "Port": "brokerage",
    "401(k)/403(b)": "brokerage",
    "Mutual": "brokerage",
}

# QIF account types whose register is investment actions, not bank rows.
INVESTMENT_TYPES = frozenset({"invst", "port", "401(k)/403(b)", "mutual"})

DEFAULT_ACCOUNT = "__default__"


def parse_category_label(label: str) -> tuple[str | None, str | None]:
    """Split a Quicken category/transfer label into ``(category, transfer)``.

    ``[Account]`` bracket notation is a transfer to that account; any other
    non-empty text is a plain category; empty is neither. Shared by the QIF and
    CSV parsers so both inherit the exact same transfer semantics (issue #138).
    A class is QIF's alone (:func:`parse_label`).
    """
    label = label.strip()
    if label.startswith("[") and label.endswith("]"):
        return None, label[1:-1]
    if label:
        return label, None
    return None, None


# The longest tag name a file may give, for the Quicken reader too. The name is
# unique in the database, whose index takes at most 2,704 bytes an entry: 500
# characters fit in every script.
MAX_TAG_NAME = 500

# A transfer with a class: the slash after the closing bracket. One inside the
# brackets belongs to the account's name.
_TRANSFER_CLASS = re.compile(r"(\[.*?\])\s*/(.*)", re.DOTALL)


def parse_label(label: str) -> tuple[str | None, str | None, tuple[str, ...]]:
    """A QIF ``L`` or ``S`` value as ``(category, transfer, tags)``. What
    follows the first slash is the class: ``Food:Dining/Trip``,
    ``[Savings]/Trip``, or ``/Trip`` on a line without a category.

    A colon in a class separates two tags (``/Trip:Work``). That is inferred:
    the format's descriptions give one class, and Quicken's help writes
    ``tag1:tag2`` for its CSV import only. Older Quicken had subclasses, so
    the second name can be one (``/Elm St:Repairs``); Purser's tags have no
    levels, and it becomes a tag of its own. A repeated name counts once, its
    case aside. A name over :data:`MAX_TAG_NAME` refuses the file."""
    label = label.strip()
    if label.startswith("["):
        found = _TRANSFER_CLASS.fullmatch(label)
        label, classes = found.groups() if found else (label, "")
    else:
        label, _, classes = label.partition("/")
    names: dict[str, str] = {}
    for name in classes.split(":") if classes else ():
        # PostgreSQL's text holds no NUL.
        if name := " ".join(name.replace("\0", "").split()):
            if len(name) > MAX_TAG_NAME:
                raise QifParseError(
                    f"a tag's name is longer than {MAX_TAG_NAME:,} characters ({name[:40]}...)"
                )
            names.setdefault(name.lower(), name)
    return (*parse_category_label(label), tuple(names.values()))


class DateOutOfRange(QifParseError):
    """A date that parses but is outside the ledger's (``core.ledger``)."""


def parse_date(raw: str, *, date_format: str = "mdy") -> date_type:
    """Quicken dates: 1/15/04, 01/15/2004, 1/15'04 (apostrophe = 2000s),
    with mdy vs dmy ambiguity resolved by caller preference."""
    cleaned = raw.strip().replace("'", "/")
    for sep in ("/", "-", "."):
        if sep in cleaned:
            parts = [p.strip() for p in cleaned.split(sep) if p.strip()]
            break
    else:
        raise QifParseError(f"unparseable QIF date: {raw!r}")
    if len(parts) != 3:
        raise QifParseError(f"unparseable QIF date: {raw!r}")
    try:
        a, b, year_raw = (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError as exc:
        raise QifParseError(f"unparseable QIF date: {raw!r}") from exc
    year = year_raw if year_raw > 99 else (2000 + year_raw if year_raw < 70 else 1900 + year_raw)
    month, day = (a, b) if date_format == "mdy" else (b, a)
    if month > 12 and day <= 12:
        month, day = day, month  # the file disagrees with the stated format
    try:
        parsed = date_type(year, month, day)
    except ValueError as exc:
        raise QifParseError(f"invalid QIF date: {raw!r}") from exc
    if not core_ledger.date_in_range(parsed):
        raise DateOutOfRange(
            f"QIF date {raw!r} is outside {core_ledger.EARLIEST_DATE.year} to "
            f"{core_ledger.LATEST_DATE.year}"
        )
    return parsed


def _line_of(content: str, offset: int) -> int:
    """The 1-based line number of ``offset`` in ``content``: computed only
    when a refusal names it."""
    return content.count("\n", 0, offset) + 1


def _parse_amount(raw: str) -> Decimal:
    """Decimal only; an infinity or a NaN is refused as garbage is (#1401),
    as the CSV imports refuse it, never left to fail later."""
    try:
        value = Decimal(raw.replace(",", "").replace("$", "").strip())
    except InvalidOperation as exc:
        raise QifParseError(f"invalid QIF amount: {raw!r}") from exc
    if not value.is_finite():
        raise QifParseError(f"invalid QIF amount: {raw!r}")
    return value


def _lenient_amount(record: dict[str, str]) -> Decimal:
    """An investment record's ``T``/``U`` amount, or 0 when it has none or it
    doesn't parse (ShrsIn/ShrsOut carry no amount). The planner never imports
    these rows, so the value is informational only."""
    for code in ("T", "U"):
        raw = record.get(code)
        if raw is None:
            continue
        try:
            value = Decimal(raw.replace(",", "").replace("$", "").strip())
        except InvalidOperation:
            continue
        if value.is_finite():
            return value
    return Decimal(0)


# A line as str.splitlines delimits it: everything up to the next boundary.
_LINES = re.compile("[^\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]*")


def parse(
    content: str,
    *,
    date_format: str = "mdy",
    max_lines: int | None = None,
    max_accounts: int | None = None,
    max_categories: int | None = None,
) -> QifFile:
    """Parse a full QIF export (single- or multi-account). With ``max_lines``,
    raise :class:`TooManyLines` at the first line past it (#970): a record
    counts one line, or one per split line when it has them, each counted
    as it is read. With ``max_accounts`` or ``max_categories``, raise
    :class:`TooManyNames` at the first account or category past it (#975);
    a file may name as many tags as categories."""
    result = QifFile()
    accounts_named = NameCounter("accounts", max_accounts)
    categories_named = NameCounter("categories", max_categories)
    tags_named = NameCounter("tags", max_categories)
    lines_read = 0
    # The account names result.accounts holds, for a membership test that
    # does not rebuild a dict of every account per block (#970: 80,000
    # !Account blocks took 160 s).
    known_accounts: set[str] = set()

    def count_line() -> None:
        nonlocal lines_read
        lines_read += 1
        if max_lines is not None and lines_read > max_lines:
            raise TooManyLines(max_lines)

    current_account = DEFAULT_ACCOUNT
    in_account_block = False
    in_transactions = False
    in_investment = False  # inside a !Type:Invst section (issue #274)
    in_categories = False  # inside a !Type:Cat list (#821)
    category: dict[str, str] = {}
    in_classes = False  # inside a !Type:Class list, or the same list as !Type:Tag
    tag: dict[str, str] = {}
    pending_account_name: str | None = None
    pending_account_type = "checking"
    pending_investment = False
    record: dict[str, str] = {}
    date_offset = 0  # where the current record's D line starts, to name it
    # Split lines of the current record, in order: S opens one, E/$ attach
    # to the open one (a repeated E or $ opens a blank-category line).
    split_lines: list[dict[str, str]] = []

    def add_split_field(code: str, value: str) -> None:
        if code == "S" or not split_lines or code in split_lines[-1]:
            count_line()
            split_lines.append({} if code != "S" else {"S": value})
            if code == "S":
                return
        split_lines[-1][code] = value

    def build_splits() -> tuple[QifSplit, ...]:
        out = []
        for line in split_lines:
            category, transfer, tags = parse_label(line.get("S", ""))
            raw = line.get("$", "").strip()
            out.append(
                QifSplit(
                    category=category,
                    transfer_account=transfer,
                    amount=_parse_amount(raw) if raw else Decimal(0),
                    memo=line.get("E", "").strip() or None,
                    tags=tags,
                )
            )
        return tuple(out)

    def flush_record() -> None:
        nonlocal record
        if not record:
            split_lines.clear()
            return
        if in_investment:
            # Every dated investment record is kept, flagged, so the planner
            # can count it; it never raises on a missing or odd amount.
            if "D" in record:
                try:
                    when = parse_date(record["D"], date_format=date_format)
                except QifParseError:
                    when = date_type.min  # counted, never imported or dated
                accounts_named.add(current_account)
                result.transactions.setdefault(current_account, []).append(
                    QifTransaction(
                        date=when,
                        amount=_lenient_amount(record),
                        payee=record.get("P", "").strip() or None,
                        memo=record.get("M", "").strip() or None,
                        category=None,
                        transfer_account=None,
                        cleared=is_cleared_mark(record.get("C", "")),
                        investment=True,
                    )
                )
            record = {}
            split_lines.clear()
            return
        if "D" not in record or ("T" not in record and "U" not in record):
            record = {}
            split_lines.clear()
            return
        try:
            splits = build_splits()
            # With split lines, L is only a summary (--Split--, or in some
            # exporters the first line's category): the lines categorize the row.
            category, transfer, tags = (
                (None, None, ()) if splits else parse_label(record.get("L", ""))
            )
            amount = _parse_amount(record.get("T") or record["U"])
            when = parse_date(record["D"], date_format=date_format)
        except QifParseError as exc:
            # Name the row (#1013, #1401): the line of its date in the file.
            raise QifParseError(f"line {_line_of(content, date_offset)}: {exc}") from None
        split_lines.clear()
        txn = QifTransaction(
            date=when,
            amount=amount,
            payee=record.get("P", "").strip() or None,
            memo=record.get("M", "").strip() or None,
            category=category,
            transfer_account=transfer,
            cleared=is_cleared_mark(record.get("C", "")),
            splits=splits,
            tags=tags,
        )
        accounts_named.add(current_account)
        accounts_named.add(transfer)
        categories_named.add(category)
        for line in splits:
            accounts_named.add(line.transfer_account)
            categories_named.add(line.category)
            for name in line.tags:
                tags_named.add(name)
        for name in tags:
            tags_named.add(name)
        result.transactions.setdefault(current_account, []).append(txn)
        record = {}

    # One line at a time, split where str.splitlines splits (#970: the list
    # of every line of a 30 MB body held hundreds of MiB before the first
    # line was read); the empty strings between \r and \n are skipped with
    # the empty lines.
    for match in _LINES.finditer(content):
        line = match.group()
        if not line:
            continue
        if line.startswith("!"):
            header = line[1:].strip()
            if header.lower() == "account":
                flush_record()
                in_categories = in_classes = False
                in_account_block = True
                in_transactions = False
                in_investment = False
                pending_account_name = None
                pending_account_type = "checking"
                pending_investment = False
            elif header.lower().startswith("type:"):
                flush_record()
                type_name = header.split(":", 1)[1]
                in_categories = type_name.strip() == "Cat"
                category = {}
                in_classes = type_name.strip() in ("Class", "Tag")
                tag = {}
                if type_name in ("Cat", "Class", "Tag", "Memorized", "Prices", "Security"):
                    in_transactions = False
                    in_account_block = False
                    in_investment = False
                else:
                    in_transactions = True
                    in_account_block = False
                    in_investment = type_name.strip().lower() == "invst"
                    if in_investment:
                        result.investment_accounts.add(current_account)
                    if current_account == DEFAULT_ACCOUNT and not result.accounts:
                        fallback = "brokerage" if in_investment else "checking"
                        known_accounts.add(DEFAULT_ACCOUNT)
                        result.accounts.append(
                            (DEFAULT_ACCOUNT, _TYPE_MAP.get(type_name, fallback))
                        )
            elif header.lower() == "clear:autoswitch" or header.lower() == "option:autoswitch":
                pass
            continue
        if in_account_block:
            code, value = line[0], line[1:]
            if code == "N":
                pending_account_name = value.strip()
            elif code == "T":
                pending_account_type = _TYPE_MAP.get(value.strip(), "checking")
                pending_investment = value.strip().lower() in INVESTMENT_TYPES
            elif code == "^" and pending_account_name:
                current_account = pending_account_name
                accounts_named.add(pending_account_name)
                if pending_account_name not in known_accounts:
                    known_accounts.add(pending_account_name)
                    result.accounts.append((pending_account_name, pending_account_type))
                if pending_investment:
                    result.investment_accounts.add(pending_account_name)
                pending_investment = False
            continue
        if in_categories:
            # A category list record: N names it, I or E gives its type.
            code, value = line[0], line[1:]
            if code == "^":
                name = category.get("N", "").strip()
                if name and category.get("kind"):
                    categories_named.add(name)
                    result.category_kinds[name] = category["kind"]
                category = {}
            elif code == "N":
                category["N"] = value
            elif code in ("I", "E"):
                category["kind"] = "income" if code == "I" else "expense"
            continue
        if in_classes:
            # A class list record: N names it, D describes it.
            code, value = line[0], line[1:].replace("\0", "").strip()
            if code != "^":
                tag[code] = value
                continue
            name = " ".join(tag.get("N", "").split())
            if name and tag.get("D"):
                tags_named.add(name)
                result.tag_descriptions[name] = tag["D"]
            tag = {}
            continue
        if in_transactions:
            code, value = line[0], line[1:]
            if code == "^":
                if record and not split_lines:
                    count_line()  # a split row was counted line by line
                flush_record()
            elif code in ("S", "E", "$"):
                add_split_field(code, value)
            else:
                record[code] = value
                if code == "D":
                    date_offset = match.start()
    flush_record()
    if not result.transactions and not any(
        line.lstrip().startswith("!") for line in content.splitlines()
    ):
        # Every QIF export opens with a !Type / !Account / !Option header. A
        # file with neither a header nor a record is not QIF (a CSV, a bank
        # PDF's text, the wrong file): say so rather than preview "nothing".
        raise QifParseError(
            "not a QIF file: no !Type, !Account or !Option header and no transactions"
        )
    return result
