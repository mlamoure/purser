"""Lots of a position, on a hand-tracked account or one whose holdings come
from the feed (decision 327): reads, the void and the basis correction
(DESIGN section 8, issue #393, decision 107).

The correction paths, all audited, all under the account lock:

- A lot opened by an event goes with that event: reverse it
  (``reverse_position_event``), refused while a disposal still draws on the
  lot — reverse those disposals first, then record them again.
- A lot adopted from a capture is voided (``void_lot``), refused while a
  live disposal draws on it, while an award vest is linked to it, or while a
  standing buy records its purchase (decision 167). Record
  the right lot again with a new capture (a new captured_at: the exact same
  request is a retry and writes nothing).
- A basis that was wrong is corrected in place (``correct_basis``) only
  while the lot has no live dispositions (their basis was computed from it);
  otherwise reverse them first.
"""

import uuid
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased

from purser import audit, clock, events
from purser import ledger as ledger_service
from purser.core import holdings as core
from purser.core import lots as core_lots
from purser.decimals import plain
from purser.holdings import held, lotbook, overlay, projection
from purser.holdings import service as holdings
from purser.ledger import LedgerError, NotFoundError
from purser.models import (
    Account,
    ApiToken,
    Award,
    AwardVest,
    HoldingsCapture,
    Lot,
    LotDisposition,
    Position,
    PositionEvent,
)

STATUSES = ("open", "closed", "voided", "reversed", "all")
MAX_PAGE = 200


@dataclass(frozen=True)
class LotView:
    lot: Lot
    status: str  # open | closed | voided | reversed
    remaining: Decimal
    remaining_basis: Decimal | None
    dispositions: int  # live ones
    award_vest_id: uuid.UUID | None
    # The standing buy that records this captured lot's purchase (decision
    # 167): its id, date and cash row.
    linked_by: "BuyLink | None" = None
    current_basis_per_share: Decimal | None = None
    opened_quantity: Decimal | None = None
    award_plan: str | None = None
    award_plan_set_by_person: bool = False  # the award's name is the person's


@dataclass(frozen=True)
class BuyLink:
    event_id: uuid.UUID
    occurred_on: date
    transaction_id: uuid.UUID | None
    quantity: Decimal


@dataclass(frozen=True)
class Freshness:
    """When the broker's lots were last observed (capture freshness),
    distinct from the price's date (quote freshness)."""

    capture_id: uuid.UUID
    as_of: date
    captured_at: str
    completeness: str


@dataclass(frozen=True)
class LotSummary:
    position: Position
    quantity: Decimal
    tracks_lots: bool
    open_lots: int
    lots_quantity: Decimal
    unallocated: Decimal
    basis_known: Decimal
    basis_unknown_quantity: Decimal
    cost_basis: Decimal | None
    freshness: Freshness | None
    # Lots beyond the count (a feed whose count fell before the broker's
    # closed lots are captured) and where the count comes from (#1324).
    over_count: Decimal = Decimal(0)
    count_source: str = "events"  # events | feed


@dataclass(frozen=True)
class LotPage:
    summary: LotSummary
    lots: list[LotView]
    total: int
    next_cursor: str | None
    # Every open lot of the position, whatever the page: what the lot rows
    # add up to (#1324).
    open_lots: tuple[LotView, ...] = ()


def book_of(session: Session, position: Position) -> tuple[list[core.Event], core_lots.Book]:
    facts = [
        projection.event_fact(r)
        for r in projection.position_events(session, [position.id]).get(position.id, [])
    ]
    loaded = lotbook.load(session, [position.id]).get(position.id)
    return facts, lotbook.book(loaded, facts)


def acquired_factors(session: Session, position_ids: list[uuid.UUID]) -> dict[uuid.UUID, Fraction]:
    """Each live lot's ``Book.acquired_factor`` across these positions: the
    splits between its acquisition day and the day it counts from."""
    events = projection.position_events(session, position_ids)
    loaded = lotbook.load(session, position_ids)
    out: dict[uuid.UUID, Fraction] = {}
    for pid in position_ids:
        facts = [projection.event_fact(row) for row in events.get(pid, [])]
        book = lotbook.book(loaded.get(pid), facts)
        for lot in book.lots:
            out[lot.id] = book.acquired_factor(lot)
    return out


def open_lot_counts(
    session: Session, position_ids: list[uuid.UUID], *, today: date
) -> dict[uuid.UUID, int]:
    """Count open lots for a holdings table in a bounded number of reads."""
    loaded = lotbook.load(session, position_ids)
    events_by_position = projection.position_events(session, list(loaded))
    counts = {}
    for position_id, rows in loaded.items():
        book = lotbook.book(
            rows, [projection.event_fact(e) for e in events_by_position.get(position_id, [])]
        )
        counts[position_id] = _open_count(book, today)
    return counts


def _open_count(book: core_lots.Book, today: date) -> int:
    return sum(1 for lot in book.counted(today) if book.remaining(lot, today) > 0)


def freshness(session: Session, account_id: uuid.UUID, symbol: str) -> Freshness | None:
    row = session.execute(
        select(HoldingsCapture)
        .where(
            HoldingsCapture.account_id == account_id,
            HoldingsCapture.kind == "lots",
            HoldingsCapture.symbols.contains([symbol]),
        )
        .order_by(HoldingsCapture.as_of.desc(), HoldingsCapture.captured_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        return None
    return Freshness(row.id, row.as_of, row.captured_at.isoformat(), row.completeness)


def summary(session: Session, position: Position, *, today: date | None = None) -> LotSummary:
    today = today or clock.ledger_today()
    facts, book = book_of(session, position)
    return _summarize(session, position, facts, book, today)


def _summarize(
    session: Session, position: Position, facts: list[core.Event], book: core_lots.Book, today: date
) -> LotSummary:
    quantity, source = count_on(session, position, facts, today)
    basis = core_lots.position_basis(book, today, quantity)
    tracks = bool(book.counted(today))
    return LotSummary(
        position=position,
        quantity=quantity,
        tracks_lots=tracks,
        open_lots=_open_count(book, today),
        lots_quantity=basis.lots_quantity,
        unallocated=basis.unallocated if tracks else quantity,
        basis_known=basis.known,
        basis_unknown_quantity=basis.unknown_quantity,
        cost_basis=basis.basis if tracks else None,
        freshness=freshness(session, position.account_id, position.symbol),
        over_count=basis.over_count,
        count_source=source,
    )


def count_on(
    session: Session, position: Position, facts: list[core.Event], day: date
) -> tuple[Decimal, str]:
    """The position's share count on ``day`` and where it comes from: the
    feed's set on an account whose holdings come from the feed (decision
    364), else its events."""
    account = session.get(Account, position.account_id)
    assert account is not None
    if held.feeds_count(account):
        return held.quantity_on(session, position, day), "feed"
    return core.Timeline(core.quantity_timeline(facts)).quantity_on(day), "events"


def with_line_costs(
    session: Session, account_id: uuid.UUID, rows: list[Any], day: date
) -> list[Any]:
    """``rows`` (``overlay.Holding``) with each one's cost source, and a feed
    row's cost from its position's lots when they hold every share the
    feed reports of its symbol (``line_cost``, decision 365). A symbol the
    set lists on more than one row keeps the feed's figures on each: the
    summary sums them into one line and applies the rule there."""
    if not rows:
        return rows
    account = session.get(Account, account_id)
    assert account is not None
    positions: dict[str, Position] = {}
    if held.feeds_count(account):
        positions = {
            p.symbol: p
            for p in session.execute(
                select(Position).where(
                    Position.account_id == account_id, Position.closed_at.is_(None)
                )
            ).scalars()
        }
    ids = {p.id for p in positions.values()} | {r.position_id for r in rows if r.position_id}
    events = projection.position_events(session, list(ids)) if ids else {}
    books = lotbook.books(
        session, {pid: [projection.event_fact(e) for e in events.get(pid, [])] for pid in ids}
    )
    per_symbol: dict[str, int] = {}
    for row in rows:
        if row.source == "feed":
            symbol = overlay.normalized(row.symbol)
            if symbol is not None:
                per_symbol[symbol] = per_symbol.get(symbol, 0) + 1
    out = []
    for row in rows:
        if row.source != "feed":
            book = books.get(row.position_id) if row.position_id else None
            tracked = book is not None and bool(book.counted(day))
            source = None if row.cost_basis is None else ("lots" if tracked else "average")
            out.append(replace(row, cost_source=source))
            continue
        symbol = overlay.normalized(row.symbol)
        position = positions.get(symbol) if symbol is not None else None
        if position is not None and per_symbol.get(symbol or "") == 1:
            cost, source = line_cost(
                books.get(position.id), day, row.quantity or Decimal(0), row.cost_basis
            )
            out.append(replace(row, cost_basis=cost, cost_source=source))
        else:
            out.append(replace(row, cost_source="feed" if row.cost_basis is not None else None))
    return out


def line_cost(
    book: core_lots.Book | None, day: date, quantity: Decimal, feed_cost: Decimal | None
) -> tuple[Decimal | None, str | None]:
    """A feed line's cost and where it comes from (decision 365): its lots'
    remaining basis when the counted lots hold exactly the feed's count and
    every lot's basis is known, else the feed's own (decision 339)."""
    if book is not None and book.counted(day):
        basis = core_lots.position_basis(book, day, quantity).basis
        if basis is not None:
            return basis, "lots"
    return feed_cost, "feed" if feed_cost is not None else None


def _views(
    session: Session,
    position: Position,
    *,
    history: tuple[list[core.Event], core_lots.Book] | None = None,
) -> list[LotView]:
    return _views_over_positions(
        session, {position.id: history or book_of(session, position)}, clock.ledger_today()
    )


def _views_over_positions(
    session: Session,
    histories: dict[uuid.UUID, tuple[list[core.Event], core_lots.Book]],
    today: date,
) -> list[LotView]:
    reversed_events = {
        event.reverses_id
        for facts, _book in histories.values()
        for event in facts
        if event.reverses_id is not None
    }
    rows = list(
        session.execute(
            select(Lot)
            .where(Lot.position_id.in_(histories))
            .order_by(Lot.acquired_on, Lot.ordinal, Lot.created_at, Lot.id)
        ).scalars()
    )
    if not rows:
        return []
    vests = {
        vest.lot_id: (vest, plan, named)
        for vest, plan, named in session.execute(
            select(AwardVest, Award.plan, Award.plan_set_by_person)
            .join(Award, Award.id == AwardVest.award_id)
            .where(AwardVest.lot_id.in_([r.id for r in rows]))
        )
    }
    links = _buy_links(session, [r.id for r in rows])
    live = {lot.id: lot for _facts, book in histories.values() for lot in book.lots}
    out: list[LotView] = []
    for row in rows:
        _facts, book = histories[row.position_id]
        fact = live.get(row.id)
        vest, award_plan, award_named = vests.get(row.id, (None, None, False))
        link = links.get(row.id)
        per_share = None
        if row.opened_by_event_id is not None and row.opened_by_event_id in reversed_events:
            status, left, left_basis, count = "reversed", Decimal(0), None, 0
        elif row.voided_at is not None:
            status, left, left_basis, count = "voided", Decimal(0), None, 0
        elif fact is None:
            status, left, left_basis, count = "reversed", Decimal(0), None, 0
        else:
            left = book.remaining(fact, today)
            left_basis = book.remaining_basis(fact, today)
            per_share = book.per_share(fact, today)
            count = len(book.of(fact.id))
            status = "open" if left > 0 else "closed"
        opened_quantity = None
        if row.opened_by_event_id is not None:
            opened_quantity = row.quantity
        elif link is not None:
            opened_quantity = link.quantity
        elif vest is not None:
            opened_quantity = vest.vested_net
        out.append(
            LotView(
                row,
                status,
                left,
                left_basis,
                count,
                vest.id if vest else None,
                link,
                per_share,
                opened_quantity,
                award_plan,
                bool(award_named),
            )
        )
    return out


def _buy_links(session: Session, lot_ids: list[uuid.UUID]) -> dict[uuid.UUID, BuyLink]:
    """The standing buy linking each of these lots, if any (decision 167)."""
    if not lot_ids:
        return {}
    reversal = aliased(PositionEvent)
    return {
        lot_id: BuyLink(event_id, occurred_on, transaction_id, quantity)
        for lot_id, event_id, occurred_on, transaction_id, quantity in session.execute(
            select(
                PositionEvent.links_lot_id,
                PositionEvent.id,
                PositionEvent.occurred_on,
                PositionEvent.transaction_id,
                PositionEvent.quantity,
            ).where(
                PositionEvent.links_lot_id.in_(lot_ids),
                ~exists().where(reversal.reverses_id == PositionEvent.id),
            )
        )
        if lot_id is not None
    }


def list_lots(
    session: Session,
    position_id: uuid.UUID,
    *,
    status: str = "open",
    limit: int = 50,
    cursor: str | None = None,
    today: date | None = None,
    show_closed: bool = False,
) -> LotPage:
    if status not in STATUSES:
        raise LedgerError(f"status must be one of: {', '.join(STATUSES)}")
    if not 1 <= limit <= MAX_PAGE:
        raise LedgerError(f"limit must be between 1 and {MAX_PAGE}")
    try:
        offset = int(cursor) if cursor else 0
    except ValueError as exc:
        raise LedgerError("cursor is the next_cursor of a previous page") from exc
    if offset < 0:
        raise LedgerError("cursor is the next_cursor of a previous page")
    today = today or clock.ledger_today()
    position = holdings.get_position(session, position_id)
    ids = [position_id]
    if show_closed:
        ids.extend(
            session.scalars(
                select(Position.id).where(
                    Position.account_id == position.account_id,
                    Position.symbol == position.symbol,
                    Position.id != position_id,
                    Position.closed_at.is_not(None),
                )
            )
        )
    event_rows = projection.position_events(session, ids)
    loaded = lotbook.load(session, ids)
    histories = {}
    for pid in ids:
        facts = [projection.event_fact(row) for row in event_rows.get(pid, [])]
        histories[pid] = (facts, lotbook.book(loaded.get(pid), facts))
    views = _views_over_positions(session, histories, today)
    open_lots = tuple(v for v in views if v.status == "open" and v.lot.position_id == position_id)
    if show_closed:
        views = [
            v
            for v in views
            if v.status == "closed" or (v.status == "open" and v.lot.position_id == position_id)
        ]
    elif status != "all":
        views = [v for v in views if v.status == status]
    page = views[offset : offset + limit]
    nxt = offset + limit
    return LotPage(
        summary=_summarize(session, position, *histories[position_id], today),
        lots=page,
        total=len(views),
        next_cursor=str(nxt) if nxt < len(views) else None,
        open_lots=open_lots,
    )


def get_lot(session: Session, lot_id: uuid.UUID) -> Lot:
    lot = session.get(Lot, lot_id)
    if lot is None:
        raise NotFoundError(f"lot {lot_id} not found")
    return lot


@dataclass(frozen=True)
class LotDetail:
    view: LotView
    dispositions: list[tuple[LotDisposition, bool]]  # (row, live)


def lot_detail(session: Session, lot_id: uuid.UUID) -> LotDetail:
    lot = get_lot(session, lot_id)
    position = holdings.get_position(session, lot.position_id)
    facts, book = book_of(session, position)
    views = _views(session, position, history=(facts, book))
    view = next(v for v in views if v.lot.id == lot.id)
    live = {d.id for d in book.disposals}  # keyed by row (decision 366)
    rows = list(
        session.execute(
            select(LotDisposition)
            .where(LotDisposition.lot_id == lot.id)
            .order_by(LotDisposition.disposed_on, LotDisposition.created_at)
        ).scalars()
    )
    return LotDetail(view, [(d, d.id in live) for d in rows])


def resolve_lot(session: Session, position: Position, ref: str) -> uuid.UUID:
    """A lot of ``position`` named by its id or by its broker reference
    (compared by blind index, so the reference never needs to be shown)."""
    try:
        lot_id = uuid.UUID(ref)
    except ValueError:
        found = session.execute(
            select(Lot.id).where(
                Lot.position_id == position.id,
                Lot.external_ref_bidx == holdings.checked(lotbook.ref_index, ref),
                Lot.voided_at.is_(None),
            )
        ).scalar_one_or_none()
        if found is None:
            raise LedgerError(f"{position.symbol} has no live lot with that reference") from None
        return found
    lot = session.get(Lot, lot_id)
    if lot is None or lot.position_id != position.id:
        raise LedgerError(f"lot {lot_id} is not a lot of this {position.symbol} position")
    return lot_id


def counted_start(session: Session, position: Position, lot: Lot) -> date:
    """The first day the lots timeline counts ``lot``: its stored
    ``effective_on``, or, while a standing buy links it, that buy's date
    (decision 167). A change to the lot re-projects from here, so the stored
    holdings history never keeps an old figure for the days in between."""
    _facts, book = book_of(session, position)
    fact = book.lot(lot.id)
    return min(lot.effective_on, fact.effective_on) if fact is not None else lot.effective_on


def _lock_lot(session: Session, lot_id: uuid.UUID) -> tuple[Account, Position, Lot]:
    lot = get_lot(session, lot_id)
    account, position = holdings.lock_position(session, lot.position_id, lots_only=True)
    session.refresh(lot)
    return account, position, lot


def _live_disposal_events(session: Session, position: Position, lot: Lot) -> list[uuid.UUID]:
    """The live dispositions drawing on ``lot``: each sale's or transfer
    out's event, and each closed lot's own row (decision 366), keyed by id."""
    _facts, book = book_of(session, position)
    found: set[uuid.UUID] = set()
    for d in book.of(lot.id):
        key = d.event_id or d.id
        if key is not None:
            found.add(key)
    return sorted(found)


def closed_records(session: Session, position: Position) -> list[LotDisposition]:
    """The closed lots a capture recorded with no lot (decision 366), oldest
    sale first, voided ones included (read-only history)."""
    return list(
        session.execute(
            select(LotDisposition)
            .where(
                LotDisposition.position_id == position.id,
                LotDisposition.capture_id.is_not(None),
                LotDisposition.lot_id.is_(None),
            )
            .order_by(LotDisposition.disposed_on, LotDisposition.created_at)
        ).scalars()
    )


def void_closed(
    session: Session,
    *,
    disposition_id: uuid.UUID,
    note: str | None,
    token: ApiToken | None,
    today: date | None = None,
) -> LotDisposition:
    """Void a closed lot a capture recorded (decision 366): it counts for
    nothing from now on, stays as read-only history, and the lot it drew on
    has its shares back. Capturing the same row again records it afresh."""
    today = today or clock.ledger_today()
    row = session.get(LotDisposition, disposition_id)
    if row is None:
        raise NotFoundError(f"closed lot {disposition_id} not found")
    if row.capture_id is None:
        raise LedgerError(
            f"disposition {row.id} is a sale's or transfer out's: reverse its event "
            "(reverse_position_event) instead"
        )
    account, position = holdings.lock_position(session, row.position_id, lots_only=True)
    session.refresh(row)
    if row.voided_at is not None:
        raise LedgerError(f"closed lot {row.id} is already voided")
    row.voided_at = func.now()
    session.flush()
    holdings._check_timeline(session, position)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="lot.disposition_void",
        entity_type="lot_disposition",
        entity_id=row.id,
        before={"status": "live"},
        after={
            "status": "voided",
            "note": note or None,
            "position_id": str(position.id),
            "lot_id": str(row.lot_id) if row.lot_id else None,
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
            change="closed_lot_void",
            lot_id=str(row.lot_id) if row.lot_id else None,
        ),
    )
    projection.project_account(session, account, from_date=row.disposed_on, today=today)
    return row


def void_lot(
    session: Session,
    *,
    lot_id: uuid.UUID,
    note: str | None,
    token: ApiToken | None,
    today: date | None = None,
) -> Lot:
    """Void a lot adopted from a capture (decision 107): it stops counting,
    is kept read-only for history, and its reference is free again."""
    today = today or clock.ledger_today()
    account, position, lot = _lock_lot(session, lot_id)
    if lot.voided_at is not None:
        raise LedgerError(f"lot {lot.id} is already voided")
    if lot.opened_by_event_id is not None:
        raise LedgerError(
            f"lot {lot.id} was opened by event {lot.opened_by_event_id}; reverse that event "
            "(reverse_position_event) to remove it"
        )
    disposing = _live_disposal_events(session, position, lot)
    if disposing:
        raise holdings.LotRuleError(
            "lot_has_dispositions",
            f"lot {lot.id} is drawn on by {len(disposing)} event(s) "
            f"({', '.join(str(e) for e in disposing)}); reverse them first, then void the lot "
            "and record them again against the right lots",
        )
    linked = session.execute(select(AwardVest.id).where(AwardVest.lot_id == lot.id)).first()
    if linked is not None:
        raise holdings.LotRuleError(
            "lot_linked_to_vest",
            f"award vest {linked[0]} is linked to lot {lot.id}; set that vest back to "
            "scheduled first (PATCH /award-vests/{id})",
        )
    buy = holdings.live_buy_link(session, lot.id)
    if buy is not None:
        raise holdings.LotRuleError(
            "lot_linked_to_buy",
            f"buy {buy.id} records the purchase of lot {lot.id}; reverse that buy first "
            "(reverse_position_event), then void the lot",
        )
    start = counted_start(session, position, lot)
    lot.voided_at = func.now()
    lot.void_note = note or None
    lot.voided_by_token_id = token.id if token else None
    session.flush()
    holdings._check_timeline(session, position)
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="lot.void",
        entity_type="lot",
        entity_id=lot.id,
        before={"status": "live", "quantity": plain(lot.quantity)},
        after={"status": "voided", "note": lot.void_note, "position_id": str(position.id)},
    )
    events.emit(
        session,
        type_="position.updated",
        entity_type="position",
        entity_id=position.id,
        payload=holdings._event_payload(account, position, change="lot_voided", lot_id=str(lot.id)),
    )
    projection.project_account(session, account, from_date=start, today=today)
    return lot


def name_lot(
    session: Session,
    *,
    lot_id: uuid.UUID,
    plan: str | None,
    note: str | None = None,
    token: ApiToken | None,
) -> Lot:
    """Set or clear a lot's plan label (decision 337): the label becomes the
    person's, and a later capture keeps it. Only the label changes: the lot's
    capture identity (``plan_bidx``, set once) stays, so the broker's next
    capture still matches the lot. A voided lot is read-only. ``note`` is the
    change's note, kept in its audit row like a basis correction's."""
    account, position, lot = _lock_lot(session, lot_id)
    if lot.voided_at is not None:
        raise LedgerError(f"lot {lot.id} is voided (read-only)")
    before = {"plan": "set" if lot.plan else None, "plan_set_by_person": lot.plan_set_by_person}
    lot.plan = holdings.checked(lotbook.person_plan, plan)
    lot.plan_set_by_person = True
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="lot.plan",
        entity_type="lot",
        entity_id=lot.id,
        before=before,
        # The label is narrative (encrypted at rest): set or cleared only.
        after={
            "plan": "set" if lot.plan else None,
            "plan_set_by_person": True,
            "note": note or None,
        },
    )
    events.emit(
        session,
        type_="position.updated",
        entity_type="position",
        entity_id=position.id,
        payload=holdings._event_payload(account, position, change="lot_plan", lot_id=str(lot.id)),
    )
    return lot


def correct_basis(
    session: Session,
    *,
    lot_id: uuid.UUID,
    basis_per_share: Decimal | None,
    cost_basis: Decimal | None,
    note: str | None,
    token: ApiToken | None,
    today: date | None = None,
) -> Lot:
    """Set or correct a lot's basis while nothing has drawn on it. Both None
    sets it back to unknown."""
    today = today or clock.ledger_today()
    account, position, lot = _lock_lot(session, lot_id)
    if lot.voided_at is not None:
        raise LedgerError(f"lot {lot.id} is voided (read-only)")
    disposing = _live_disposal_events(session, position, lot)
    if disposing:
        raise holdings.LotRuleError(
            "basis_locked",
            f"lot {lot.id} is drawn on by {len(disposing)} event(s) whose basis came from it; "
            "reverse them, correct the basis, and record them again",
        )
    try:
        basis = core_lots.normalize_basis(Decimal(lot.quantity), basis_per_share, cost_basis)
    except (core_lots.LotError, ValueError) as exc:
        raise LedgerError(str(exc)) from exc
    before = {
        "basis_per_share": plain(lot.basis_per_share) if lot.basis_per_share is not None else None,
        "cost_basis": str(lot.cost_basis) if lot.cost_basis is not None else None,
    }
    start = counted_start(session, position, lot)
    lot.basis_per_share = basis.basis_per_share
    lot.cost_basis = basis.cost_basis
    lot.basis_source = basis.source
    session.flush()
    audit.record(
        session,
        actor_token_id=token.id if token else None,
        action="lot.basis",
        entity_type="lot",
        entity_id=lot.id,
        before=before,
        after={
            "basis_per_share": plain(basis.basis_per_share) if basis.basis_per_share else None,
            "cost_basis": str(basis.cost_basis) if basis.cost_basis is not None else None,
            "note": note or None,
            "change": "correct_basis",
        },
    )
    events.emit(
        session,
        type_="position.updated",
        entity_type="position",
        entity_id=position.id,
        payload=holdings._event_payload(account, position, change="lot_basis", lot_id=str(lot.id)),
    )
    projection.project_account(session, account, from_date=start, today=today)
    return lot


@dataclass(frozen=True)
class UnrealizedByTerm:
    """A position's unrealized gain split by term on a day: its lots held a
    year or less (``short``) and the rest (``long``). A term is None when
    one of its lots has no known gain (no basis, no value), and both are
    None when shares sit outside every lot: their term is unknown, so either
    total would be a guess. A term with no lots, all shares in lots, is
    zero."""

    short: Decimal | None
    long: Decimal | None


@dataclass(frozen=True)
class OpenLot:
    """One counted lot with shares left on a day, valued at its position's
    close: its remaining shares and basis (None unknown), value (None with no
    close), gain (None unless both are known), its term on that day and the
    day it is long from (the day after its anniversary, ``core.lots.term``)."""

    lot_id: uuid.UUID
    acquired_on: date
    long_from: date
    quantity: Decimal
    cost_basis: Decimal | None
    value: Decimal | None
    gain: Decimal | None
    term: str


@dataclass(frozen=True)
class OpenLots:
    """A position's open lots on a day, and its share count then (the feed's
    on an account whose holdings come from it, else its events'):
    ``covered`` is what the lots hold, so shares outside every lot are
    ``quantity - covered`` and lots beyond the count ``covered - quantity``."""

    position_id: uuid.UUID
    quantity: Decimal
    covered: Decimal
    lots: list[OpenLot]

    @property
    def not_in_lot(self) -> Decimal:
        return max(self.quantity - self.covered, Decimal(0))

    @property
    def over_count(self) -> Decimal:
        return max(self.covered - self.quantity, Decimal(0))


def open_lot_rows(
    session: Session, closes: dict[uuid.UUID, core.PricePoint | None], *, today: date
) -> dict[uuid.UUID, OpenLots]:
    """For each position in ``closes`` that holds open lots on ``today``,
    each lot valued at the position's close, less its remaining basis, with
    its term from its acquired date (#1346): the loop the Holdings tab's
    term split (``unrealized_by_term``) and the Tax tab read. A position
    with no open lot is left out. Bounded reads for any number of
    positions."""
    ids = list(closes)
    if not ids:
        return {}
    loaded = lotbook.load(session, ids)
    event_rows = projection.position_events(session, ids)
    counts = _feed_counts(session, ids, today)
    out: dict[uuid.UUID, OpenLots] = {}
    for position_id in ids:
        facts = [projection.event_fact(row) for row in event_rows.get(position_id, [])]
        book = lotbook.book(loaded.get(position_id), facts)
        held = [lot for lot in book.counted(today) if book.remaining(lot, today) > 0]
        if not held:
            continue
        quantity = counts.get(position_id)
        if quantity is None:
            quantity = core.Timeline(core.quantity_timeline(facts)).quantity_on(today)
        rows = []
        for lot in held:
            left = book.remaining(lot, today)
            basis = book.remaining_basis(lot, today)
            value = core.valued(left, closes[position_id]).value
            rows.append(
                OpenLot(
                    lot_id=lot.id,
                    acquired_on=lot.acquired_on,
                    long_from=core_lots.anniversary(lot.acquired_on) + timedelta(days=1),
                    quantity=left,
                    cost_basis=basis,
                    value=value,
                    gain=core.unrealized_gain(value, basis),
                    term=core_lots.term(lot.acquired_on, today),
                )
            )
        out[position_id] = OpenLots(position_id, quantity, book.covered(today), rows)
    return out


def unrealized_by_term(
    session: Session, closes: dict[uuid.UUID, core.PricePoint | None], *, today: date
) -> dict[uuid.UUID, UnrealizedByTerm]:
    """For each position in ``closes`` that holds open lots on ``today``,
    its lots' unrealized gain by term (#1343), summed from
    ``open_lot_rows``. A position with no open lot is left out; one with
    shares outside its lots (or lots beyond its count) gets None for both
    terms (``UnrealizedByTerm``)."""
    out: dict[uuid.UUID, UnrealizedByTerm] = {}
    for position_id, found in open_lot_rows(session, closes, today=today).items():
        if found.quantity != found.covered:
            out[position_id] = UnrealizedByTerm(short=None, long=None)
            continue
        sums = {"short": Decimal(0), "long": Decimal(0)}
        known = {"short": True, "long": True}
        for lot in found.lots:
            if lot.gain is None:
                known[lot.term] = False
            else:
                sums[lot.term] += lot.gain
        out[position_id] = UnrealizedByTerm(
            short=sums["short"] if known["short"] else None,
            long=sums["long"] if known["long"] else None,
        )
    return out


def _feed_counts(
    session: Session, position_ids: list[uuid.UUID], day: date
) -> dict[uuid.UUID, Decimal]:
    """The feed's count of each of these positions on an account whose
    holdings come from the feed: one set read per account."""
    out: dict[uuid.UUID, Decimal] = {}
    lines: dict[uuid.UUID, dict[str, held.FeedLine]] = {}
    for position, account in session.execute(
        select(Position, Account)
        .join(Account, Account.id == Position.account_id)
        .where(Position.id.in_(position_ids))
    ).all():
        if not held.feeds_count(account):
            continue
        if account.id not in lines:
            lines[account.id] = held.feed_lines(session, account.id, day)
        line = lines[account.id].get(position.symbol)
        out[position.id] = line.quantity if line is not None else Decimal(0)
    return out


@dataclass(frozen=True)
class TermTotals:
    disposals: int = 0
    quantity: Decimal = Decimal(0)
    proceeds: Decimal = Decimal(0)
    cost_basis: Decimal = Decimal(0)
    realized_gain: Decimal = Decimal(0)
    unknown_basis_quantity: Decimal = Decimal(0)
    unknown_proceeds_quantity: Decimal = Decimal(0)


@dataclass(frozen=True)
class SaleGain:
    gain: Decimal | None
    incomplete: bool


@dataclass(frozen=True)
class Realized:
    year: int
    account: Account
    symbol: str | None
    by_term: dict[str, TermTotals]
    unallocated_quantity: Decimal
    sales: int
    last_sale_on: date | None
    sale_gains: dict[str, SaleGain]


def realized_gains(
    session: Session, *, account_ref: str, year: int, symbol: str | None = None
) -> Realized:
    """Realized gains of an account's live lot dispositions in a calendar
    year, by term. Gains sum only the dispositions with both a basis and
    proceeds; what lacks either is counted, never valued as 0."""
    account = ledger_service.resolve_account(session, account_ref)
    if not 1900 <= year <= 9999:
        raise LedgerError("year is a four-digit calendar year")
    stmt = select(Position).where(Position.account_id == account.id)
    if symbol:
        stmt = stmt.where(Position.symbol == holdings.symbol_of(symbol))
    positions = list(session.execute(stmt).scalars())
    totals: dict[str, TermTotals] = {"short": TermTotals(), "long": TermTotals()}
    unallocated = Decimal(0)
    sale_dates: dict[uuid.UUID, date] = {}
    classified_sales: set[uuid.UUID] = set()
    unclassified_sales: set[uuid.UUID] = set()
    sale_amounts: dict[str, list[Decimal | None]] = {"short": [], "long": []}
    closed_sales: list[date] = []
    for position in positions:
        facts, book = book_of(session, position)
        sale_dates.update(
            (event.id, event.occurred_on)
            for event in core.effective_events(facts)
            if event.kind == core.SELL and event.occurred_on.year == year
        )
        live = {d.id for d in book.disposals}  # keyed by row (decision 366)
        rows = session.execute(
            select(LotDisposition).where(
                LotDisposition.position_id == position.id,
                LotDisposition.disposed_on >= date(year, 1, 1),
                LotDisposition.disposed_on <= date(year, 12, 31),
            )
        ).scalars()
        for d in rows:
            if d.id not in live:
                continue
            if d.capture_id is not None and d.term is not None:
                # A closed lot is one sale (none when it left with no
                # proceeds), its term given or derived (decision 366).
                if d.proceeds is not None:
                    closed_sales.append(d.disposed_on)
                    sale_amounts[d.term].append(d.realized_gain)
            elif d.lot_id is None or d.term is None:
                unallocated += Decimal(d.quantity)
                if d.event_id in sale_dates:
                    unclassified_sales.add(d.event_id)
                continue
            if d.event_id in sale_dates:
                classified_sales.add(d.event_id)
                sale_amounts[d.term].append(d.realized_gain)
            t = totals[d.term]
            known = d.cost_basis is not None and d.proceeds is not None
            totals[d.term] = TermTotals(
                disposals=t.disposals + 1,
                quantity=t.quantity + Decimal(d.quantity),
                proceeds=t.proceeds
                + (Decimal(d.proceeds) if known and d.proceeds is not None else 0),
                cost_basis=t.cost_basis
                + (Decimal(d.cost_basis) if known and d.cost_basis is not None else 0),
                realized_gain=t.realized_gain
                + (Decimal(d.realized_gain) if d.realized_gain is not None else 0),
                unknown_basis_quantity=t.unknown_basis_quantity
                + (Decimal(d.quantity) if d.cost_basis is None else 0),
                unknown_proceeds_quantity=t.unknown_proceeds_quantity
                + (Decimal(d.quantity) if d.proceeds is None else 0),
            )
    missing_term = bool(sale_dates.keys() - classified_sales or unclassified_sales)
    sale_gains = {}
    for term, amounts in sale_amounts.items():
        known_amounts = [amount for amount in amounts if amount is not None]
        incomplete = missing_term or len(known_amounts) != len(amounts)
        sale_gains[term] = SaleGain(
            sum(known_amounts, Decimal(0)) if known_amounts or not incomplete else None,
            incomplete,
        )
    return Realized(
        year,
        account,
        holdings.symbol_of(symbol) if symbol else None,
        totals,
        unallocated,
        len(sale_dates) + len(closed_sales),
        max([*sale_dates.values(), *closed_sales], default=None),
        sale_gains,
    )


def event_of(session: Session, event_id: uuid.UUID) -> PositionEvent | None:
    return session.get(PositionEvent, event_id)
