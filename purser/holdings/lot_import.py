"""A broker's lot CSV imported as a lot capture (issue #625, decision 367).

The file (``core.lot_csv``) becomes the capture an agent would send, open
rows as ``lots`` and rows with a sale date as ``closed``, for one account,
and runs through ``captures.preview`` / ``commit`` unchanged: the same plan,
conflicts, ``plan_hash`` and application. What differs:

- The retry key is the account, the SHA-256 of the file's text (with no
  byte-order mark and ``\n`` line ends), the mapping (columns,
  date format, symbol), the completeness and the basis policy. The as-of
  day and the upload time are left out, so the same file imported again on
  any day is a retry: the first answer (its as-of day too), and no new row
  of any kind. A commit that skipped a symbol for its conflicts stores the
  whole request's hash instead, so the same file plans again later.
- ``captured_at`` is the upload's time (the capture's freshness).
- The commit archives the file itself raw-first (``raw_fetches`` source
  ``lot_csv``), not the canonical request.
"""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy.orm import Session

from purser import clock
from purser import ledger as ledger_service
from purser.core import lot_csv
from purser.holdings import captures
from purser.ledger import LedgerError
from purser.models import ApiToken

RAW_SOURCE = "lot_csv"


class LotFileError(LedgerError):
    """The file cannot be read (``lot_csv.LotCsvError``). ``code`` says what
    the person does next: ``date_order_unknown`` (pick the date order),
    ``columns_not_found`` (map ``missing`` among the file's ``headers``;
    ``detected`` the fields found) or ``unreadable_file`` (the cell at
    ``row`` and ``column``, when there is one)."""

    def __init__(self, exc: lot_csv.LotCsvError):
        super().__init__(str(exc))
        self.row = exc.row
        self.column = exc.column
        self.missing = exc.missing
        self.headers = exc.headers
        self.detected = exc.detected
        self.code = (
            "date_order_unknown"
            if isinstance(exc, lot_csv.DateOrderUnknown)
            else "columns_not_found"
            if exc.headers
            else "unreadable_file"
        )


@dataclass(frozen=True)
class ImportIn:
    account: str
    content: str
    column_map: dict[str, str] | None = None
    date_format: str | None = None  # None: read from the file
    symbol: str | None = None
    as_of: date | None = None
    completeness: str | None = None  # default: complete with open rows, else partial
    basis_policy: str = captures.KEEP


def _capture(data: ImportIn, account_id: str, now: datetime) -> captures.LotCaptureIn:
    try:
        lines = lot_csv.parse(
            data.content,
            column_map=data.column_map,
            symbol=data.symbol,
            date_format=data.date_format,
        )
    except lot_csv.LotCsvError as exc:
        raise LotFileError(exc) from exc
    by_symbol: dict[str, tuple[list[captures.LotIn], list[captures.ClosedIn]]] = {}
    slots = Counter(
        (line.symbol, line.acquired_on, line.plan)
        for line in lines
        if line.sold_on is None and not line.external_ref
    )
    for line in lines:
        open_rows, closed = by_symbol.setdefault(line.symbol, ([], []))
        if line.sold_on is None:
            open_rows.append(
                captures.LotIn(
                    acquired_on=line.acquired_on,
                    quantity=line.quantity,
                    external_ref=line.external_ref,
                    plan=line.plan,
                    basis_per_share=line.basis_per_share,
                    cost_basis=line.cost_basis,
                    acquisition=line.acquisition or "unknown",
                    # Reference-less lots sharing a day and plan, numbered in
                    # the file's order (stable between exports of it); a lot
                    # alone on its day sends none, as an agent would.
                    ordinal=None
                    if line.external_ref or slots[(line.symbol, line.acquired_on, line.plan)] == 1
                    else 1
                    + sum(
                        1
                        for r in open_rows
                        if r.external_ref is None
                        and r.acquired_on == line.acquired_on
                        and r.plan == line.plan
                    ),
                )
            )
        else:
            closed.append(
                captures.ClosedIn(
                    acquired_on=line.acquired_on,
                    sold_on=line.sold_on,
                    quantity=line.quantity,
                    proceeds=line.proceeds,
                    cost_basis=line.cost_basis,
                    basis_per_share=line.basis_per_share,
                    external_ref=line.external_ref,
                    plan=line.plan,
                    term=line.term,
                    wash_sale_adjustment=line.wash_sale_adjustment,
                    occurrence=1
                    + sum(
                        1
                        for r in closed
                        if r.acquired_on == line.acquired_on
                        and r.sold_on == line.sold_on
                        and r.quantity == line.quantity
                    ),
                )
            )
    if len(by_symbol) > captures.MAX_SYMBOLS or len(lines) > captures.MAX_ROWS:
        raise LedgerError(
            f"the file holds {len(by_symbol)} symbols and {len(lines)} rows; an import takes "
            f"at most {captures.MAX_SYMBOLS} symbols and {captures.MAX_ROWS} rows: split the "
            "file by symbol and import each part"
        )
    has_open = any(o for o, _c in by_symbol.values())
    completeness = data.completeness or (captures.COMPLETE if has_open else captures.PARTIAL)
    return captures.LotCaptureIn(
        account=account_id,
        as_of=data.as_of or clock.ledger_today(),
        captured_at=now,
        completeness=completeness,
        positions=tuple(
            captures.SymbolIn(symbol=symbol, lots=tuple(o), closed=tuple(c))
            for symbol, (o, c) in sorted(by_symbol.items())
        ),
        source_note="lot CSV import",
        basis_policy=data.basis_policy,
    )


def _normalized(content: str) -> str:
    """The file's text as the retry key reads it: the same download saved
    again with a byte-order mark or Windows line ends is the same file."""
    return content.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _key(data: ImportIn, account_id: str, completeness: str) -> str:
    """The retry key (decision 367): no as-of, no upload time."""
    return json.dumps(
        {
            "kind": "lot_csv",
            "account_id": account_id,
            "file": hashlib.sha256(_normalized(data.content).encode()).hexdigest(),
            "column_map": data.column_map or {},
            "date_format": data.date_format,
            "symbol": data.symbol.strip().upper() if data.symbol else None,
            "completeness": completeness,
            "basis_policy": data.basis_policy,
        },
        sort_keys=True,
    )


def _prepare(
    session: Session, data: ImportIn, now: datetime | None
) -> tuple[captures.LotCaptureIn, str]:
    account = ledger_service.resolve_account(session, data.account)
    capture = _capture(data, str(account.id), now or datetime.now(UTC))
    return capture, _key(data, str(account.id), capture.completeness)


def preview(session: Session, data: ImportIn, *, now: datetime | None = None) -> captures.Preview:
    """The capture the file makes, planned; writes nothing."""
    capture, key = _prepare(session, data, now)
    return captures.preview(session, capture, now=now, request_key=key)


def commit(
    session: Session,
    data: ImportIn,
    *,
    expect_hash: str,
    skip_conflicts: bool = False,
    token: ApiToken | None,
    now: datetime | None = None,
) -> captures.Applied:
    """Apply the file's capture, archiving the file raw-first."""
    capture, key = _prepare(session, data, now)
    return captures.commit(
        session,
        capture,
        expect_hash=expect_hash,
        skip_conflicts=skip_conflicts,
        token=token,
        now=now,
        request_key=key,
        raw=(RAW_SOURCE, data.content),
    )
