"""Bulk lot captures: a broker's lot list as of a day, previewed against the
book and committed under the plan hash the preview returned (DESIGN section
8, issue #393, decision 107).

- ``preview`` writes nothing. It returns the plan per symbol (changes and
  conflicts, from ``core.lots.plan_capture``) and ``plan_hash``: a keyed hash
  of the request, the plan and a digest of the state the plan was computed
  from. Any write to those positions in between changes it.
- ``commit`` takes the account lock (the lock order every holdings writer
  uses), computes the preview again and refuses (``PreviewStale``) when its
  hash is not the one the caller passed; refuses (``CaptureConflicts``) a
  plan with conflicts unless ``skip_conflicts`` (then a symbol with any
  conflict is left out whole); archives the verbatim request in
  ``raw_fetches`` (raw-first); records the capture; then applies.
- The exact request again (same keyed ``request_hash``: same as-of,
  captured-at, source note and rows) is a retry: nothing is written, and the
  first commit's capture is returned, also to a writer that waited on the
  lock behind it. The same economic content observed again (a new
  captured-at or as-of) is a repeat observation: a new capture row records
  the freshness (``repeat_of``), and the plan, being empty, changes nothing.
"""

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from purser import audit, clock, crypto, events
from purser import ledger as ledger_service
from purser.core import holdings as core
from purser.core import lots as core_lots
from purser.decimals import plain
from purser.holdings import held, lotbook, projection
from purser.holdings import service as holdings
from purser.ledger import LedgerError
from purser.models import (
    Account,
    ApiToken,
    HoldingsCapture,
    Lot,
    LotDisposition,
    Position,
    RawFetch,
)

COMPLETE = "complete"
PARTIAL = "partial"
COMPLETENESS = (COMPLETE, PARTIAL)
KEEP = "keep"
REPLACE = "replace"
BASIS_POLICIES = (KEEP, REPLACE)
# Measured by tests/test_lot_capture_benchmark.py (decision 367): a broker's
# CSV of twenty funds over ten years of reinvestments fits.
MAX_ROWS = 10_000
MAX_SYMBOLS = 200
CLOCK_SKEW = timedelta(minutes=10)
RAW_SOURCE = "capture"


class PreviewStale(LedgerError):
    """The state changed since the preview: its hash no longer matches
    (REST 409 ``preview_stale``, carrying the fresh preview)."""

    def __init__(self, preview: "Preview") -> None:
        super().__init__(
            "the holdings changed since this capture was previewed; review the new plan and "
            "commit with its plan_hash"
        )
        self.preview = preview


class CaptureConflicts(LedgerError):
    """The plan has conflicts and ``skip_conflicts`` was not given (REST 409
    ``capture_conflicts``)."""

    def __init__(self, preview: "Preview") -> None:
        n = sum(len(s.plan.conflicts) for s in preview.symbols)
        super().__init__(
            f"the capture has {n} conflict(s); resolve them (record the sales or transfers "
            "out, void wrong lots) and capture again, or commit with skip_conflicts to apply "
            "the symbols that have none"
        )
        self.preview = preview


@dataclass(frozen=True)
class LotIn:
    acquired_on: date
    quantity: Decimal
    external_ref: str | None = None
    plan: str | None = None
    ordinal: int | None = None
    basis_per_share: Decimal | None = None
    cost_basis: Decimal | None = None
    acquisition: str = "unknown"


@dataclass(frozen=True)
class ClosedIn:
    """A closed lot from the broker's report (decision 366): shares acquired
    on ``acquired_on`` and sold on ``sold_on`` for ``proceeds`` (None: they
    left with no sale). ``external_ref``/``plan``/``ordinal`` name the lot
    drawn on; ``occurrence`` tells identical sales apart; ``term`` is the
    broker's; ``wash_sale_adjustment`` its disallowed loss."""

    acquired_on: date
    sold_on: date
    quantity: Decimal
    proceeds: Decimal | None = None
    cost_basis: Decimal | None = None
    basis_per_share: Decimal | None = None
    external_ref: str | None = None
    plan: str | None = None
    ordinal: int | None = None
    occurrence: int | None = None
    term: str | None = None
    wash_sale_adjustment: Decimal | None = None


@dataclass(frozen=True)
class SymbolIn:
    symbol: str
    lots: tuple[LotIn, ...]
    name: str | None = None
    closed: tuple[ClosedIn, ...] = ()


@dataclass(frozen=True)
class LotCaptureIn:
    account: str
    as_of: date
    captured_at: datetime
    completeness: str
    positions: tuple[SymbolIn, ...]
    source_note: str | None = None
    basis_policy: str = KEEP


@dataclass(frozen=True)
class SymbolPreview:
    symbol: str
    position_id: uuid.UUID | None
    stale: bool
    latest_capture_as_of: date | None
    plan: core_lots.SymbolPlan
    rows: tuple[core_lots.CaptureRow, ...]
    inputs: tuple[LotIn, ...]
    name: str | None
    closed: tuple[ClosedIn, ...] = ()  # the broker's closed lots (decision 366)


@dataclass(frozen=True)
class Preview:
    account: Account
    capture: LotCaptureIn
    request_hash: str
    content_hash: str
    plan_hash: str
    canonical: str
    symbols: tuple[SymbolPreview, ...]
    already_applied: HoldingsCapture | None = None
    repeat_of: uuid.UUID | None = None

    @property
    def conflicts(self) -> int:
        return sum(len(s.plan.conflicts) for s in self.symbols)


@dataclass(frozen=True)
class Applied:
    preview: Preview
    capture: HoldingsCapture
    retry: bool  # the exact request was applied before: nothing written now
    created_lots: tuple[uuid.UUID, ...] = ()
    skipped_symbols: tuple[str, ...] = ()
    result: dict[str, Any] = field(default_factory=dict)


def _q(value: Decimal | None, quant: Decimal) -> str | None:
    return None if value is None else str(value.quantize(quant))


def _canonical_lot(lot: LotIn) -> dict[str, Any]:
    return {
        "acquired_on": lot.acquired_on.isoformat(),
        "quantity": _q(lot.quantity, core.QUANTITY_QUANT),
        "external_ref": lotbook.normalize_ref(lot.external_ref) if lot.external_ref else None,
        "plan": lot.plan.strip() if lot.plan else None,
        "ordinal": lot.ordinal,
        "basis_per_share": _q(lot.basis_per_share, core.PRICE_QUANT),
        "cost_basis": _q(lot.cost_basis, core.MONEY_QUANT),
        "acquisition": lot.acquisition,
    }


def _canonical_closed(row: ClosedIn) -> dict[str, Any]:
    return {
        "acquired_on": row.acquired_on.isoformat(),
        "sold_on": row.sold_on.isoformat(),
        "quantity": _q(row.quantity, core.QUANTITY_QUANT),
        "proceeds": _q(row.proceeds, core.MONEY_QUANT),
        "cost_basis": _q(row.cost_basis, core.MONEY_QUANT),
        "basis_per_share": _q(row.basis_per_share, core.PRICE_QUANT),
        "external_ref": lotbook.normalize_ref(row.external_ref) if row.external_ref else None,
        "plan": row.plan.strip() if row.plan else None,
        "ordinal": row.ordinal,
        "occurrence": row.occurrence or 1,
        "term": row.term,
        "wash_sale_adjustment": _q(row.wash_sale_adjustment, core.MONEY_QUANT),
    }


def _canonical(capture: LotCaptureIn, account: Account) -> tuple[str, str]:
    """(the whole request, its economic content) as canonical JSON. The
    content leaves out the as-of, the captured-at, the source note and row
    order: the same holdings observed again hash the same."""
    positions: list[dict[str, Any]] = []
    economic: list[dict[str, Any]] = []
    for p in capture.positions:
        symbol = holdings.symbol_of(p.symbol)
        rows = [_canonical_lot(lot) for lot in p.lots]
        closed = [_canonical_closed(row) for row in p.closed]
        positions.append(
            {
                "symbol": symbol,
                "name": holdings.name_of(p.name),
                "lots": rows,
                **({"closed": closed} if closed else {}),
            }
        )
        economic.append(
            {
                "symbol": symbol,
                "lots": sorted(json.dumps(r, sort_keys=True) for r in rows),
                **(
                    {"closed": sorted(json.dumps(r, sort_keys=True) for r in closed)}
                    if closed
                    else {}
                ),
            }
        )
    whole = {
        "kind": "lots",
        "account_id": str(account.id),
        "as_of": capture.as_of.isoformat(),
        "captured_at": capture.captured_at.astimezone(UTC).isoformat(),
        "completeness": capture.completeness,
        "basis_policy": capture.basis_policy,
        "source_note": capture.source_note,
        "positions": positions,
    }
    content = {
        "kind": "lots",
        "account_id": str(account.id),
        "completeness": capture.completeness,
        "positions": sorted(economic, key=lambda p: str(p["symbol"])),
    }
    return canonical_json(whole), canonical_json(content)


def canonical_json(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def keyed(text: str) -> str:
    return crypto.keyed_hash(hashlib.sha256(text.encode()).hexdigest())


def _validate(capture: LotCaptureIn, today: date, now: datetime) -> None:
    if capture.completeness not in COMPLETENESS:
        raise LedgerError(f"completeness must be one of: {', '.join(COMPLETENESS)}")
    if capture.basis_policy not in BASIS_POLICIES:
        raise LedgerError(f"basis_policy must be one of: {', '.join(BASIS_POLICIES)}")
    if capture.as_of > today:
        raise LedgerError(
            f"as_of {capture.as_of.isoformat()} is in the future; a capture is of holdings "
            "as they stood"
        )
    if capture.captured_at.tzinfo is None:
        raise LedgerError("captured_at needs a time zone (an ISO instant)")
    if capture.captured_at > now + CLOCK_SKEW:
        raise LedgerError("captured_at is in the future")
    if not capture.positions:
        raise LedgerError("a capture lists at least one symbol")
    if len(capture.positions) > MAX_SYMBOLS:
        raise LedgerError(f"a capture lists at most {MAX_SYMBOLS} symbols")
    if sum(len(p.lots) + len(p.closed) for p in capture.positions) > MAX_ROWS:
        raise LedgerError(f"a capture lists at most {MAX_ROWS} lots, open and closed together")
    seen: set[str] = set()
    for p in capture.positions:
        symbol = holdings.symbol_of(p.symbol)
        if symbol in seen:
            raise LedgerError(f"{symbol} is listed twice; list each symbol once")
        seen.add(symbol)
    if capture.source_note is not None and len(capture.source_note) > 500:
        raise LedgerError("source_note is at most 500 characters")


def _rows(symbol: str, lots_in: Sequence[LotIn], as_of: date) -> list[core_lots.CaptureRow]:
    rows: list[core_lots.CaptureRow] = []
    for i, lot in enumerate(lots_in):
        try:
            quantity = core.check_quantity(lot.quantity, f"{symbol} row {i}: quantity")
            basis = (
                core_lots.normalize_basis(quantity, lot.basis_per_share, lot.cost_basis)
                if quantity > 0
                else core_lots.LotBasisInput(None, None, None)
            )
            if lot.ordinal is not None and lot.ordinal < 1:
                raise ValueError(f"{symbol} row {i}: ordinal starts at 1")
            rows.append(
                core_lots.CaptureRow(
                    index=i,
                    ref=lotbook.ref_index(lot.external_ref) if lot.external_ref else None,
                    acquired_on=lot.acquired_on,
                    plan=lotbook.plan_index(lot.plan) if lot.plan else None,
                    ordinal=lot.ordinal,
                    quantity=quantity,
                    basis=basis,
                    acquisition=lot.acquisition,
                )
            )
        except (ValueError, core_lots.LotError) as exc:
            raise LedgerError(f"{symbol} row {i}: {exc}") from exc
    try:
        return core_lots.validate_rows(rows, as_of)
    except core_lots.LotError as exc:
        raise LedgerError(f"{symbol}: {exc}") from exc


def _closed_rows(
    symbol: str, closed_in: Sequence[ClosedIn], as_of: date
) -> list[core_lots.ClosedRow]:
    """The capture's closed rows, checked: a sale on or before ``as_of`` and
    on or after its acquisition, shares above zero, a known term, and
    identical sales told apart by ``occurrence``."""
    rows: list[core_lots.ClosedRow] = []
    for i, row in enumerate(closed_in):
        where = f"{symbol} closed row {i}"
        try:
            quantity = core.check_quantity(row.quantity, f"{where}: quantity")
            if quantity <= 0:
                raise ValueError(f"{where}: quantity is above zero")
            if row.sold_on > as_of:
                raise ValueError(f"{where}: sold_on is after the capture's as_of")
            if row.sold_on < row.acquired_on:
                raise ValueError(f"{where}: sold_on is before acquired_on")
            if row.term is not None and row.term not in ("short", "long"):
                raise ValueError(f"{where}: term is short or long")
            if (row.occurrence or 1) < 1 or (row.ordinal is not None and row.ordinal < 1):
                raise ValueError(f"{where}: ordinal and occurrence start at 1")
            if row.proceeds is not None:
                core.check_money(row.proceeds, f"{where}: proceeds")
            if row.wash_sale_adjustment is not None:
                core.check_money(row.wash_sale_adjustment, f"{where}: wash_sale_adjustment")
            basis = core_lots.normalize_basis(quantity, row.basis_per_share, row.cost_basis)
        except (ValueError, core_lots.LotError) as exc:
            raise LedgerError(str(exc)) from exc
        rows.append(
            core_lots.ClosedRow(
                index=i,
                acquired_on=row.acquired_on,
                sold_on=row.sold_on,
                quantity=quantity,
                proceeds=row.proceeds,
                basis=basis,
                ref=lotbook.ref_index(row.external_ref) if row.external_ref else None,
                plan=lotbook.plan_index(row.plan) if row.plan else None,
                ordinal=row.ordinal,
                occurrence=row.occurrence or 1,
                term=row.term,
                wash=row.wash_sale_adjustment,
            )
        )
    keys = [r.key for r in rows]
    if len(set(keys)) != len(keys):
        raise LedgerError(
            f"{symbol}: two closed rows sell the same shares of the same day on the same day; "
            "give each its occurrence (1, 2, ...)"
        )
    return rows


def _recorded(loaded: lotbook.Loaded | None, book: core_lots.Book) -> list[core_lots.Recorded]:
    """The position's live dispositions as a closed row's identity reads
    them: an event's (with a lot) is occurrence 1, a capture's carries its own."""
    if loaded is None:
        return []
    live = {d.id for d in book.disposals}
    acquired = {lot.id: lot.acquired_on for lot in loaded.lots}
    out = []
    for row in loaded.disposals:
        day = row.acquired_on or (acquired.get(row.lot_id) if row.lot_id else None)
        if row.id not in live or day is None:
            continue
        out.append(
            core_lots.Recorded(
                (day, row.disposed_on, Decimal(row.quantity), row.occurrence or 1),
                row.capture_id is not None,
                Decimal(row.proceeds) if row.proceeds is not None else None,
                Decimal(row.cost_basis) if row.cost_basis is not None else None,
                row.term,
                Decimal(row.wash_sale_adjustment) if row.wash_sale_adjustment is not None else None,
            )
        )
    return out


def _check_where(
    symbol: str,
    rows: Sequence[core_lots.ClosedRow],
    facts: Sequence[core.Event],
    origins: dict[uuid.UUID, str],
    own: "held.OwnDays | None",
    account: Account,
) -> None:
    """Where a closed row is taken (decision 366): on the feed's days and in
    a period of imported counts only. An account whose holdings are entered
    in Purser takes its sales as events (``record_sale``, naming the lots),
    and so does any period of an account's own days that holds events
    recorded in Purser: a closed row there would record the sale twice."""
    if not rows:
        return
    if account.holdings_source == "manual":
        raise LedgerError(
            f"{symbol}: {account.path} has holdings entered in Purser, which takes its sales "
            "as events: record the sale with record_sale (or POST /positions/{id}/events) "
            "naming its lots, not from a closed-lot report"
        )
    # The days Purser's events are the count; None: every day is.
    spans = own.ranges if own is not None else ((None, None),)
    recorded = [
        e.occurred_on for e in core.effective_events(facts) if origins.get(e.id) != "import"
    ]
    for row in rows:
        span = next(
            (
                (lo, hi)
                for lo, hi in spans
                if (lo is None or lo <= row.sold_on) and (hi is None or row.sold_on <= hi)
            ),
            None,
        )
        if span is None:
            continue  # a feed day: the closed-lot report is the record
        lo, hi = span
        if any((lo is None or lo <= d) and (hi is None or d <= hi) for d in recorded):
            raise LedgerError(
                f"{symbol} closed row {row.index}: its sale day falls in a period whose "
                "holdings were entered in Purser, which records sales as events (record_sale, "
                "naming the lots), not from a closed-lot report"
            )


def latest_capture(
    session: Session, account_id: uuid.UUID, kind: str, symbol: str | None = None
) -> tuple[date, datetime] | None:
    """The newest applied capture of a kind (for lots, one covering
    ``symbol``), ordered by its as-of day, then by when it was read: two
    captures of one day are ordered by ``captured_at``."""
    stmt = select(HoldingsCapture.as_of, HoldingsCapture.captured_at).where(
        HoldingsCapture.account_id == account_id, HoldingsCapture.kind == kind
    )
    if symbol is not None:
        stmt = stmt.where(HoldingsCapture.symbols.contains([symbol]))
    row = session.execute(
        stmt.order_by(HoldingsCapture.as_of.desc(), HoldingsCapture.captured_at.desc()).limit(1)
    ).first()
    return (row[0], row[1]) if row is not None else None


def is_stale(as_of: date, captured_at: datetime, latest: tuple[date, datetime] | None) -> bool:
    """A capture older than the newest applied one: an earlier as-of day, or
    the same day read earlier. Compared, never applied."""
    return latest is not None and (as_of, captured_at) < latest


def _state(
    position: Position | None,
    facts: Sequence[core.Event],
    loaded: lotbook.Loaded | None,
    book: core_lots.Book,
    latest: date | None,
) -> dict[str, Any]:
    """Everything the plan of one symbol read, as a fingerprint."""
    if position is None:
        return {"position": None, "latest": latest.isoformat() if latest else None}
    return {
        "position": str(position.id),
        "events": sorted(
            (str(e.id), e.occurred_on.isoformat(), e.kind, str(e.quantity))
            for e in core.effective_events(facts)
        ),
        "lots": sorted(
            (
                str(r.id),
                str(r.quantity),
                r.effective_on.isoformat(),
                str(r.basis_per_share),
                str(r.cost_basis),
                r.external_ref_bidx or "",
                r.plan_bidx or "",
                r.ordinal,
            )
            for r in (loaded.lots if loaded else [])
        ),
        "disposals": sorted(str(d.id) for d in book.disposals),
        "latest": latest.isoformat() if latest else None,
    }


def _plan_json(plan: core_lots.SymbolPlan) -> dict[str, Any]:
    return {
        "changes": [
            [c.kind, c.row, str(c.lot_id) if c.lot_id else None, str(c.quantity), c.ordinal]
            for c in plan.changes
        ],
        "conflicts": [[c.code, c.row, str(c.lot_id) if c.lot_id else None] for c in plan.conflicts],
        "target": str(plan.target_quantity),
    }


def preview(
    session: Session,
    capture: LotCaptureIn,
    *,
    today: date | None = None,
    now: datetime | None = None,
    account: Account | None = None,
    request_key: str | None = None,
) -> Preview:
    """The plan of a lot capture; writes nothing (decision 107).
    ``request_key``: what makes the exact request again a retry, when not
    the whole canonical request (a CSV import's file and mapping, decision
    367: its as-of and upload time are left out)."""
    today = today or clock.ledger_today()
    now = now or datetime.now(UTC)
    if account is None:
        account = ledger_service.resolve_account(session, capture.account)
    holdings.require_lot_account(account)
    _validate(capture, today, now)
    # The feed is the count (decision 365): a capture is reconciled with the
    # feed's count on its as-of day and never recounts.
    feed = held.feeds_count(account)
    # On any account, lots meet the events only on the days they are the
    # count: a hand-tracked account that was on the feed has days that are not.
    own = held.own_days(session, account)
    whole, content = _canonical(capture, account)
    request_hash = keyed(request_key if request_key is not None else whole)
    content_hash = keyed(content)
    existing = session.execute(
        select(HoldingsCapture).where(
            HoldingsCapture.account_id == account.id,
            HoldingsCapture.kind == "lots",
            HoldingsCapture.request_hash == request_hash,
        )
    ).scalar_one_or_none()
    previous = session.execute(
        select(HoldingsCapture.id, HoldingsCapture.content_hash)
        .where(HoldingsCapture.account_id == account.id, HoldingsCapture.kind == "lots")
        .order_by(HoldingsCapture.created_at.desc())
        .limit(1)
    ).first()
    repeat_of = (
        previous.id if previous is not None and previous.content_hash == content_hash else None
    )
    symbols: list[SymbolPreview] = []
    states: list[dict[str, Any]] = []
    for p in sorted(capture.positions, key=lambda p: holdings.symbol_of(p.symbol)):
        symbol = holdings.symbol_of(p.symbol)
        rows = _rows(symbol, p.lots, capture.as_of)
        position = holdings.open_position(session, account.id, symbol)
        facts: list[core.Event] = []
        origins: dict[uuid.UUID, str] = {}
        loaded: lotbook.Loaded | None = None
        if position is not None:
            event_rows = projection.position_events(session, [position.id]).get(position.id, [])
            facts = [projection.event_fact(r) for r in event_rows]
            origins = {r.id: r.origin for r in event_rows}
            loaded = lotbook.load(session, [position.id]).get(position.id)
        book = lotbook.book(loaded, facts)
        disposed = {d.lot_id for d in book.disposals if d.lot_id is not None}
        live_ids = {lot.id for lot in book.lots}
        # The lots as the book counts them: a captured lot a standing buy
        # links is that purchase, from its date and with its shares (#639).
        facts_by_id = {lot.id: lot for lot in book.lots}
        known = [
            core_lots.KnownLot(
                facts_by_id[r.id], r.external_ref_bidx, r.plan_bidx, r.id in disposed
            )
            for r in (loaded.lots if loaded else [])
            if r.id in live_ids
        ]
        newest = latest_capture(session, account.id, "lots", symbol)
        # Closed rows are dated history: only an open list can be stale
        # (decision 366).
        stale = bool(p.lots) and is_stale(capture.as_of, capture.captured_at, newest)
        closed = _closed_rows(symbol, p.closed, capture.as_of)
        _check_where(symbol, closed, facts, origins, own, account)
        latest = newest[0] if newest is not None else None
        feed_held = (
            held.symbol_quantity_on(session, account.id, symbol, capture.as_of) if feed else None
        )
        try:
            plan = core_lots.plan_capture(
                rows,
                known,
                facts,
                book,
                as_of=capture.as_of,
                complete=capture.completeness == COMPLETE,
                stale=stale,
                replace_basis=capture.basis_policy == REPLACE,
                feed_held=feed_held,
                own_count=own,
                also_days=own.firsts if own is not None else (),
                closed=closed,
                recorded=_recorded(loaded, book),
            )
        except core.OutOfRange as exc:
            raise LedgerError(f"{symbol}: {exc}") from exc
        symbols.append(
            SymbolPreview(
                symbol,
                position.id if position else None,
                stale,
                latest,
                plan,
                tuple(rows),
                p.lots,
                p.name,
                p.closed,
            )
        )
        states.append(
            {
                "symbol": symbol,
                "newest": str(newest),
                "state": _state(position, facts, loaded, book, latest),
                "plan": _plan_json(plan),
                # A new fetch moves the feed's count: the plan read it.
                **({"feed_held": str(feed_held)} if feed_held is not None else {}),
            }
        )
    plan_hash = keyed(
        json.dumps({"request": request_hash, "symbols": states}, sort_keys=True, default=str)
    )
    return Preview(
        account=account,
        capture=capture,
        request_hash=request_hash,
        content_hash=content_hash,
        plan_hash=plan_hash,
        canonical=whole,
        symbols=tuple(symbols),
        already_applied=existing,
        repeat_of=repeat_of,
    )


def commit(
    session: Session,
    capture: LotCaptureIn,
    *,
    expect_hash: str,
    skip_conflicts: bool = False,
    token: ApiToken | None,
    today: date | None = None,
    now: datetime | None = None,
    request_key: str | None = None,
    raw: tuple[str, str] | None = None,
) -> Applied:
    """Apply a previewed capture under the account lock (decision 107).
    ``request_key`` is ``preview``'s; ``raw`` (source, text) is what is
    archived raw-first instead of the canonical request (a lot CSV file,
    ``lot_csv``, decision 367)."""
    today = today or clock.ledger_today()
    resolved = ledger_service.resolve_account(session, capture.account)
    # Symbols before the account (#415, decision 340): a new position.
    projection.share_symbols(session, [holdings.symbol_of(p.symbol) for p in capture.positions])
    account = projection.lock_account(session, resolved.id)
    planned = preview(
        session, capture, today=today, now=now, account=account, request_key=request_key
    )
    if planned.already_applied is not None:
        return Applied(
            preview=planned,
            capture=planned.already_applied,
            retry=True,
            result=planned.already_applied.result,
        )
    if planned.plan_hash != expect_hash:
        raise PreviewStale(planned)
    if planned.conflicts and not skip_conflicts:
        raise CaptureConflicts(planned)
    applying = [s for s in planned.symbols if not s.plan.conflicts]
    skipped = tuple(s.symbol for s in planned.symbols if s.plan.conflicts)

    # Raw-first: the verbatim request before anything it plans is written.
    source, archived = raw if raw is not None else (RAW_SOURCE, planned.canonical)
    raw_row = RawFetch(
        connection_id=None,
        source=source,
        content_hash=hashlib.sha256(archived.encode()).hexdigest(),
        payload_enc=crypto.encrypt(archived),
    )
    session.add(raw_row)
    session.flush()

    new_ids: dict[tuple[str, int], uuid.UUID] = {}
    for s in applying:
        for c in s.plan.changes:
            if c.kind == "new_lot" and c.row is not None:
                new_ids[(s.symbol, c.row)] = uuid.uuid4()
    result = _result(planned, applying, skipped, new_ids)
    record = HoldingsCapture(
        account_id=account.id,
        kind="lots",
        as_of=capture.as_of,
        captured_at=capture.captured_at,
        completeness=capture.completeness,
        # Lot freshness and staleness read the open lists only (decision 366).
        symbols=[s.symbol for s in applying if s.inputs],
        # A ``request_key`` (a CSV file, decision 367) answers the file only
        # once it applied in full: a commit that skipped a symbol stores the
        # whole request's hash, so the same file plans again later.
        request_hash=keyed(planned.canonical) if skipped else planned.request_hash,
        content_hash=planned.content_hash,
        plan_hash=planned.plan_hash,
        repeat_of=planned.repeat_of,
        raw_fetch_id=raw_row.id,
        source_note=capture.source_note,
        result=result,
        origin=holdings._lot_origin(token),
        actor_token_id=token.id if token else None,
    )
    session.add(record)
    session.flush()

    project_from: date | None = None
    with held.memo(session):  # the account's own days, read once
        for s in applying:
            first = _apply_symbol(session, account, s, record, new_ids, token=token, today=today)
            if first is not None:
                project_from = first if project_from is None else min(project_from, first)
    if project_from is not None:
        projection.project_account(session, account, from_date=project_from, today=today)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="capture.apply",
        entity_type="holdings_capture",
        entity_id=record.id,
        after={"account_id": str(account.id), **result},
    )
    events.emit(
        session,
        type_="holdings.captured",
        entity_type="holdings_capture",
        entity_id=record.id,
        payload={
            "account": account.path,
            "kind": "lots",
            "as_of": capture.as_of.isoformat(),
            "completeness": capture.completeness,
            "symbols": [s.symbol for s in applying],
            "skipped_symbols": list(skipped),
            "changes": result["counts"],
            "repeat": planned.repeat_of is not None,
        },
    )
    return Applied(
        preview=planned,
        capture=record,
        retry=False,
        created_lots=tuple(new_ids.values()),
        skipped_symbols=skipped,
        result=result,
    )


def _result(
    planned: Preview,
    applying: Sequence[SymbolPreview],
    skipped: Sequence[str],
    new_ids: dict[tuple[str, int], uuid.UUID],
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for s in applying:
        for c in s.plan.changes:
            counts[c.kind] = counts.get(c.kind, 0) + 1
    return {
        "as_of": planned.capture.as_of.isoformat(),
        "completeness": planned.capture.completeness,
        "counts": counts,
        "unchanged": sum(s.plan.unchanged for s in applying),
        "skipped_zero": sum(s.plan.skipped_zero for s in applying),
        "not_in_capture": sum(s.plan.not_in_capture for s in applying),
        "symbols": [s.symbol for s in applying],
        "skipped_symbols": list(skipped),
        "skipped_conflicts": sorted(
            {c.code for s in planned.symbols if s.symbol in skipped for c in s.plan.conflicts}
        ),
        "created_lots": [str(v) for v in new_ids.values()],
        "repeat_of": str(planned.repeat_of) if planned.repeat_of else None,
    }


def _record_closed(
    session: Session,
    position: Position,
    record: HoldingsCapture,
    c: core_lots.Change,
    row: ClosedIn,
) -> date:
    """One closed lot as a disposition the capture owns (decision 366): it
    draws on the lot ``c`` names, or stands with no lot. No event, no share
    count, no cash. Returns the day it changes the lots from."""
    cost = Decimal(c.detail["cost_basis"]) if "cost_basis" in c.detail else None
    acquired = row.acquired_on
    if c.lot_id is not None:
        lot = session.get(Lot, c.lot_id)
        assert lot is not None
        acquired = lot.acquired_on
    proceeds = row.proceeds.quantize(core.MONEY_QUANT) if row.proceeds is not None else None
    session.add(
        LotDisposition(
            capture_id=record.id,
            position_id=position.id,
            lot_id=c.lot_id,
            acquired_on=acquired,
            disposed_on=row.sold_on,
            quantity=c.quantity,
            cost_basis=cost,
            proceeds=proceeds,
            realized_gain=proceeds - cost if proceeds is not None and cost is not None else None,
            term=c.detail["term"],
            method="specific",
            occurrence=int(c.detail["occurrence"]),
            wash_sale_adjustment=row.wash_sale_adjustment,
        )
    )
    return row.sold_on


def _apply_symbol(
    session: Session,
    account: Account,
    s: SymbolPreview,
    record: HoldingsCapture,
    new_ids: dict[tuple[str, int], uuid.UUID],
    *,
    token: ApiToken | None,
    today: date,
) -> date | None:
    """Apply one symbol's plan; returns the first date its rows change from."""
    if not s.plan.changes:
        return None
    capture = record
    as_of = capture.as_of
    position = holdings.get_position(session, s.position_id) if s.position_id is not None else None
    changes = list(s.plan.changes)
    recount = next((c for c in changes if c.kind == "recount"), None)
    first = as_of
    if position is None:
        position = holdings._new_position(
            session, account, symbol=s.symbol, name=s.name, opened_on=as_of, token=token
        )
    source = f"capture {record.id}"
    if recount is not None and recount.quantity is not None:
        holdings._record(
            session,
            account,
            position,
            kind=core.SET_QUANTITY,
            occurred_on=as_of,
            quantity=recount.quantity,
            note="recount from a complete lot capture",
            source_note=source,
            token=token,
            today=today,
            defer_projection=True,
        )
    by_row = {r.index: r for r in s.rows}
    for c in changes:
        if c.kind in ("closed_lot", "closed_record"):
            assert c.row is not None
            first = min(first, _record_closed(session, position, record, c, s.closed[c.row]))
    # Where each lot starts counting: a captured lot a standing buy links
    # counts from that buy's date, so a basis it takes re-projects from there
    # (decision 167).
    _facts, counted = holdings._facts_and_book(session, position)
    for c in changes:
        if c.kind == "new_lot":
            assert c.row is not None
            row = by_row[c.row]
            given = s.inputs[c.row]
            session.add(
                Lot(
                    id=new_ids[(s.symbol, c.row)],
                    position_id=position.id,
                    acquired_on=row.acquired_on,
                    effective_on=as_of,
                    quantity=row.quantity,
                    basis_per_share=row.basis.basis_per_share,
                    cost_basis=row.basis.cost_basis,
                    basis_source=row.basis.source,
                    acquisition=row.acquisition,
                    plan=given.plan.strip() if given.plan else None,
                    plan_bidx=row.plan,
                    external_ref=lotbook.normalize_ref(given.external_ref)
                    if given.external_ref
                    else None,
                    external_ref_bidx=row.ref,
                    ordinal=c.ordinal or 1,
                    capture_id=record.id,
                    origin=holdings._lot_origin(token),
                    actor_token_id=token.id if token else None,
                )
            )
        elif c.kind in ("fill_basis", "replace_basis"):
            assert c.row is not None and c.lot_id is not None
            row = by_row[c.row]
            lot = session.get(Lot, c.lot_id)
            assert lot is not None
            # The row's basis as the broker gave it — a total stays the total
            # (authoritative), never rebuilt from a rounded per-share figure.
            # A lot whose basis may change has no dispositions, so its
            # remaining shares on as_of are its quantity — after any split
            # since it was acquired, its quantity times that ratio (#624):
            # the row's total is the lot's, and its per-share figure as
            # acquired is that total over the shares as acquired.
            if Decimal(lot.quantity) == row.quantity:
                basis = row.basis
            else:
                basis = core_lots.normalize_basis(Decimal(lot.quantity), None, row.basis.cost_basis)
            audit.record(
                session,
                actor_token_id=token.id if token else None,
                action="lot.basis",
                entity_type="lot",
                entity_id=lot.id,
                before={
                    "basis_per_share": plain(lot.basis_per_share) if lot.basis_per_share else None,
                    "cost_basis": str(lot.cost_basis) if lot.cost_basis is not None else None,
                },
                after={
                    "basis_per_share": plain(basis.basis_per_share),
                    "cost_basis": str(basis.cost_basis),
                    "capture_id": str(record.id),
                    "change": c.kind,
                },
            )
            lot.basis_per_share = basis.basis_per_share
            lot.cost_basis = basis.cost_basis
            lot.basis_source = basis.source
            fact = counted.lot(lot.id)
            first = min(first, lot.effective_on, fact.effective_on if fact else lot.effective_on)
        elif c.kind == "assign_ref":
            assert c.row is not None and c.lot_id is not None
            given = s.inputs[c.row]
            lot = session.get(Lot, c.lot_id)
            assert lot is not None and given.external_ref
            lot.external_ref = lotbook.normalize_ref(given.external_ref)
            lot.external_ref_bidx = lotbook.ref_index(given.external_ref)
            audit.record(
                session,
                actor_token_id=token.id if token else None,
                action="lot.ref",
                entity_type="lot",
                entity_id=lot.id,
                after={"capture_id": str(record.id), "external_ref": "set"},
            )
        elif c.kind == "assign_plan":
            # The broker's plan label on a buy's plan-less lot the capture
            # met halfway (decision 167): its identity is set once, by
            # trigger; the label shown only while the person set none
            # (decision 337).
            assert c.row is not None and c.lot_id is not None
            given = s.inputs[c.row]
            lot = session.get(Lot, c.lot_id)
            assert lot is not None and given.plan and lot.plan_bidx is None
            kept = lot.plan_set_by_person
            if not kept:
                lot.plan = given.plan.strip()
            lot.plan_bidx = lotbook.plan_index(given.plan)
            audit.record(
                session,
                actor_token_id=token.id if token else None,
                action="lot.plan",
                entity_type="lot",
                entity_id=lot.id,
                # The identity is set either way; the label only while the
                # person named none.
                after={
                    "capture_id": str(record.id),
                    "plan": "kept_persons_label" if kept else "set",
                    "identity": "set",
                },
            )
    session.flush()
    holdings._check_timeline(session, position)
    return first
