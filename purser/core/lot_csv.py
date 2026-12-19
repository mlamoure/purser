"""A broker's lot CSV, parsed (issue #625, decision 367). Pure and
mypy-strict: an in-memory string in, rows out, no I/O.

One file is one account's lots: open lots (shares still held, with their
acquisition date and cost) and closed lots (a row with a sale date: shares
sold, or gone with no sale when it has no proceeds). The columns are found
by generic header names (``HEADERS``: no broker's layout is built in), with
the caller's ``column_map`` (field -> header) laid over them for the fields
it names. A file with no symbol
column (an export of one holding) takes ``symbol`` for every row. Columns
Purser works out itself (market value, gain) are ignored.

Amounts read as decimals (a currency sign such as $, €, £ or ¥, or an ISO
code before or after; separators; accounting negatives); dates as
``YYYY-MM-DD``, ``DD-Mon-YYYY`` or the slashed forms in the ``date_format``
order (``mdy`` or ``dmy``), read from the file when not sent. A cell that cannot be read is a
``LotCsvError`` naming the row (1 is the first after the header) and the
column, including a row with no acquisition date (a "Various" lot): Purser
does not invent one.
"""

import csv
import io
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from purser.core.csv_import import CsvParseError, _parse_amount, _parse_date
from purser.core.holdings import normalize_symbol

FIELDS = (
    "symbol",
    "acquired_on",
    "quantity",
    "cost_basis",
    "basis_per_share",
    "sold_on",
    "proceeds",
    "term",
    "wash_sale_adjustment",
    "external_ref",
    "plan",
    "acquisition",
)
REQUIRED = ("acquired_on", "quantity")

# Generic header names per field, compared lower-cased with punctuation and
# spaces dropped. Never a broker's own layout. Left out on purpose, so they
# need a column_map: "Price Per Share" (on an unrealized file it is usually
# today's price, not the cost) and "Source" (it would become the plan, part
# of a lot's identity). Each field's names go from the most specific: of two
# columns for one field the earlier name is read ("Adjusted Cost Basis" over
# "Cost Basis").
HEADERS: dict[str, tuple[str, ...]] = {
    "symbol": ("tickersymbol", "symbol", "ticker"),
    "acquired_on": ("dateacquired", "acquireddate", "acquisitiondate", "opendate", "acquired"),
    "quantity": ("quantity", "shares", "units", "qty"),
    "cost_basis": ("adjustedcostbasis", "totalcostbasis", "costbasis", "totalcost", "cost"),
    "basis_per_share": ("costbasispershare", "costpershare", "unitcost"),
    "sold_on": ("datesold", "solddate", "saledate", "closedate", "sold"),
    "proceeds": ("netproceeds", "totalproceeds", "proceeds"),
    "term": ("shortlongterm", "holdingperiod", "shortlong", "term"),
    "wash_sale_adjustment": ("washsalelossdisallowed", "washsaleadjustment", "washsale"),
    "external_ref": ("lotid", "lotnumber", "lotreference", "reference"),
    "plan": ("plantype", "plan"),
    "acquisition": ("acquisitiontype", "acquisition"),
}


class LotCsvError(ValueError):
    """A file Purser cannot read: ``row`` (1 is the first after the header,
    None for the file) and ``column`` name where. When columns were not
    found, ``missing`` names the fields and ``headers`` the file's own
    columns and ``detected`` the fields that were found (field -> header),
    so the caller can map the rest."""

    def __init__(
        self,
        message: str,
        *,
        row: int | None = None,
        column: str | None = None,
        missing: tuple[str, ...] = (),
        headers: tuple[str, ...] = (),
        detected: dict[str, str] | None = None,
    ):
        self.missing = missing
        self.headers = headers
        self.detected = detected or {}
        where = ""
        if row is not None:
            where = f"row {row}"
            if column is not None:
                where += f", column {column!r}"
            where += ": "
        super().__init__(where + message)
        self.row = row
        self.column = column


@dataclass(frozen=True)
class LotLine:
    """One row: an open lot, or a closed one when ``sold_on`` is set."""

    row: int
    symbol: str
    acquired_on: date
    quantity: Decimal
    cost_basis: Decimal | None = None
    basis_per_share: Decimal | None = None
    sold_on: date | None = None
    proceeds: Decimal | None = None
    term: str | None = None
    wash_sale_adjustment: Decimal | None = None
    external_ref: str | None = None
    plan: str | None = None
    acquisition: str | None = None


def _key(header: str) -> str:
    return "".join(ch for ch in header.lower() if ch.isalnum())


class DateOrderUnknown(LotCsvError):
    """The file's slashed dates do not say whether the day or the month
    comes first: the caller picks ``date_format``."""


def columns(
    headers: list[str], column_map: dict[str, str] | None, symbol: str | None
) -> dict[str, int]:
    """Each field's column index: found by ``HEADERS``, with ``column_map``
    (field -> header, matched exactly after stripping) laid over it, the map
    winning for the fields it names. A field whose name two columns share,
    and a map naming a column the file lacks, are columns not found."""
    stripped = [h.strip() for h in headers]
    named = dict(column_map or {})
    for field in named:
        if field not in FIELDS:
            raise LotCsvError(f"column_map names an unknown field {field!r}")
    found: dict[str, int] = {}
    unsettled: dict[str, tuple[str, int]] = {}  # field -> (header, columns of that name)
    keys = [_key(h) for h in headers]
    for field, names in HEADERS.items():
        if field in named:
            continue
        for name in names:
            matches = [i for i, k in enumerate(keys) if k == name]
            if len(matches) > 1:
                unsettled[field] = (stripped[matches[0]], len(matches))
                break
            if matches:
                found[field] = matches[0]
                break

    def detected() -> dict[str, str]:
        return {field: stripped[i] for field, i in found.items()}

    for field, header in named.items():
        if header.strip() not in stripped:
            raise LotCsvError(
                f"there is no column {header!r} in the file",
                missing=(field,),
                headers=tuple(stripped),
                detected=detected(),
            )
    if unsettled:
        raise LotCsvError(
            "; ".join(
                f"{count} columns are named {header!r}: choose the one for {field}"
                for field, (header, count) in unsettled.items()
            ),
            missing=tuple(unsettled),
            headers=tuple(stripped),
            detected=detected(),
        )
    for field, header in named.items():
        found[field] = stripped.index(header.strip())
    missing = [f for f in REQUIRED if f not in found]
    if "symbol" not in found and not symbol:
        missing.insert(0, "symbol")
    if missing:
        raise LotCsvError(
            f"no column found for {', '.join(missing)}; the file's columns are "
            f"{', '.join(repr(h) for h in stripped)}",
            missing=tuple(missing),
            headers=tuple(stripped),
            detected=detected(),
        )
    return found


# A currency's sign or ISO code beside an amount ("€480.00", "480.00 EUR").
_CURRENCY_SIGNS = str.maketrans("", "", "€£¥")
_CURRENCY_CODE = re.compile(r"^[A-Z]{3}\s*|\s*[A-Z]{3}$")


def _optional(text: str, row: int, column: str) -> Decimal | None:
    if not text.strip() or text.strip() in ("-", "--"):
        return None
    try:
        return _parse_amount(_CURRENCY_CODE.sub("", text.strip()).translate(_CURRENCY_SIGNS))
    except CsvParseError as exc:
        raise LotCsvError(str(exc), row=row, column=column) from exc


def _term(text: str, row: int, column: str) -> str | None:
    value = text.strip().lower()
    if not value:
        return None
    if value.startswith("short"):
        return "short"
    if value.startswith("long"):
        return "long"
    raise LotCsvError(f"term {text!r} is neither short nor long", row=row, column=column)


_NUMERIC_DATE = re.compile(r"^(\d{1,2})[/.'-](\d{1,2})[/.'-]\d{2,4}$")


_MONTH_NAMED = re.compile(r"^(\d{1,2})[- ]([A-Za-z]{3})[- ](\d{4})$")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _month_named(text: str) -> str:
    """``DD-Mon-YYYY`` (``04-Mar-2021``) as ``YYYY-MM-DD``; any other text
    as it is. An unknown month name is left for the date reader to refuse."""
    match = _MONTH_NAMED.match(text)
    if match is None or match.group(2).lower() not in _MONTHS:
        return text
    month = _MONTHS.index(match.group(2).lower()) + 1
    return f"{match.group(3)}-{month:02d}-{int(match.group(1)):02d}"


def date_format_of(texts: list[str]) -> str:
    """The order of a file's numeric dates when the caller sends none: a
    first part above 12 is a day (``dmy``), a second part above 12 a day
    (``mdy``). A file whose numeric dates settle neither (or both) is asked
    for ``date_format``; a file with none reads as ``mdy``, which no
    ``YYYY-MM-DD`` date depends on."""
    found: set[str] = set()
    ambiguous = False
    for text in texts:
        match = _NUMERIC_DATE.match(text.strip())
        if match is None:
            continue
        first, second = int(match.group(1)), int(match.group(2))
        if first > 12:
            found.add("dmy")
        elif second > 12:
            found.add("mdy")
        else:
            ambiguous = True
    if len(found) == 1:
        return found.pop()
    if found or ambiguous:
        raise DateOrderUnknown(
            "the file's dates do not say whether the day or the month comes first: "
            "pick the date order (date_format mdy or dmy)"
        )
    return "mdy"


def parse(
    content: str,
    *,
    column_map: dict[str, str] | None = None,
    symbol: str | None = None,
    date_format: str | None = None,
) -> list[LotLine]:
    """Every row of the file, read. A blank line is skipped. With no
    ``date_format`` the order of slashed dates is read from the file
    (``date_format_of``)."""
    reader = csv.reader(io.StringIO(content.lstrip("﻿")))
    rows = [r for r in reader if any(cell.strip() for cell in r)]
    if not rows:
        raise LotCsvError("the file is empty")
    headers, body = rows[0], rows[1:]
    index = columns(headers, column_map, symbol)
    names = {field: headers[i].strip() for field, i in index.items()}

    def cell(r: list[str], field: str) -> str:
        i = index.get(field)
        return r[i] if i is not None and i < len(r) else ""

    if date_format is None:
        date_format = date_format_of(
            [cell(r, field) for r in body for field in ("acquired_on", "sold_on")]
        )

    out: list[LotLine] = []
    for n, r in enumerate(body, start=1):

        def read_date(field: str, r: list[str] = r, n: int = n) -> date | None:
            text = cell(r, field).strip()
            if not text:
                return None
            try:
                return _parse_date(_month_named(text), date_format)
            except CsvParseError as exc:
                raise LotCsvError(str(exc), row=n, column=names[field]) from exc

        acquired = read_date("acquired_on")
        if acquired is None:
            raise LotCsvError(
                "no acquisition date (a lot with several dates cannot be loaded as one lot)",
                row=n,
                column=names["acquired_on"],
            )
        quantity = _optional(cell(r, "quantity"), n, names["quantity"])
        if quantity is None:
            raise LotCsvError("no quantity", row=n, column=names["quantity"])
        held = cell(r, "symbol").strip() or (symbol or "")
        if not held:
            raise LotCsvError("no symbol", row=n, column=names.get("symbol"))
        try:
            held = normalize_symbol(held)
        except ValueError as exc:
            raise LotCsvError(str(exc), row=n, column=names.get("symbol")) from exc
        sold = read_date("sold_on") if "sold_on" in index else None
        out.append(
            LotLine(
                row=n,
                symbol=held,
                acquired_on=acquired,
                quantity=abs(quantity),  # some reports show sold shares as negative
                cost_basis=_abs(_optional(cell(r, "cost_basis"), n, names.get("cost_basis", ""))),
                basis_per_share=_abs(
                    _optional(cell(r, "basis_per_share"), n, names.get("basis_per_share", ""))
                ),
                sold_on=sold,
                proceeds=_optional(cell(r, "proceeds"), n, names.get("proceeds", "")),
                term=_term(cell(r, "term"), n, names.get("term", "")),
                wash_sale_adjustment=_optional(
                    cell(r, "wash_sale_adjustment"), n, names.get("wash_sale_adjustment", "")
                ),
                external_ref=cell(r, "external_ref").strip() or None,
                plan=cell(r, "plan").strip() or None,
                acquisition=cell(r, "acquisition").strip() or None,
            )
        )
    if not out:
        raise LotCsvError("the file has a header and no rows")
    return out


def _abs(value: Decimal | None) -> Decimal | None:
    return abs(value) if value is not None else None
