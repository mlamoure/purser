"""All-or-nothing batches of position events (issues #909 and #908, DESIGN
section 8, decision 368).

A batch is up to ``MAX_ITEMS`` events of one position, each the body of
``POST /positions/{id}/events`` (a buy, a sale, a count, a transfer out, a
split, a vest event) or a vest of an award (``award``, through
``awards.record_vest``):

- Items are applied in date order, a stable sort, so items of one day keep
  the order given (a buy before the sale it funds). The timeline orders the
  events of one day by when they were recorded, which is that order.
- Each item is recorded as a single call would record it, its cash moving
  and the double-count probe running as for that call, but the checks over
  the whole history (the share count never below zero, the lots, the links,
  overlap with another position in the symbol) run ONCE, after the last
  item. So history can be loaded behind a lot capture (#908): a purchase
  and the sale that emptied it go in together.
- Everything runs in a savepoint: any refusal writes nothing and names its
  item (the first item dated on the day a whole-history rule breaks).
- A dry run (the default) answers the counts and ``plan_hash``: a keyed hash
  of the request, of the position's state before it (events, lots and
  dispositions) and of what each item would do. New rows are not named in
  it, so the dry run's hash is the commit's. A commit computes it again
  and refuses another (``BatchStale``, REST 409 ``preview_stale``).
- A commit archives its canonical request raw-first (``raw_fetches``,
  ``capture``) and records a ``holdings_captures`` row of kind ``events``.
  The exact request again (its keyed ``request_hash``, unique per account
  and kind) is a retry answered with the first commit's result, also when
  its events were reversed since: changing ``note`` makes it a new request.
"""

import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from purser import audit, balances, clock, crypto, events, transaction_identity
from purser import ledger as ledger_service
from purser.core import holdings as core
from purser.decimals import plain
from purser.holdings import awards, captures, held, lotbook, projection
from purser.holdings import service as holdings
from purser.ledger import LedgerError
from purser.models import (
    Account,
    ApiToken,
    HoldingsCapture,
    Position,
    RawFetch,
)

KIND = "events"
MAX_ITEMS = 500
DETAIL_PAGE = 50


@dataclass(frozen=True)
class BatchItem:
    """One event of a batch: the fields of ``POST /positions/{id}/events``,
    plus ``award`` and ``ordinal`` for a vest of an award."""

    kind: str
    occurred_on: date
    quantity: Decimal | None = None
    price: Decimal | None = None
    fees: Decimal | None = None
    cost_basis: Decimal | None = None
    note: str | None = None
    source_note: str | None = None
    replaces: uuid.UUID | None = None
    proceeds_to: str | None = None
    funded_from: str | None = None
    settle_on: date | None = None
    transaction_id: uuid.UUID | None = None
    force_cash: bool = False
    lot_method: str | None = None
    lots: tuple[tuple[str | None, bool, Decimal], ...] = ()
    lot: holdings.LotSpec | None = None
    unallocated: bool = False
    gross_quantity: Decimal | None = None
    withheld_quantity: Decimal | None = None
    link_lot: str | None = None
    split_numerator: int | None = None
    split_denominator: int | None = None
    cash_in_lieu: Decimal | None = None
    award: str | None = None
    ordinal: int | None = None

    def canonical(self) -> dict[str, Any]:
        def text(value: object) -> str | None:
            if value is None:
                return None
            if isinstance(value, Decimal):
                return plain(value)
            if isinstance(value, date):
                return value.isoformat()
            return str(value)

        lot = self.lot
        return {
            "kind": self.kind,
            "occurred_on": self.occurred_on.isoformat(),
            "quantity": text(self.quantity),
            "price": text(self.price),
            "fees": text(self.fees),
            "cost_basis": text(self.cost_basis),
            "note": self.note,
            "source_note": self.source_note,
            "replaces": text(self.replaces),
            "proceeds_to": self.proceeds_to,
            "funded_from": self.funded_from,
            "settle_on": text(self.settle_on),
            "transaction_id": text(self.transaction_id),
            "force_cash": self.force_cash,
            "lot_method": self.lot_method,
            "lots": [[ref, unallocated, text(q)] for ref, unallocated, q in self.lots],
            "lot": None
            if lot is None
            else {
                "acquisition": lot.acquisition,
                "external_ref": lot.external_ref,
                "plan": lot.plan,
                "acquired_on": text(lot.acquired_on),
                "basis_per_share": text(lot.basis_per_share),
                "cost_basis": text(lot.cost_basis),
            },
            "unallocated": self.unallocated,
            "gross_quantity": text(self.gross_quantity),
            "withheld_quantity": text(self.withheld_quantity),
            "link_lot": self.link_lot,
            "split": [self.split_numerator, self.split_denominator],
            "cash_in_lieu": text(self.cash_in_lieu),
            "award": self.award,
            "ordinal": self.ordinal,
        }


@dataclass(frozen=True)
class BatchIn:
    """A batch for one position: ``position_id``, or the account and symbol
    (the open position in it, opened by the batch when there is none)."""

    items: tuple[BatchItem, ...]
    account: str | None = None
    symbol: str | None = None
    position_id: uuid.UUID | None = None
    note: str | None = None


@dataclass(frozen=True)
class ItemResult:
    """What one item did: its event (None on a dry run, where nothing
    stays), its cash (``posted``, ``linked`` or none), the lot it opened or
    linked, the dispositions it made, a vest."""

    item: int
    kind: str
    occurred_on: date
    quantity: Decimal | None
    cash: str | None = None
    transaction_id: uuid.UUID | None = None  # a linked row (it existed before)
    lot: str | None = None  # opened | linked
    dispositions: int = 0
    vest: str | None = None  # recorded | already_recorded
    event_id: uuid.UUID | None = None

    def hashed(self) -> dict[str, Any]:
        """The result as the plan hash binds it: no row the batch creates."""
        return {
            "item": self.item,
            "kind": self.kind,
            "occurred_on": self.occurred_on.isoformat(),
            "quantity": plain(self.quantity) if self.quantity is not None else None,
            "cash": self.cash,
            "transaction_id": str(self.transaction_id) if self.transaction_id else None,
            "lot": self.lot,
            "dispositions": self.dispositions,
            "vest": self.vest,
        }

    def stored(self) -> dict[str, Any]:
        return {**self.hashed(), "event_id": str(self.event_id) if self.event_id else None}

    @classmethod
    def from_stored(cls, row: dict[str, Any]) -> "ItemResult":
        return cls(
            item=int(row["item"]),
            kind=str(row["kind"]),
            occurred_on=date.fromisoformat(row["occurred_on"]),
            quantity=Decimal(row["quantity"]) if row["quantity"] is not None else None,
            cash=row["cash"],
            transaction_id=uuid.UUID(row["transaction_id"]) if row["transaction_id"] else None,
            lot=row["lot"],
            dispositions=int(row["dispositions"]),
            vest=row["vest"],
            event_id=uuid.UUID(row["event_id"]) if row.get("event_id") else None,
        )


@dataclass(frozen=True)
class Refusal:
    """The first refusal: the item it names (None when a whole-history rule
    breaks on a day no item is dated), the rule's code, the message, the
    day, and the refusal itself for the caller's status code."""

    item: int | None
    code: str
    message: str
    day: date | None
    error: LedgerError


@dataclass(frozen=True)
class Outcome:
    dry_run: bool
    applied: bool
    retry: bool
    plan_hash: str | None
    position_id: uuid.UUID | None
    capture_id: uuid.UUID | None
    summary: dict[str, Any]
    results: tuple[ItemResult, ...] = ()
    refusal: Refusal | None = None
    quantity_held: Decimal | None = None


class BatchRefused(LedgerError):
    """A commit an item or the whole history refused: nothing is written."""

    def __init__(self, refusal: Refusal) -> None:
        where = f"item {refusal.item}: " if refusal.item is not None else ""
        super().__init__(f"{where}{refusal.message}")
        self.refusal = refusal


class BatchStale(LedgerError):
    """The position changed since the dry run (REST 409 ``preview_stale``)."""

    def __init__(self, plan_hash: str) -> None:
        super().__init__(
            "the position changed since this batch was previewed; review the new dry run and "
            "commit with its plan_hash"
        )
        self.plan_hash = plan_hash


def _code(exc: LedgerError) -> str:
    from purser.holdings.cash import CashAlreadyRecorded

    if isinstance(exc, CashAlreadyRecorded):
        return "cash_already_recorded"
    if isinstance(exc, holdings.PositionConflict):
        return "position_conflict"
    if isinstance(exc, awards.VestConflict):
        return "vest_conflict"
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        return code
    if isinstance(exc, holdings.TimelineError):
        return "timeline"
    return "invalid"


def _refusal(item: int | None, exc: LedgerError) -> Refusal:
    day = getattr(exc, "day", None)
    return Refusal(item, _code(exc), str(exc), day if isinstance(day, date) else None, exc)


def _validate(batch: BatchIn) -> None:
    if not batch.items:
        raise LedgerError("a batch takes at least one event")
    if len(batch.items) > MAX_ITEMS:
        raise LedgerError(f"a batch takes at most {MAX_ITEMS} events; send the rest in another")
    if batch.note is not None and len(batch.note) > 500:
        raise LedgerError("note is at most 500 characters")


def _target(session: Session, batch: BatchIn) -> tuple[uuid.UUID, str, uuid.UUID | None]:
    """(account id, symbol, position id or None) the batch is for."""
    if batch.position_id is not None:
        position = holdings.get_position(session, batch.position_id)
        return position.account_id, position.symbol, position.id
    if batch.account is None or batch.symbol is None:
        raise LedgerError("a batch names its position, or an account and a symbol")
    account = ledger_service.resolve_account(session, batch.account)
    return account.id, holdings.symbol_of(batch.symbol), None


def _canonical(account: Account, symbol: str, batch: BatchIn) -> tuple[str, str]:
    """(the whole request, the items alone) as canonical JSON. The request
    names the same events whether it was sent to the position or to the
    account and symbol; ``_request_hash`` adds the position."""
    items = [item.canonical() for item in batch.items]
    whole = {
        "kind": KIND,
        "account_id": str(account.id),
        "symbol": symbol,
        "note": batch.note,
        "events": items,
    }
    content = {"kind": KIND, "account_id": str(account.id), "symbol": symbol, "events": items}
    return captures.canonical_json(whole), captures.canonical_json(content)


def _request_hash(whole: str, position_id: uuid.UUID | None) -> str:
    """The keyed hash a commit is stored under: the request and the position
    it recorded (the one it opened, when none was open). A retry is the same
    request for the same position, so another position's commit (the
    symbol's next one, say) is never its answer."""
    return captures.keyed(f"{whole}|position:{position_id or 'new'}")


def _state(session: Session, account: Account, position: Position | None) -> dict[str, Any]:
    """What the plan hash binds besides the request: the position before
    the batch, and the account's lot method, which a sale naming no lots
    draws by (decision 370)."""
    if position is None:
        return {"position": None, "lot_method": account.lot_method}
    facts, book = holdings._facts_and_book(session, position)
    loaded = lotbook.load(session, [position.id]).get(position.id)
    state = captures._state(position, facts, loaded, book, None)
    state["closed"] = position.closed_at is not None
    state["lot_method"] = account.lot_method
    return state


@contextmanager
def _dry(session: Session, dry_run: bool) -> Iterator[None]:
    with balances.suspend_marks(session) if dry_run else nullcontext():
        yield


def _apply(
    session: Session,
    account: Account,
    position: Position,
    index: int,
    item: BatchItem,
    *,
    token: ApiToken | None,
    today: date,
) -> tuple[ItemResult, date]:
    """Record one item; returns its result and the date it projects from."""
    allocation = holdings.resolve_allocation(
        session,
        position.id,
        method=item.lot_method,
        items=list(item.lots) or None,
    )
    link = transaction_identity.resolve_reference(session, item.transaction_id)
    if item.award is not None:
        return _vest(session, account, position, index, item, token=token, today=today)
    if item.kind == core.SPLIT:
        if item.split_numerator is None or item.split_denominator is None:
            raise LedgerError("a split needs split_numerator and split_denominator")
        recorded = holdings.split_position(
            session,
            account,
            position,
            occurred_on=item.occurred_on,
            numerator=item.split_numerator,
            denominator=item.split_denominator,
            cash_in_lieu=item.cash_in_lieu,
            note=item.note,
            source_note=item.source_note,
            replaces=item.replaces,
            settle_on=item.settle_on,
            transaction_id=link,
            force_cash=item.force_cash,
            allocation=allocation,
            token=token,
            today=today,
            batch=True,
        )
        sale = recorded.in_lieu
        return (
            ItemResult(
                index,
                item.kind,
                item.occurred_on,
                None,
                cash=None if sale is None else ("linked" if link else "posted"),
                transaction_id=link,
                event_id=recorded.split.id,
            ),
            item.occurred_on,
        )
    if any(
        v is not None for v in (item.split_numerator, item.split_denominator, item.cash_in_lieu)
    ):
        raise LedgerError("split_numerator, split_denominator and cash_in_lieu apply to a split")
    if item.quantity is None:
        raise LedgerError(f"a {item.kind} needs a quantity")
    written = holdings._record(
        session,
        account,
        position,
        kind=item.kind,
        occurred_on=item.occurred_on,
        quantity=item.quantity,
        price=item.price,
        fees=item.fees,
        cost_basis=item.cost_basis,
        note=item.note,
        source_note=item.source_note,
        replaces=item.replaces,
        token=token,
        today=today,
        proceeds_to=item.proceeds_to,
        funded_from=item.funded_from,
        settle_on=item.settle_on,
        transaction_id=link,
        force_cash=item.force_cash,
        allocation=allocation,
        lot=item.lot,
        unallocated=item.unallocated,
        gross_quantity=item.gross_quantity,
        withheld_quantity=item.withheld_quantity,
        link_lot=item.link_lot,
        batch=True,
    )
    event = written.event
    cash = None
    if event.transaction_id is not None:
        cash = "linked" if link is not None else "posted"
    lot = "opened" if written.lot is not None else ("linked" if written.linked else None)
    return (
        ItemResult(
            index,
            item.kind,
            item.occurred_on,
            Decimal(event.quantity),
            cash=cash,
            transaction_id=link,
            lot=lot,
            dispositions=len(written.dispositions),
            event_id=event.id,
        ),
        written.project_from or item.occurred_on,
    )


def _vest(
    session: Session,
    account: Account,
    position: Position,
    index: int,
    item: BatchItem,
    *,
    token: ApiToken | None,
    today: date,
) -> tuple[ItemResult, date]:
    """A vest of an award (``record_vest``'s rules), on this position."""
    if item.kind != core.VEST:
        raise LedgerError("award applies to a vest")
    if item.gross_quantity is None:
        raise LedgerError("a vest of an award needs its gross_quantity")
    found = awards.resolve_award(session, award=item.award or "", account=str(account.id))
    if found.symbol != position.symbol:
        raise LedgerError(
            f"the award is for {found.symbol}; this batch records {position.symbol} events"
        )
    spec = item.lot
    outcome = awards.record_vest(
        session,
        award=str(found.id),
        account=str(account.id),
        vest_date=item.occurred_on,
        ordinal=item.ordinal,
        gross_quantity=item.gross_quantity,
        withheld_quantity=item.withheld_quantity or Decimal(0),
        net_quantity=item.quantity,
        fmv=item.price,
        lot=item.link_lot,
        lot_ref=spec.external_ref if spec is not None else None,
        plan=spec.plan if spec is not None else None,
        note=item.note,
        source_note=item.source_note,
        token=token,
        today=today,
        batch=True,
    )
    lot = None
    if outcome.lot_id is not None:
        lot = "linked" if outcome.linked else "opened"
    return (
        ItemResult(
            index,
            item.kind,
            item.occurred_on,
            outcome.net,
            lot=lot,
            vest="already_recorded" if outcome.already_recorded else "recorded",
            event_id=outcome.event_id,
        ),
        item.occurred_on,
    )


def _summary(results: Sequence[ItemResult]) -> dict[str, Any]:
    kinds = Counter(r.kind for r in results)
    dates = [r.occurred_on for r in results]
    return {
        "items": len(results),
        "counts": dict(sorted(kinds.items())),
        "first_date": min(dates).isoformat() if dates else None,
        "last_date": max(dates).isoformat() if dates else None,
        "cash_posted": sum(1 for r in results if r.cash == "posted"),
        "cash_linked": sum(1 for r in results if r.cash == "linked"),
        "lots_opened": sum(1 for r in results if r.lot == "opened"),
        "lots_linked": sum(1 for r in results if r.lot == "linked"),
        "dispositions": sum(r.dispositions for r in results),
        "vests": sum(1 for r in results if r.vest == "recorded"),
    }


def _item_on(items: Sequence[BatchItem], order: Sequence[int], day: date | None) -> int | None:
    """The first item, in the order applied, dated ``day``."""
    if day is None:
        return None
    return next((i for i in order if items[i].occurred_on == day), None)


def record(
    session: Session,
    batch: BatchIn,
    *,
    dry_run: bool = True,
    expect_hash: str | None = None,
    token: ApiToken | None,
    today: date | None = None,
) -> Outcome:
    """Preview (``dry_run``) or commit a batch (decision 368). A dry run
    answers a refusal in its ``refusal``; a commit raises it
    (``BatchRefused``), or ``BatchStale`` when the hash is not
    ``expect_hash``. The caller commits the session."""
    today = today or clock.ledger_today()
    _validate(batch)
    account_id, symbol, position_id = _target(session, batch)
    # The symbol before the account (#415, decision 340): a new position.
    projection.share_symbols(session, [symbol])
    account = projection.lock_account(session, account_id)
    position: Position | None
    if position_id is not None:
        position = holdings.get_position(session, position_id)
        session.refresh(position)
    else:
        position = holdings.open_position(session, account.id, symbol)
    whole, content = _canonical(account, symbol, batch)
    request_hash = _request_hash(whole, position.id if position is not None else None)
    # An earlier commit answers before anything else is checked: a retry
    # after the position closed, or the account's source changed, still
    # gets the first answer. Only that position's commit is its answer.
    if position is not None:
        existing = session.execute(
            select(HoldingsCapture).where(
                HoldingsCapture.account_id == account.id,
                HoldingsCapture.kind == KIND,
                HoldingsCapture.request_hash == request_hash,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return _from_record(existing, dry_run=dry_run)
    holdings.require_manual(account)
    if position is not None and position.closed_at is not None:
        raise holdings._closed(position)
    state = _state(session, account, position)
    existed = position.id if position is not None else None
    if not dry_run:
        # Raw-first: the verbatim request before anything it records.
        raw = RawFetch(
            connection_id=None,
            source=captures.RAW_SOURCE,
            content_hash=hashlib.sha256(whole.encode()).hexdigest(),
            payload_enc=crypto.encrypt(whole),
        )
        session.add(raw)
        session.flush()
    order = sorted(range(len(batch.items)), key=lambda i: batch.items[i].occurred_on)
    results: list[ItemResult] = []
    refusal: Refusal | None = None
    starts: list[date] = []
    savepoint = session.begin_nested()
    try:
        # The account's own days are read once: nothing here moves its sets.
        with _dry(session, dry_run), held.memo(session):
            if position is None:
                position = holdings._new_position(
                    session,
                    account,
                    symbol=symbol,
                    name=None,
                    opened_on=batch.items[order[0]].occurred_on,
                    token=token,
                )
            for i in order:
                try:
                    result, start = _apply(
                        session, account, position, i, batch.items[i], token=token, today=today
                    )
                except LedgerError as exc:
                    refusal = _refusal(i, exc)
                    break
                results.append(result)
                starts.append(start)
            held_after: Decimal | None = None
            if refusal is None:
                try:
                    timeline = holdings._check_timeline(session, position)
                    holdings._check_no_overlap(session, account, position, today=today)
                    held_after = timeline.quantity_on(today)
                except LedgerError as exc:
                    day = getattr(exc, "day", None)
                    refusal = _refusal(
                        _item_on(batch.items, order, day if isinstance(day, date) else None), exc
                    )
    except BaseException:
        savepoint.rollback()
        raise
    results.sort(key=lambda r: r.item)
    plan_hash = (
        None
        if refusal is not None
        else captures.keyed(
            json.dumps(
                {
                    "request": request_hash,
                    "state": state,
                    "results": [r.hashed() for r in results],
                },
                sort_keys=True,
                default=str,
            )
        )
    )
    summary = _summary(results)
    if dry_run or refusal is not None:
        savepoint.rollback()
        if refusal is not None and not dry_run:
            raise BatchRefused(refusal)
        return Outcome(
            dry_run=True,
            applied=False,
            retry=False,
            plan_hash=plan_hash,
            position_id=existed,
            capture_id=None,
            summary=summary,
            results=tuple(replace(r, event_id=None) for r in results),
            refusal=refusal,
        )
    assert plan_hash is not None and position is not None
    if plan_hash != expect_hash:
        savepoint.rollback()
        raise BatchStale(plan_hash)
    savepoint.commit()
    projection.project_account(session, account, from_date=min(starts), today=today)
    captured_at = session.execute(select(func.now())).scalar_one()
    stored = {
        "summary": summary,
        "position_id": str(position.id),
        "quantity_held": plain(held_after) if held_after is not None else None,
        "items": [r.stored() for r in results],
    }
    record_row = HoldingsCapture(
        account_id=account.id,
        kind=KIND,
        as_of=max(r.occurred_on for r in results),
        captured_at=captured_at,
        completeness=captures.PARTIAL,
        symbols=[symbol],
        request_hash=_request_hash(whole, position.id),
        content_hash=captures.keyed(content),
        plan_hash=plan_hash,
        repeat_of=None,
        raw_fetch_id=raw.id,
        source_note=batch.note,
        result=stored,
        origin=holdings._lot_origin(token),
        actor_token_id=token.id if token else None,
    )
    session.add(record_row)
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="position.batch",
        entity_type="position",
        entity_id=position.id,
        after={
            "capture_id": str(record_row.id),
            "plan_hash": plan_hash,
            "note": batch.note,
            **summary,
            "quantity_held": stored["quantity_held"],
        },
    )
    events.emit(
        session,
        type_="position.updated",
        entity_type="position",
        entity_id=position.id,
        payload=holdings._event_payload(
            account,
            position,
            change="batch",
            events=summary["items"],
            first=summary["first_date"],
            last=summary["last_date"],
            quantity_held=stored["quantity_held"],
        ),
    )
    return Outcome(
        dry_run=False,
        applied=True,
        retry=False,
        plan_hash=plan_hash,
        position_id=position.id,
        capture_id=record_row.id,
        summary=summary,
        results=tuple(results),
        quantity_held=held_after,
    )


def _from_record(row: HoldingsCapture, *, dry_run: bool) -> Outcome:
    """The first commit's answer, for the exact request again."""
    stored = row.result
    kept = stored.get("quantity_held")
    return Outcome(
        dry_run=dry_run,
        applied=False,
        retry=True,
        plan_hash=row.plan_hash,
        position_id=uuid.UUID(stored["position_id"]),
        capture_id=row.id,
        summary=dict(stored["summary"]),
        results=tuple(ItemResult.from_stored(r) for r in stored["items"]),
        quantity_held=Decimal(kept) if kept is not None else None,
    )


def page(
    outcome: Outcome, offset: int | None, size: int = DETAIL_PAGE
) -> tuple[list[ItemResult], int | None]:
    """The per-item detail from ``offset`` (none without one), and the next
    offset when more follow."""
    if offset is None:
        return [], None
    if offset < 0:
        raise LedgerError("detail_offset is 0 or more")
    chunk = list(outcome.results[offset : offset + size])
    following = offset + size
    return chunk, following if following < len(outcome.results) else None
